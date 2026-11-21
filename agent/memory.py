"""Long-term memory, with open-source Mem0 running here (no Mem0 Platform).

    load()    at session start -> the guest's memories go into the instructions
    save()    at session end   -> an LLM extracts memories from the transcript
    forget()  at session end   -> if the guest asked to be forgotten

Memories are stored in Qdrant (MEM0_QDRANT_URL), on this machine. Two model calls go to an
OpenAI-compatible API, both only at save(): the LLM that extracts memories, and the embedding
of each memory. Both use OpenRouter when OPENROUTER_API_KEY is set, otherwise OpenAI.
MEM0_LLM_BASE_URL / MEM0_EMBED_BASE_URL point them at another server, e.g. Ollama, to keep
everything on the machine.

The user id is fixed by the agent, never chosen by a model, so one guest's session
cannot read or write another guest's memories.
"""

import asyncio
import os
import re
import threading

os.environ["MEM0_TELEMETRY"] = "False"  # mem0 reads this on import; it would report to PostHog

from livekit.agents import llm  # noqa: E402
from mem0 import AsyncMemory  # noqa: E402

from prompts import MEMORY_RULES  # noqa: E402

MAX_MEMORIES = 30  # newest memories put in the prompt, so it can't grow without limit
MAX_STORED = 1000  # per guest; far more than anyone gets, but get_all needs a limit
LOAD_TIMEOUT_S = 8  # a guest is waiting for the greeting
SAVE_TIMEOUT_S = 35  # extraction runs inside add(); must fit inside the agent's SHUTDOWN_TIMEOUT_S
FORGET_TIMEOUT_S = 35
# Phone and ID numbers: 9+ digits, possibly split by spaces, dots or dashes. Guests say them
# aloud at check-in, so they are removed before the transcript goes to the LLM.
ID_NUMBER = re.compile(r"\d(?:[\s.-]?\d){8,}")

QDRANT_URL = os.getenv("MEM0_QDRANT_URL", "http://127.0.0.1:6333")
COLLECTION = os.getenv("MEM0_COLLECTION", "guest_memories")
OPENROUTER_URL = "https://openrouter.ai/api/v1"
OPENROUTER = bool(os.getenv("OPENROUTER_API_KEY"))
# Changing the embedding model needs a new MEM0_COLLECTION: vectors of different models can't
# be compared, and Qdrant fixes the vector size when it creates the collection.
EMBED_DIMS = int(os.getenv("MEM0_EMBED_DIMS", "1536"))  # text-embedding-3-small


def _embedder() -> dict:
    if os.getenv("MEM0_EMBED_BASE_URL"):
        if not os.getenv("MEM0_EMBED_DIMS"):
            raise ValueError("set MEM0_EMBED_DIMS to the vector size of MEM0_EMBED_MODEL")
        config = {
            "model": os.getenv("MEM0_EMBED_MODEL") or "nomic-embed-text",
            "openai_base_url": os.environ["MEM0_EMBED_BASE_URL"],
            "api_key": os.getenv("MEM0_EMBED_API_KEY") or "unused",
        }
        # No embedding_dims here: mem0 would send it as `dimensions`, which most servers reject.
        return {"provider": "openai", "config": config}
    if OPENROUTER:
        base_url, api_key = OPENROUTER_URL, os.environ["OPENROUTER_API_KEY"]
        model = os.getenv("MEM0_EMBED_MODEL") or "openai/text-embedding-3-small"
    else:
        base_url, api_key = "https://api.openai.com/v1", os.getenv("OPENAI_API_KEY")
        model = os.getenv("MEM0_EMBED_MODEL") or "text-embedding-3-small"
    config = {"model": model, "openai_base_url": base_url, "api_key": api_key}
    if os.getenv("MEM0_EMBED_DIMS"):
        # Sent as `dimensions`: text-embedding-3-* can shorten their vectors.
        config["embedding_dims"] = EMBED_DIMS
    return {"provider": "openai", "config": config}


def _llm() -> dict:
    if os.getenv("MEM0_LLM_BASE_URL"):
        # mem0's "vllm" provider is a plain OpenAI client on any base URL. The "openai" one
        # would go to OpenRouter anyway whenever OPENROUTER_API_KEY is set.
        return {
            "provider": "vllm",
            "config": {
                "model": os.getenv("MEM0_LLM_MODEL") or "qwen2.5:7b",
                "vllm_base_url": os.environ["MEM0_LLM_BASE_URL"],
                "api_key": os.getenv("MEM0_LLM_API_KEY") or "unused",
                "temperature": 0,
            },
        }
    # Switches to OpenRouter by itself when OPENROUTER_API_KEY is set.
    return {
        "provider": "openai",
        "config": {
            "model": os.getenv("MEM0_LLM_MODEL")
            or ("openai/gpt-4.1-mini" if OPENROUTER else "gpt-4.1-mini"),
            "temperature": 0,
        },
    }


def config() -> dict:
    return {
        "vector_store": {
            "provider": "qdrant",
            "config": {
                "url": QDRANT_URL,
                "collection_name": COLLECTION,
                "embedding_model_dims": EMBED_DIMS,
            },
        },
        "embedder": _embedder(),
        "llm": _llm(),
        "custom_instructions": MEMORY_RULES,
    }


_memory: AsyncMemory | None = None
_lock = threading.Lock()


def warm_up() -> AsyncMemory:
    """Connect to Qdrant and create the collection if needed. Blocking."""
    global _memory
    with _lock:
        if _memory is None:
            _memory = AsyncMemory.from_config(config())
        return _memory


async def _client() -> AsyncMemory:
    return _memory or await asyncio.to_thread(warm_up)


def to_messages(history: llm.ChatContext) -> list[dict]:
    """The conversation for Mem0, or [] if the guest never said anything."""
    messages = [
        {"role": m.role, "content": ID_NUMBER.sub("[số đã ẩn]", m.text_content)}
        for m in history.messages()
        if m.role in ("user", "assistant") and m.text_content
    ]
    return messages if any(m["role"] == "user" for m in messages) else []


class MemoryStore:
    def __init__(self, user_id: str) -> None:
        self.user_id = user_id

    async def load(self) -> list[dict]:
        """The newest memories, oldest first: [{"memory": ..., "created_at": ...}, ...]"""

        async def fetch() -> list[dict]:
            client = await _client()
            found = await client.get_all(filters={"user_id": self.user_id}, top_k=MAX_STORED)
            return found["results"]

        found = await asyncio.wait_for(fetch(), timeout=LOAD_TIMEOUT_S)
        return sorted(found, key=lambda m: m["created_at"] or "")[-MAX_MEMORIES:]

    async def save(self, messages: list[dict]) -> None:
        """Extract memories from the conversation and store them. Takes a few seconds."""

        async def add() -> None:
            client = await _client()
            await client.add(messages, user_id=self.user_id)

        await asyncio.wait_for(add(), timeout=SAVE_TIMEOUT_S)

    async def forget(self) -> None:
        async def delete() -> None:
            client = await _client()
            # Scoped by the user_id filter: other guests in the collection are untouched.
            await client.delete_all(user_id=self.user_id)

        await asyncio.wait_for(delete(), timeout=FORGET_TIMEOUT_S)
