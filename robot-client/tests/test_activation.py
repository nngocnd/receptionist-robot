"""The client state machine (activation.py), driven with a fake robot."""

import asyncio

import pytest

from activation import Controller, State, Timing, TokenServerUnreachable

I, ID, C, S, CD = State.IDLE, State.IDENTIFYING, State.CONNECTING, State.IN_SESSION, State.COOLDOWN
GRANT = {"url": "wss://x", "token": "t", "room": "r"}
ANON = {"url": "wss://x", "token": "anon", "room": "r2"}
FAST = Timing(identify_timeout_s=0.2, cooldown_s=0.05)


class FakeRobot:
    def __init__(self) -> None:
        self.entered: list[State] = []
        self.sounds: list[str] = []
        self.tokens: list[str | None] = []
        self.sessions: list[dict] = []
        self.resets = 0
        self.quiet_waits = 0
        self.identify_result: object = GRANT  # a grant, None, or an exception to raise
        self.identify_gate: asyncio.Event | None = None  # identify waits for it when set
        self.session_gate: asyncio.Event | None = None
        self.token_error: Exception | None = None
        self.session_error: Exception | None = None
        self.speech: bool = False  # after a reminder: does someone answer?
        self.listened: list[float] = []
        self.identified_after: list[str | None] = []

    def enter(self, state):
        self.entered.append(state)

    def play(self, sound):
        self.sounds.append(sound)

    async def wait_for_speech(self, timeout):
        self.listened.append(timeout)
        return self.speech

    async def identify(self, after_reminder=None):
        self.identified_after.append(after_reminder)
        if self.identify_gate:
            await self.identify_gate.wait()
        if isinstance(self.identify_result, Exception):
            raise self.identify_result
        return self.identify_result

    async def fetch_token(self, code):
        self.tokens.append(code)
        if self.token_error:
            raise self.token_error
        return ANON

    async def run_session(self, grant, joined):
        joined()
        self.sessions.append(grant)
        if self.session_error:
            raise self.session_error
        if self.session_gate:
            await self.session_gate.wait()

    async def wait_quiet(self):
        self.quiet_waits += 1

    def reset_detector(self):
        self.resets += 1


@pytest.fixture
async def setup():
    robot = FakeRobot()
    ctl = Controller(robot, FAST)
    task = asyncio.create_task(ctl.run())
    await asyncio.sleep(0)
    yield robot, ctl
    task.cancel()


async def until(ctl: Controller, state: State, timeout: float = 2.0) -> None:
    async def poll():
        while ctl.state is not state:
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout)


async def back_to_idle(ctl: Controller) -> None:
    await asyncio.sleep(0.01)
    await until(ctl, I)


# --- the normal paths ------------------------------------------------------------------------


async def test_wake_runs_a_full_session(setup):
    robot, ctl = setup
    assert ctl.on_wake(0.9)
    await back_to_idle(ctl)
    assert ctl.transitions == [(I, ID), (ID, C), (C, S), (S, CD), (CD, I)]
    assert robot.entered == [I, ID, C, S, CD, I]
    assert robot.sessions == [GRANT]
    assert robot.tokens == []  # identify() already got the grant
    assert robot.sounds[0] == "wake"


async def test_no_identity_gives_an_anonymous_session(setup):
    robot, ctl = setup
    robot.identify_result = None
    ctl.on_wake()
    await back_to_idle(ctl)
    assert robot.tokens == [None]
    assert robot.sessions == [ANON]


async def test_identify_error_continues_as_anonymous(setup):
    robot, ctl = setup
    robot.identify_result = RuntimeError("broken")
    ctl.on_wake()
    await back_to_idle(ctl)
    assert robot.sessions == [ANON]


# --- wakes outside IDLE ----------------------------------------------------------------------


async def test_wake_ignored_while_identifying(setup):
    robot, ctl = setup
    robot.identify_gate = asyncio.Event()
    ctl.on_wake()
    await until(ctl, ID)
    assert not ctl.on_wake()
    robot.identify_gate.set()
    await back_to_idle(ctl)
    assert len(robot.sessions) == 1


async def test_wake_ignored_in_session(setup):
    robot, ctl = setup
    robot.session_gate = asyncio.Event()
    ctl.on_wake()
    await until(ctl, S)
    assert not ctl.on_wake()
    robot.session_gate.set()
    await back_to_idle(ctl)
    assert len(robot.sessions) == 1
    assert ctl.transitions.count((I, ID)) == 1


async def test_wake_ignored_in_cooldown(setup):
    robot, ctl = setup
    ctl.on_wake()
    await until(ctl, CD)
    assert not ctl.on_wake()
    await back_to_idle(ctl)
    assert len(robot.sessions) == 1


async def test_two_wakes_in_idle_start_one_session(setup):
    robot, ctl = setup
    assert ctl.on_wake()
    assert not ctl.on_wake()
    await back_to_idle(ctl)
    await asyncio.sleep(0.1)
    assert len(robot.sessions) == 1


# --- cooldown --------------------------------------------------------------------------------


async def test_cooldown_waits_for_the_speaker_then_resets_the_detector(setup):
    robot, ctl = setup
    ctl.on_wake()
    await until(ctl, CD)
    assert robot.resets == 0
    assert robot.quiet_waits == 1
    await back_to_idle(ctl)
    assert robot.resets == 1


async def test_cooldown_lasts_cooldown_s():
    robot = FakeRobot()
    ctl = Controller(robot, Timing(identify_timeout_s=1, cooldown_s=0.3))
    task = asyncio.create_task(ctl.run())
    await asyncio.sleep(0)
    ctl.on_wake()
    await until(ctl, CD)
    t0 = asyncio.get_running_loop().time()
    await until(ctl, I)
    assert asyncio.get_running_loop().time() - t0 >= 0.25
    task.cancel()


# --- failures --------------------------------------------------------------------------------


async def test_identify_timeout_goes_back_to_sleep(setup):
    robot, ctl = setup
    robot.identify_gate = asyncio.Event()  # never set
    ctl.on_wake()
    await back_to_idle(ctl)
    assert ctl.transitions == [(I, ID), (ID, CD), (CD, I)]
    assert robot.sounds == ["wake", "sleep"]
    assert robot.tokens == [] and robot.sessions == []


async def test_token_server_unreachable(setup):
    robot, ctl = setup
    robot.identify_result = None
    robot.token_error = TokenServerUnreachable("down")
    ctl.on_wake()
    await back_to_idle(ctl)
    assert robot.sounds[-1] == "error"
    assert robot.sessions == []
    assert ctl.transitions == [(I, ID), (ID, C), (C, CD), (CD, I)]


async def test_token_server_unreachable_during_identify(setup):
    robot, ctl = setup
    robot.identify_result = TokenServerUnreachable("down")
    ctl.on_wake()
    await back_to_idle(ctl)
    assert robot.sounds[-1] == "error"
    assert robot.tokens == [] and robot.sessions == []


async def test_session_error_still_returns_to_idle(setup):
    robot, ctl = setup
    robot.session_error = RuntimeError("room failed")
    ctl.on_wake()
    await back_to_idle(ctl)
    assert ctl.on_wake()  # and the robot can be woken again


# --- reminders (step 9) ----------------------------------------------------------------------

MEETING = {"url": "wss://x", "token": "meeting", "room": "r3"}


async def reminder_grant():
    return MEETING


async def test_reminder_nobody_answers(setup):
    robot, ctl = setup
    assert ctl.request_reminder(reminder_grant, "m-1")
    await back_to_idle(ctl)
    # No identification before the announcement, then straight to IDENTIFYING (no COOLDOWN).
    assert ctl.transitions == [(I, C), (C, S), (S, ID), (ID, CD), (CD, I)]
    assert robot.sessions == [MEETING]
    assert robot.listened == [FAST.listen_window_s]
    assert robot.identified_after == []  # nobody spoke: no identify()
    assert "wake" not in robot.sounds and robot.sounds[-1] == "sleep"


async def test_reminder_answered_goes_to_identify_without_wake_word(setup):
    robot, ctl = setup
    robot.speech = True
    assert ctl.request_reminder(reminder_grant, "m-1")
    await back_to_idle(ctl)
    assert ctl.transitions == [(I, C), (C, S), (S, ID), (ID, C), (C, S), (S, CD), (CD, I)]
    assert robot.sessions == [MEETING, GRANT]  # the announcement, then the guest's own session
    assert robot.identified_after == ["m-1"]  # the token server decides if it is their meeting


async def test_reminder_answered_by_anonymous(setup):
    robot, ctl = setup
    robot.speech = True
    robot.identify_result = None
    ctl.request_reminder(reminder_grant, "m-1")
    await back_to_idle(ctl)
    assert robot.sessions == [MEETING, ANON]
    assert robot.tokens == [None]


async def test_reminder_no_longer_pending_is_dropped_quietly(setup):
    robot, ctl = setup

    async def gone():
        return None  # 409

    assert ctl.request_reminder(gone, "m-1")
    await back_to_idle(ctl)
    assert robot.sessions == [] and robot.listened == []
    assert "error" not in robot.sounds
    assert ctl.transitions == [(I, C), (C, CD), (CD, I)]


async def test_announcement_room_left_after_announce_max_s():
    robot = FakeRobot()
    robot.session_gate = asyncio.Event()  # the agent never closes the room
    ctl = Controller(robot, Timing(identify_timeout_s=0.2, cooldown_s=0.01, announce_max_s=0.1))
    task = asyncio.create_task(ctl.run())
    await asyncio.sleep(0)
    ctl.request_reminder(reminder_grant, "m-1")
    await back_to_idle(ctl)
    assert (S, ID) in ctl.transitions  # still listens for an answer
    task.cancel()


async def test_reminder_refused_outside_idle(setup):
    robot, ctl = setup
    robot.session_gate = asyncio.Event()

    async def reminder_grant():
        raise AssertionError("must not be fetched")

    ctl.on_wake()
    await until(ctl, S)
    assert not ctl.request_reminder(reminder_grant)
    robot.session_gate.set()
    await back_to_idle(ctl)
    assert len(robot.sessions) == 1


async def test_wake_ignored_while_listening_after_a_reminder(setup):
    robot, ctl = setup
    gate = asyncio.Event()

    async def slow_listen(timeout):
        await gate.wait()
        return False

    robot.wait_for_speech = slow_listen
    ctl.request_reminder(reminder_grant, "m-1")
    await until(ctl, ID)
    assert not ctl.on_wake()
    gate.set()
    await back_to_idle(ctl)
