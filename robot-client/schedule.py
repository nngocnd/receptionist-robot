"""The reminder scheduler (Roadmap step 9, docs/step9-schedule.md).

Timer-based, not polling. The robot fetches its upcoming reminders (GET /schedule/upcoming, the
next 24 h) and sleeps until the earliest remind_at, then hands that meeting to the state machine
if it is IDLE. The list is fetched again:
- at startup;
- each time the robot gets back to IDLE (poke()): a meeting can only be booked or cancelled in a
  session, and a reminder that was due during the session runs now;
- every SCHEDULE_REFRESH_S (15 min) as a safety net, e.g. for a meeting booked from console mode;
- after a failed fetch, every retry_s.
Each fetch replaces the list, so a cancelled meeting drops out. If it was cancelled since the last
fetch anyway, POST /session/reminder answers 409 and nothing is announced.
The client never reads the database and never learns who a meeting is for: only its id and times.
A meeting that is handed over leaves the list; if its reminder cannot start (the token server
is down), the next fetch brings it back while it is still pending. One that has started is dropped.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import logging

log = logging.getLogger("robot.schedule")


@dataclass(frozen=True)
class DueMeeting:
    meeting_id: str
    remind_at: datetime  # timezone-aware
    starts_at: datetime  # timezone-aware


def parse_upcoming(items: list[dict]) -> list[DueMeeting]:
    out = []
    for item in items:
        try:
            out.append(DueMeeting(
                str(item["meeting_id"]),
                datetime.fromisoformat(item["remind_at"]),
                datetime.fromisoformat(item["starts_at"]),
            ))
        except (KeyError, TypeError, ValueError):
            log.warning("ignoring a malformed meeting: %r", item)
    return out


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Scheduler:
    def __init__(
        self,
        fetch_upcoming: Callable[[], Awaitable[list[dict]]],
        start: Callable[[DueMeeting], bool],
        refresh_s: float = 900.0,
        retry_s: float = 60.0,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """start(meeting) asks the state machine for a reminder; False when it is not IDLE."""
        self._fetch = fetch_upcoming
        self._start = start
        self._refresh_s = refresh_s
        self._retry_s = retry_s
        self._clock = clock
        self._poked = asyncio.Event()
        self.queue: dict[str, DueMeeting] = {}

    def poke(self) -> None:
        """The robot is IDLE again: fetch the list now and start a reminder that is due."""
        self._poked.set()

    async def refresh(self) -> bool:
        """Replace the list with the token server's. False (list kept) if the fetch failed."""
        try:
            items = await self._fetch()
        except Exception as e:
            log.warning("schedule fetch failed (%s); retrying in %.0f s", e, self._retry_s)
            return False
        fresh = {m.meeting_id: m for m in parse_upcoming(items)}
        for mid, m in fresh.items():
            if mid not in self.queue:
                log.info("reminder set: meeting %s at %s (starts %s)",
                         mid, m.remind_at.isoformat(), m.starts_at.isoformat())
        for mid in self.queue.keys() - fresh.keys():
            log.info("meeting %s no longer pending; reminder removed", mid)
        self.queue = fresh
        return True

    def try_start(self) -> bool:
        """Start the earliest due meeting if the state machine takes it. True if one started."""
        now = self._clock()
        for mid in [k for k, m in self.queue.items() if m.starts_at <= now]:
            log.info("meeting %s started before its reminder could run; dropped", mid)
            del self.queue[mid]
        due = [m for m in self.queue.values() if m.remind_at <= now]
        if not due:
            return False
        first = min(due, key=lambda m: m.starts_at)
        if not self._start(first):
            return False  # busy: poke() retries when the robot is IDLE again
        del self.queue[first.meeting_id]
        return True

    def seconds_to_next_reminder(self) -> float | None:
        """Until the earliest reminder that is not due yet; None if there is none."""
        now = self._clock()
        ahead = [(m.remind_at - now).total_seconds() for m in self.queue.values() if m.remind_at > now]
        return min(ahead) if ahead else None

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_refresh = 0.0
        while True:
            if self._poked.is_set() or loop.time() >= next_refresh:
                self._poked.clear()
                ok = await self.refresh()
                next_refresh = loop.time() + (self._refresh_s if ok else self._retry_s)
            self.try_start()
            delay = next_refresh - loop.time()
            if (timer := self.seconds_to_next_reminder()) is not None:
                delay = min(delay, timer)
            try:
                # Woken by the timer, the refresh interval, or poke(), whichever comes first.
                await asyncio.wait_for(self._poked.wait(), max(delay, 0.05))
            except TimeoutError:
                pass
