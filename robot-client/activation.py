"""The client's state machine (Roadmap step 8, docs/step8-wakeword.md; step 9 adds reminders).

IDLE --wake--> IDENTIFYING --identify() done--> CONNECTING --room joined--> IN_SESSION
  ^                 | timeout                        ^                          | room closed
  |                 v                                | reminder (step 9)        v
  +------------- COOLDOWN <--------------------------+ <------------------- COOLDOWN

The controller holds no audio or network code: it drives a Robot (client.py), so every transition
can be tested with a fake one. Only IDLE accepts a wake or a reminder; anything else is ignored.
"""

import asyncio
import enum
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("robot.state")

Grant = dict[str, Any]  # the token server's answer: {"url", "token", "room"}


class State(enum.Enum):
    IDLE = "idle"
    IDENTIFYING = "identifying"
    CONNECTING = "connecting"
    IN_SESSION = "in_session"
    COOLDOWN = "cooldown"


class TokenServerUnreachable(Exception):
    """No answer from the token server (network, 5xx): error sound, then COOLDOWN."""


class Robot(Protocol):
    def enter(self, state: State) -> None:
        """Route the mic for the new state (IDLE: wake word, IDENTIFYING: identify(), else none)."""

    def play(self, sound: str) -> None:
        """Start a short sound and return at once: wake, sleep, error."""

    async def identify(self) -> Grant | None:
        """The grant for the identified guest, or None for an anonymous session."""

    async def fetch_token(self, code: str | None) -> Grant:
        """code None: anonymous session. Raises TokenServerUnreachable."""

    async def run_session(self, grant: Grant, joined: Callable[[], None]) -> None:
        """Join the room, call joined(), return when the room closes."""

    async def wait_quiet(self) -> None:
        """Return when the speaker has played everything queued."""

    def reset_detector(self) -> None:
        """Clear the wake word detector's audio and scores."""


@dataclass(frozen=True)
class Timing:
    identify_timeout_s: float = 20.0
    cooldown_s: float = 1.5


@dataclass(frozen=True)
class _Start:
    trigger: str  # "wake_word" | "schedule"
    fetch_grant: Callable[[], Awaitable[Grant]] | None = None  # schedule: the reminder's grant


class Controller:
    def __init__(self, robot: Robot, timing: Timing = Timing()) -> None:
        self._robot = robot
        self._timing = timing
        self._state = State.IDLE
        self._since = time.monotonic()
        self._starts: asyncio.Queue[_Start] = asyncio.Queue(maxsize=1)
        self.transitions: list[tuple[State, State]] = []

    @property
    def state(self) -> State:
        return self._state

    def on_wake(self, score: float | None = None) -> bool:
        """The wake word (or the key press). Counts only in IDLE."""
        if self._state is not State.IDLE or self._starts.full():
            log.info("wake ignored in state %s", self._state.value)
            return False
        self._starts.put_nowait(_Start("wake_word"))
        return True

    def request_reminder(self, fetch_grant: Callable[[], Awaitable[Grant]]) -> bool:
        """Roadmap step 9: start a reminder session, skipping IDENTIFYING (the meeting gives the
        guest). Only from IDLE; returns False otherwise, and the caller retries later."""
        if self._state is not State.IDLE or self._starts.full():
            log.info("reminder refused in state %s", self._state.value)
            return False
        self._starts.put_nowait(_Start("schedule", fetch_grant))
        return True

    async def run(self) -> None:
        self._robot.enter(State.IDLE)
        log.info("state idle")
        while True:
            start = await self._starts.get()
            await self.cycle(start)

    async def cycle(self, start: _Start) -> None:
        """One activation, from leaving IDLE back to IDLE."""
        try:
            grant = await self._get_grant(start)
            if grant is not None:
                await self._session(grant)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("activation failed")
        await self._cooldown()

    async def _get_grant(self, start: _Start) -> Grant | None:
        if start.trigger == "schedule":
            self._set(State.CONNECTING)
            return await self._fetch(start.fetch_grant)

        self._set(State.IDENTIFYING)
        self._robot.play("wake")
        try:
            grant = await asyncio.wait_for(self._robot.identify(), self._timing.identify_timeout_s)
        except TimeoutError:
            log.info("identify timed out after %.0f s", self._timing.identify_timeout_s)
            self._robot.play("sleep")
            return None
        except TokenServerUnreachable:
            log.exception("token server unreachable during identify")
            self._robot.play("error")
            return None
        except Exception:
            log.exception("identify failed; continuing as anonymous")
            grant = None

        self._set(State.CONNECTING)
        if grant is not None:
            return grant
        return await self._fetch(lambda: self._robot.fetch_token(None))

    async def _fetch(self, fetch: Callable[[], Awaitable[Grant]]) -> Grant | None:
        try:
            return await fetch()
        except Exception:
            log.exception("token request failed")
            self._robot.play("error")
            return None

    async def _session(self, grant: Grant) -> None:
        try:
            await self._robot.run_session(grant, joined=lambda: self._set(State.IN_SESSION))
        except Exception:
            log.exception("session failed")

    async def _cooldown(self) -> None:
        self._set(State.COOLDOWN)
        try:
            await self._robot.wait_quiet()  # the robot's last sentence must not wake it
        except Exception:
            log.exception("wait for the speaker failed")
        await asyncio.sleep(self._timing.cooldown_s)
        self._robot.reset_detector()
        self._set(State.IDLE)

    def _set(self, state: State) -> None:
        if state is self._state:
            return
        now = time.monotonic()
        log.info(
            "state %s -> %s (%.1f s in %s)",
            self._state.value, state.value, now - self._since, self._state.value,
        )
        self.transitions.append((self._state, state))
        self._state, self._since = state, now
        self._robot.enter(state)
