"""The identification slot (Roadmap step 8, docs/step8-wakeword.md).

identify() runs in the IDENTIFYING state, after the wake word. Step 8 fills it with the ID code;
step 10 (Voice ID) replaces the inside and nothing else.

The doc sketches identify() -> user_id | None. The client never learns a user_id (step 5: only
the token server maps a code to a guest), so identify() returns the token server's grant for the
identified guest instead, or None for an anonymous session. Getting a grant has no side effect:
the room, and the agent dispatch with it, only exist once the robot joins.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import numpy as np

from activation import Grant

log = logging.getLogger("robot.identify")

CODE_MIN, CODE_MAX = 4, 16  # same rule as token-server/user_codes.py
CODE_PROMPT = "[identify] Nhập mã ID / Enter your ID code (Esc = skip): "


class CodeRefused(Exception):
    """The token server refused the ID code: wrong (403) or too many wrong tries (429)."""

    def __init__(self, message: str, locked: bool = False) -> None:
        super().__init__(message)
        self.locked = locked  # 429: no point asking again


class MicRecorder:
    """Keeps the mic blocks heard while IDENTIFYING, for step 10 (a voice clip). Unused by the
    ID code. Memory only; dropped when identify() ends."""

    def __init__(self, max_seconds: float = 10.0, rate: int = 48000, block: int = 480) -> None:
        self._blocks: list[np.ndarray] = []
        self._max = int(max_seconds * rate / block)

    def feed(self, block: np.ndarray) -> None:  # the mic tap, from the audio thread
        if len(self._blocks) < self._max:
            self._blocks.append(block)

    def take(self) -> np.ndarray:
        blocks, self._blocks = self._blocks, []
        return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)


@dataclass
class IdentifyContext:
    play: Callable[[str], None]  # a sound by name: ask_code, wrong_code
    fetch_token: Callable[[str | None], Awaitable[Grant]]  # raises CodeRefused
    read_code: Callable[[str], Awaitable[str]]  # "" = the guest gave no code
    recorder: MicRecorder = field(default_factory=MicRecorder)
    max_tries: int = 2


async def identify_by_code(ctx: IdentifyContext) -> Grant | None:
    """Ask for the ID code, up to max_tries. No code, a wrong code each time or a locked robot:
    None (anonymous session)."""
    for attempt in range(ctx.max_tries):
        ctx.play("ask_code" if attempt == 0 else "wrong_code")
        code = (await ctx.read_code(CODE_PROMPT)).strip()
        if not code:
            log.info("no ID code given")
            return None
        if not (code.isdigit() and CODE_MIN <= len(code) <= CODE_MAX):
            print(f"[identify] the code is {CODE_MIN} to {CODE_MAX} digits")
            continue
        try:
            return await ctx.fetch_token(code)
        except CodeRefused as e:
            print(f"[identify] {e}")
            if e.locked:
                return None
    log.info("no valid ID code after %d tries", ctx.max_tries)
    return None


async def identify_none(ctx: IdentifyContext) -> Grant | None:
    """IDENTIFY_MODE=none: always anonymous (for testing)."""
    return None


IDENTIFIERS = {"code": identify_by_code, "none": identify_none}
