"""Extraction: one batch of transcript turns -> validated memory items, with one LLM call.

The model is a cheap text model on OpenRouter (MEMORY_EXTRACT_MODEL), called through the
OpenAI-compatible SDK. It never sees phone or ID numbers: turns are masked before the call,
and an item that still holds one is dropped.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import time

from openai import AsyncOpenAI

from prompts import MEMORY_EXTRACT, MEMORY_EXTRACT_INPUT

from .config import OPENROUTER_URL
from .text import has_pii, mask_pii

logger = logging.getLogger("memory.extract")

# Vietnam has no daylight saving time, so a fixed offset is exact and needs no tzdata.
LOCAL_TZ = timezone(timedelta(hours=7), "Asia/Ho_Chi_Minh")

# Personal facts the extractor may write, one active value per key. Adding a key needs no
# migration; describe it here so the prompt explains it.
PERSONAL_KEYS: dict[str, str] = {
    "name": "the guest's name",
    "address_as": (
        "only when the guest explicitly asks to be called something (\"call me Dr. Lan\") or "
        "corrects how they are addressed (\"tôi là anh Ngọc, không phải chị\" -> anh Ngọc). "
        "The pronoun a Vietnamese guest uses for themselves (anh, chị, em) is NOT a request"
    ),
    "company": "the company or organization the guest works for",
    "role": "the guest's job title or role",
    "language": (
        "only when the guest states a language preference (\"I prefer English\"). "
        "The language the conversation happens in is NOT a fact to store"
    ),
    "preference": "the guest's preferences, all in one sentence (drinks, seating, routes, ...)",
}
ROLE_LABELS = {"user": "guest", "assistant": "robot"}


@dataclass(frozen=True)
class Turn:
    role: str  # user | assistant
    text: str
    at: datetime  # timezone-aware


@dataclass(frozen=True)
class PersonalItem:
    key: str
    content: str
    status: str  # new | same | update


@dataclass(frozen=True)
class EpisodicItem:
    content: str
    occurred_at: datetime


@dataclass
class ExtractResult:
    personal: list[PersonalItem] = field(default_factory=list)
    episodic: list[EpisodicItem] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # why each dropped item was dropped
    latency_s: float = 0.0
    usage: dict = field(default_factory=dict)


class ExtractionError(Exception):
    """The whole batch is unusable: the call failed or the reply is not the JSON asked for."""


def _fmt_time(at: datetime) -> str:
    return at.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def _fmt_turns(turns: list[Turn]) -> str:
    if not turns:
        return "(none)"
    return "\n".join(
        f"[{_fmt_time(t.at)}] {ROLE_LABELS.get(t.role, t.role)}: {mask_pii(t.text)}" for t in turns
    )


def build_messages(stored: dict[str, str], context: list[Turn], new: list[Turn]) -> list[dict]:
    keys = "\n".join(f"  - {k}: {desc}" for k, desc in PERSONAL_KEYS.items())
    facts = "\n".join(f"- {k}: {v}" for k, v in sorted(stored.items())) or "(none)"
    return [
        {"role": "system", "content": MEMORY_EXTRACT.format(keys=keys)},
        {
            "role": "user",
            "content": MEMORY_EXTRACT_INPUT.format(
                stored=facts, context=_fmt_turns(context), new=_fmt_turns(new)
            ),
        },
    ]


def _parse_time(value, new: list[Turn]) -> datetime:
    """The item's time if it is a real time within the new turns (a minute of slack either
    side); otherwise the time of the last new turn."""
    fallback = new[-1].at
    if not isinstance(value, str):
        return fallback
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return fallback
    if at.tzinfo is None:
        return fallback
    slack = timedelta(minutes=1)
    if not new[0].at - slack <= at <= new[-1].at + slack:
        return fallback
    return at


def parse(raw: str, new: list[Turn], max_chars: int = 200) -> ExtractResult:
    """Validate the model's reply. Raises ExtractionError if it is not {"memories": [...]};
    drops (and records why) each item that breaks a rule."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise ExtractionError(f"reply is not JSON: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("memories"), list):
        raise ExtractionError('reply has no "memories" list')

    result = ExtractResult()
    seen_keys: set[str] = set()
    for i, item in enumerate(data["memories"]):
        if not isinstance(item, dict):
            result.dropped.append(f"#{i}: not an object")
            continue
        kind, content = item.get("type"), item.get("content")
        if not isinstance(content, str) or not content.strip():
            result.dropped.append(f"#{i}: empty content")
            continue
        content = " ".join(content.split())
        if len(content) > max_chars:
            result.dropped.append(f"#{i}: content longer than {max_chars} chars")
            continue
        if has_pii(content):
            result.dropped.append(f"#{i}: content holds a phone or ID number")
            continue
        if kind == "personal":
            key, status = item.get("key"), item.get("status", "new")
            if key not in PERSONAL_KEYS:
                result.dropped.append(f"#{i}: personal key {key!r} not allowed")
                continue
            if key in seen_keys:
                result.dropped.append(f"#{i}: second item for key {key!r}")
                continue
            if status not in ("new", "same", "update"):
                status = "update"  # unknown status: let resolution compare the texts
            seen_keys.add(key)
            result.personal.append(PersonalItem(key, content, status))
        elif kind == "episodic":
            result.episodic.append(EpisodicItem(content, _parse_time(item.get("occurred_at"), new)))
        else:
            result.dropped.append(f"#{i}: type {kind!r} not allowed")
    return result


class Extractor:
    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_s: float,
        max_chars: int = 200,
        base_url: str = OPENROUTER_URL,
    ) -> None:
        if not api_key or not model:
            raise RuntimeError("set OPENROUTER_API_KEY and MEMORY_EXTRACT_MODEL")
        self.model = model
        self.timeout_s = timeout_s
        self.max_chars = max_chars
        self._api_key = api_key
        self._base_url = base_url
        # One client per event loop: its pooled connections belong to the loop that opened
        # them, and each job may run on its own loop ("Event loop is closed" otherwise).
        self._clients: dict[asyncio.AbstractEventLoop, AsyncOpenAI] = {}

    def _client(self) -> AsyncOpenAI:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None:
            self._clients = {lp: c for lp, c in self._clients.items() if not lp.is_closed()}
            # No retries inside a batch: a failed batch is dropped and the next one carries on.
            client = AsyncOpenAI(base_url=self._base_url, api_key=self._api_key, max_retries=0)
            self._clients[loop] = client
        return client

    async def aclose(self) -> None:
        """Close this loop's client, so no connection outlives the loop."""
        client = self._clients.pop(asyncio.get_running_loop(), None)
        if client is not None:
            await client.close()

    async def extract(
        self, stored: dict[str, str], context: list[Turn], new: list[Turn]
    ) -> ExtractResult:
        if not new:
            return ExtractResult()
        start = time.perf_counter()
        try:
            resp = await self._client().chat.completions.create(
                model=self.model,
                messages=build_messages(stored, context, new),
                temperature=0,
                response_format={"type": "json_object"},
                timeout=self.timeout_s,
                # OpenRouter adds the cost of the call to `usage`.
                extra_body={"usage": {"include": True}},
            )
        except Exception as e:
            raise ExtractionError(f"LLM call failed: {type(e).__name__}: {e}") from e
        latency = time.perf_counter() - start
        if not resp.choices:
            raise ExtractionError("LLM returned no choices")
        result = parse(resp.choices[0].message.content or "", new, self.max_chars)
        result.latency_s = latency
        if resp.usage is not None:
            result.usage = resp.usage.model_dump(exclude_none=True)
        return result
