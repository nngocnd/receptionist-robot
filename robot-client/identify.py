"""The identification slot (Roadmap step 8, docs/step8-wakeword.md).

identify() runs in the IDENTIFYING state, after the wake word. Step 8 fills it with the ID code;
step 10 (Voice ID) replaces the inside and nothing else.

IDENTIFY_MODE=voice (step 10, Milestone 1, docs/step10-voiceid.md): play the "who is speaking"
prompt, record a fixed few seconds of the answer, send it once to POST /session/identify. The
token server matches the voice and returns the grant (anonymous when the voice is unknown). The
clip is kept in memory only, and dropped once sent.

The doc sketches identify() -> user_id | None. The client never learns a user_id (step 5: only
the token server maps a code to a guest), so identify() returns the token server's grant for the
identified guest instead, or None for an anonymous session. Getting a grant has no side effect:
the room, and the agent dispatch with it, only exist once the robot joins.
"""

import asyncio
import io
import logging
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import numpy as np

from activation import Grant

log = logging.getLogger("robot.identify")

CODE_MIN, CODE_MAX = 4, 16  # same rule as token-server/user_codes.py
CODE_PROMPT = "[identify] Nhập mã ID / Enter your ID code (Esc = skip): "
VOICE_PROMPT = (
    "[identify] Xin chào, bạn tên gì và hôm nay cần mình giúp gì? / "
    "Hi, what's your name and how can I help you today?"
)
VOICE_RATE = 16000  # what the voice ID model takes


class CodeRefused(Exception):
    """The token server refused the ID code: wrong (403) or too many wrong tries (429)."""

    def __init__(self, message: str, locked: bool = False) -> None:
        super().__init__(message)
        self.locked = locked  # 429: no point asking again


class MicRecorder:
    """Keeps the mic blocks heard while IDENTIFYING, for step 10 (a voice clip). Unused by the
    ID code. Memory only; dropped when identify() ends."""

    def __init__(self, max_seconds: float = 10.0, rate: int = 48000, block: int = 480) -> None:
        self.rate = rate
        self._blocks: list[np.ndarray] = []
        self._max = int(max_seconds * rate / block)

    def feed(self, block: np.ndarray) -> None:  # the mic tap, from the audio thread
        if len(self._blocks) < self._max:
            self._blocks.append(block)

    def take(self) -> np.ndarray:
        blocks, self._blocks = self._blocks, []
        return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)


def to_wav(pcm: np.ndarray, rate: int) -> bytes:
    """int16 mono at `rate` -> a 16 kHz mono 16-bit WAV. 48 kHz averages blocks of 3 (which also
    filters); another rate is interpolated."""
    x = pcm.astype(np.float32)
    if rate % VOICE_RATE == 0:
        k = rate // VOICE_RATE
        x = x[: len(x) - len(x) % k].reshape(-1, k).mean(axis=1)
    elif rate != VOICE_RATE and len(x):
        x = np.interp(np.arange(0, len(x), rate / VOICE_RATE), np.arange(len(x)), x)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(VOICE_RATE)
        w.writeframes(np.clip(x, -32768, 32767).astype(np.int16).tobytes())
    return buf.getvalue()


async def _no_wait() -> None:
    return None


@dataclass
class IdentifyContext:
    play: Callable[[str], None]  # a sound by name: ask_code, wrong_code, ask_name
    fetch_token: Callable[[str | None], Awaitable[Grant]]  # raises CodeRefused
    read_code: Callable[[str], Awaitable[str]]  # "" = the guest gave no code
    recorder: MicRecorder = field(default_factory=MicRecorder)
    max_tries: int = 2
    # voice (step 10)
    send_clip: Callable[[bytes], Awaitable[Grant]] | None = None  # POST /session/identify
    wait_quiet: Callable[[], Awaitable[None]] = _no_wait  # until the prompt has played
    clip_s: float = 5.0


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


async def identify_by_voice(ctx: IdentifyContext) -> Grant | None:
    """Ask who is speaking, record clip_s seconds of the answer, let the token server match it.
    Returns its grant: the identified guest's, or an anonymous one for an unknown voice."""
    if ctx.send_clip is None:
        raise RuntimeError("voice identification needs send_clip")
    ctx.play("ask_name")
    print(VOICE_PROMPT)
    await ctx.wait_quiet()
    ctx.recorder.take()  # drop the prompt itself, and anything heard before it ended
    print(f"[identify] listening for {ctx.clip_s:.0f} s...")
    await asyncio.sleep(ctx.clip_s)
    pcm = ctx.recorder.take()
    if not len(pcm):
        log.warning("no audio recorded (mic closed?)")
        return None
    level = 20 * np.log10(max(float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))), 1.0) / 32768)
    log.info("voice clip %.1f s, %.0f dBFS", len(pcm) / ctx.recorder.rate, level)
    grant = await ctx.send_clip(to_wav(pcm, ctx.recorder.rate))
    print("[identify] " + ("nhận ra giọng / voice recognized" if grant.get("identified")
                           else "không nhận ra giọng / voice not recognized: anonymous session"))
    return grant


IDENTIFIERS = {"code": identify_by_code, "voice": identify_by_voice, "none": identify_none}
