"""Roadmap step 8: a guest who gives no ID code gets an anonymous session ("user_id": null).
It never loads or writes memory, and has no tool that stores something for the guest."""

import json
import os

import pytest

os.environ["MEMORY_PG_DSN"] = ""  # agent.py builds its memory at import: keep it off the network

import agent  # noqa: E402
import persona  # noqa: E402
from prompts import build_instructions  # noqa: E402


def meta(**kw) -> str:
    return json.dumps({"trigger": "wake_word", "meeting_id": None} | kw)


def anonymous() -> agent.Receptionist:
    return agent.Receptionist(None, "session-1", agent.MemoryContext(), persona.defaults())


class SpyMemory:
    """Records every call; an anonymous session must make none."""

    flush_timeout_s = 1.0

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def record(*args, **kwargs):
            self.calls.append(name)

        return record


# --- metadata --------------------------------------------------------------------------------


def test_null_user_id_is_anonymous():
    assert agent.parse_job_metadata(meta(user_id=None)).user_id is None


def test_missing_user_id_is_anonymous():
    assert agent.parse_job_metadata(json.dumps({"trigger": "wake_word"})).user_id is None


@pytest.mark.parametrize("bad", ["", "a b", 42, ["x"], "x" * 65])
def test_bad_user_id_still_refused(bad):
    with pytest.raises(ValueError):
        agent.parse_job_metadata(meta(user_id=bad))


def test_known_user_unchanged():
    assert agent.parse_job_metadata(meta(user_id="guest-7")).user_id == "guest-7"


# --- tools -----------------------------------------------------------------------------------


async def test_anonymous_session_has_no_guest_tools():
    r = anonymous()
    await r.drop_guest_tools()
    names = {agent.tool_name(t) for t in r.tools}
    assert "end_conversation" in names
    assert not names & agent.GUEST_TOOLS


def test_identified_session_keeps_guest_tools():
    r = agent.Receptionist("guest-1", "s", agent.MemoryContext(consent="granted"), persona.defaults())
    assert agent.GUEST_TOOLS <= {agent.tool_name(t) for t in r.tools}


async def test_guest_tools_refuse_without_writing(monkeypatch):
    """Even if the model somehow called them, nothing reaches memory or the persona store."""
    spy = SpyMemory()
    monkeypatch.setattr(agent, "MEMORY", spy)

    def no_store():
        raise AssertionError("persona store used in an anonymous session")

    monkeypatch.setattr(persona, "store", no_store)
    r = anonymous()
    assert await r.forget_guest(None) == agent.NOT_IDENTIFIED
    assert await r.record_memory_consent(None, True) == agent.NOT_IDENTIFIED
    assert await r.propose_persona_change(None, "name", "Dyno") == agent.NOT_IDENTIFIED
    assert await r.confirm_persona_change(None) == agent.NOT_IDENTIFIED
    assert spy.calls == []
    assert r.pending is None


# --- instructions ----------------------------------------------------------------------------


def test_anonymous_instructions_have_no_memory_or_persona_change_rules():
    text = build_instructions("", persona.defaults(), consent="unknown", identified=False)
    for word in ("forget_guest", "record_memory_consent", "propose_persona_change", "Long-term memory"):
        assert word not in text
    assert "ID code" in text


def test_anonymous_instructions_ignore_notes():
    text = build_instructions("- Works at ABC.", persona.defaults(), identified=False)
    assert "ABC" not in text


def test_identified_instructions_unchanged():
    text = build_instructions("", persona.defaults(), consent="unknown")
    for word in ("forget_guest", "record_memory_consent", "propose_persona_change", "Long-term memory"):
        assert word in text
    assert "Unidentified guest" not in text
