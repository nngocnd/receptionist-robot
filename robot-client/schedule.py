"""The reminder scheduler (Roadmap step 9, docs/step9-schedule.md).

Polls the token server's GET /schedule/due every SCHEDULE_POLL_S in every state, keeps the due
meetings in a local queue, and hands the earliest one to the state machine whenever it is IDLE.
The client never reads the database and never learns who a meeting is for: only its id and times.
A meeting that is handed over leaves the queue; if its reminder cannot start (the token server
is down), the next poll brings it back while it is still pending. One that has started is dropped.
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
    starts_at: datetime  # timezone-aware


def parse_due(items: list[dict]) -> list[DueMeeting]:
    out = []
    for item in items:
        try:
            out.append(DueMeeting(str(item["meeting_id"]), datetime.fromisoformat(item["starts_at"])))
        except (KeyError, TypeError, ValueError):
            log.warning("ignoring a malformed due meeting: %r", item)
    return out


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Scheduler:
    def __init__(
        self,
        fetch_due: Callable[[], Awaitable[list[dict]]],
        start: Callable[[DueMeeting], bool],
        poll_s: float = 30.0,
        tick_s: float = 1.0,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """start(meeting) asks the state machine for a reminder; False when it is not IDLE."""
        self._fetch_due = fetch_due
        self._start = start
        self._poll_s = poll_s
        self._tick_s = tick_s
        self._clock = clock
        self.queue: dict[str, DueMeeting] = {}

    async def poll(self) -> None:
        try:
            items = await self._fetch_due()
        except Exception as e:
            log.warning("schedule poll failed (%s); trying again next poll", e)
            return
        for m in parse_due(items):
            if m.meeting_id not in self.queue:
                log.info("meeting due: %s starts %s", m.meeting_id, m.starts_at.isoformat())
            self.queue[m.meeting_id] = m

    def try_start(self) -> bool:
        """Start the earliest due meeting if the state machine takes it. True if one started."""
        now = self._clock()
        for mid in [k for k, m in self.queue.items() if m.starts_at <= now]:
            log.info("meeting %s started before its reminder could run; dropped", mid)
            del self.queue[mid]
        if not self.queue:
            return False
        first = min(self.queue.values(), key=lambda m: m.starts_at)
        if not self._start(first):
            return False  # busy: it waits until the session and the cooldown are over
        del self.queue[first.meeting_id]
        return True

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_poll = 0.0
        while True:
            if loop.time() >= next_poll:
                await self.poll()
                next_poll = loop.time() + self._poll_s
            self.try_start()
            await asyncio.sleep(self._tick_s)
