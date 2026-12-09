"""The reminder scheduler (schedule.py) and the speech gate (presence.py), Roadmap step 9."""

import asyncio
from datetime import datetime, timedelta, timezone

import numpy as np

from activation import Controller, State
from presence import SpeechGate
from schedule import DueMeeting, Scheduler, utc_now
from test_activation import FAST, FakeRobot, back_to_idle, until

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)


def meeting(mid: str, starts_min: float, remind_min: float = 0) -> dict:
    return {
        "meeting_id": mid,
        "remind_at": (NOW + timedelta(minutes=remind_min)).isoformat(),
        "starts_at": (NOW + timedelta(minutes=starts_min)).isoformat(),
    }


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def make(items, accept=True, **kw):
    started: list[str] = []
    calls = {"fetch": 0}

    async def fetch():
        calls["fetch"] += 1
        if isinstance(items, Exception):
            raise items
        return list(items)

    def start(m: DueMeeting) -> bool:
        if accept:
            started.append(m.meeting_id)
        return accept

    clock = kw.pop("clock", Clock())
    s = Scheduler(fetch, start, clock=clock, **kw)
    s.calls = calls
    return s, started, clock


# --- the list --------------------------------------------------------------------------------


async def test_earliest_due_meeting_starts_first():
    s, started, _ = make([meeting("late", 50), meeting("soon", 10)])
    await s.refresh()
    assert s.try_start() and s.try_start()
    assert started == ["soon", "late"]
    assert not s.try_start()


async def test_reminder_not_due_yet_waits_for_its_time():
    s, started, clock = make([meeting("m", 120, remind_min=60)])
    await s.refresh()
    assert not s.try_start()
    assert s.seconds_to_next_reminder() == 3600
    clock.now = NOW + timedelta(minutes=60)
    assert s.try_start()
    assert started == ["m"] and s.seconds_to_next_reminder() is None


async def test_waits_while_busy():
    s, started, _ = make([meeting("m", 30)], accept=False)
    await s.refresh()
    assert not s.try_start()
    assert "m" in s.queue  # still listed for when the robot is idle


async def test_drops_meetings_that_have_started():
    s, started, clock = make([meeting("m", 5)], accept=False)
    await s.refresh()
    clock.now = NOW + timedelta(minutes=5)
    s.try_start()
    assert s.queue == {}


async def test_refresh_failure_keeps_the_list():
    s, started, _ = make([meeting("m", 30)], accept=False)
    await s.refresh()
    s._fetch = make(ConnectionError("down"))[0]._fetch
    assert not await s.refresh()
    assert "m" in s.queue


async def test_refresh_drops_a_cancelled_meeting():
    items = [meeting("keep", 120, 60), meeting("cancelled", 90, 30)]
    s, _, _ = make(items)
    await s.refresh()
    items.pop()
    await s.refresh()
    assert list(s.queue) == ["keep"]


async def test_malformed_items_ignored():
    s, _, _ = make([{"meeting_id": "x"}, {"starts_at": "nope"}, meeting("ok", 10)])
    await s.refresh()
    assert list(s.queue) == ["ok"]


# --- the timer loop (real clock) -------------------------------------------------------------


def soon(mid: str, remind_s: float) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "meeting_id": mid,
        "remind_at": (now + timedelta(seconds=remind_s)).isoformat(),
        "starts_at": (now + timedelta(minutes=30)).isoformat(),
    }


async def test_timer_fires_at_remind_at_without_refetching():
    s, started, _ = make([soon("m", 0.3)], clock=utc_now)
    run = asyncio.create_task(s.run())
    await asyncio.sleep(0.1)
    assert started == []  # not yet
    await asyncio.sleep(0.4)
    assert started == ["m"]
    assert s.calls["fetch"] == 1  # one fetch at startup, then only the timer
    run.cancel()


async def test_poke_refetches_and_starts_a_waiting_reminder():
    accept = {"ok": False}
    started: list[str] = []
    fetches = []

    async def fetch():
        fetches.append(1)
        return [soon("m", -1)]

    def start(m):
        if accept["ok"]:
            started.append(m.meeting_id)
        return accept["ok"]

    s = Scheduler(fetch, start, clock=utc_now)
    run = asyncio.create_task(s.run())
    await asyncio.sleep(0.05)
    assert started == [] and len(fetches) == 1  # due, but the robot is busy
    accept["ok"] = True  # the session is over: the robot is IDLE
    s.poke()
    await asyncio.sleep(0.05)
    assert started == ["m"] and len(fetches) == 2
    run.cancel()


async def test_failed_fetch_is_retried():
    s, _, _ = make(ConnectionError("down"), clock=utc_now, retry_s=0.05)
    run = asyncio.create_task(s.run())
    await asyncio.sleep(0.2)
    assert s.calls["fetch"] >= 3
    run.cancel()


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
        lambda: asyncio.sleep(0, [meeting("m-1", 30)]),
        lambda m: ctl.request_reminder(lambda: fetch_reminder(m.meeting_id), m.meeting_id),
        clock=clock,
    )
    ctl.on_wake()
    await until(ctl, State.IN_SESSION)
    await s.refresh()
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
