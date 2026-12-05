"""The reminder scheduler (schedule.py) and the speech gate (presence.py), Roadmap step 9."""

import asyncio
from datetime import datetime, timedelta, timezone

import numpy as np

from activation import Controller, State
from presence import SpeechGate
from schedule import DueMeeting, Scheduler
from test_activation import FAST, FakeRobot, back_to_idle, until

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)


def due(mid: str, minutes: int) -> dict:
    starts = NOW + timedelta(minutes=minutes)
    return {"meeting_id": mid, "remind_at": NOW.isoformat(), "starts_at": starts.isoformat()}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def make(items, accept=True):
    started: list[str] = []

    async def fetch():
        if isinstance(items, Exception):
            raise items
        return list(items)

    def start(m: DueMeeting) -> bool:
        if accept:
            started.append(m.meeting_id)
        return accept

    clock = Clock()
    return Scheduler(fetch, start, clock=clock), started, clock


# --- the queue -------------------------------------------------------------------------------


async def test_earliest_due_meeting_starts_first():
    s, started, _ = make([due("late", 50), due("soon", 10)])
    await s.poll()
    assert s.try_start() and s.try_start()
    assert started == ["soon", "late"]
    assert not s.try_start()


async def test_waits_while_busy():
    s, started, _ = make([due("m", 30)], accept=False)
    await s.poll()
    assert not s.try_start()
    assert "m" in s.queue  # still queued for when the robot is idle


async def test_drops_meetings_that_have_started():
    s, started, clock = make([due("m", 5)], accept=False)
    await s.poll()
    clock.now = NOW + timedelta(minutes=5)
    s.try_start()
    assert s.queue == {}


async def test_poll_failure_keeps_the_queue():
    s, started, _ = make([due("m", 30)], accept=False)
    await s.poll()
    s._fetch_due = make(ConnectionError("down"))[0]._fetch_due
    await s.poll()
    assert "m" in s.queue


async def test_malformed_items_ignored():
    s, _, _ = make([{"meeting_id": "x"}, {"starts_at": "nope"}, due("ok", 10)])
    await s.poll()
    assert list(s.queue) == ["ok"]


# --- with the state machine ------------------------------------------------------------------


async def test_reminder_waits_behind_a_session_then_starts():
    robot = FakeRobot()
    robot.session_gate = asyncio.Event()
    ctl = Controller(robot, FAST)
    run = asyncio.create_task(ctl.run())
    await asyncio.sleep(0)
    fetched: list[str] = []

    async def fetch_reminder(mid):
        fetched.append(mid)
        return {"url": "wss://x", "token": "meeting", "room": "r"}

    clock = Clock()
    s = Scheduler(
        lambda: asyncio.sleep(0, [due("m-1", 30)]),
        lambda m: ctl.request_reminder(lambda: fetch_reminder(m.meeting_id), m.meeting_id),
        clock=clock,
    )
    ctl.on_wake()
    await until(ctl, State.IN_SESSION)
    await s.poll()
    assert not s.try_start()  # busy in a guest's session
    assert fetched == []
    robot.session_gate.set()
    await back_to_idle(ctl)
    robot.session_gate = None
    assert s.try_start()
    await asyncio.sleep(0.01)
    await back_to_idle(ctl)
    assert fetched == ["m-1"]
    run.cancel()


# --- the speech gate -------------------------------------------------------------------------


def block(level: int) -> np.ndarray:
    return np.full(480, level, dtype=np.int16)


async def test_silence_is_not_speech():
    gate = SpeechGate(asyncio.get_running_loop())
    for _ in range(200):
        gate.feed(block(10))
    assert not await gate.wait(0.05)


async def test_short_click_is_not_speech():
    gate = SpeechGate(asyncio.get_running_loop(), min_loud_ms=300)
    for _ in range(5):
        gate.feed(block(8000))
    for _ in range(100):
        gate.feed(block(10))
    assert not await gate.wait(0.05)


async def test_sustained_voice_is_speech():
    gate = SpeechGate(asyncio.get_running_loop(), min_loud_ms=300)
    for i in range(60):
        gate.feed(block(3000 if i % 4 else 10))  # loud, with short gaps
    assert await gate.wait(0.5)
