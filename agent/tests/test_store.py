"""PostgresMemory: queue, batching, consent gating, flush and forget, with a fake extractor."""

import asyncio
from dataclasses import replace

import pytest

from conftest import TEST_DSN, needs_pg
from memory_pg import db, repository as repo
from memory_pg.config import Config
from memory_pg.extract import EpisodicItem, ExtractionError, ExtractResult, PersonalItem
from memory_pg.store import PostgresMemory

pytestmark = needs_pg

CFG = Config(
    dsn=TEST_DSN, api_key="unused", extract_model="fake", extract_timeout_s=5,
    batch_turns=4, batch_idle_s=60, load_timeout_s=2, episodic_limit=10, retention_days=90,
)


class FakeExtractor:
    """Turns every guest line "key=value" into a personal fact, "did X" into an episode."""

    def __init__(self, fail: bool = False, delay: float = 0):
        self.calls: list[tuple[dict, list, list]] = []
        self.fail = fail
        self.delay = delay

    async def extract(self, stored, context, new):
        self.calls.append((dict(stored), list(context), list(new)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ExtractionError("boom")
        r = ExtractResult()
        for t in new:
            if t.role != "user":
                continue
            if "=" in t.text:
                k, v = t.text.split("=", 1)
                r.personal.append(PersonalItem(k, v, "update" if k in stored else "new"))
            elif t.text.startswith("did "):
                r.episodic.append(EpisodicItem(t.text, t.at))
        return r


@pytest.fixture
async def mem(pool):
    fake = FakeExtractor()
    m = PostgresMemory(CFG, extractor=fake)
    m.fake = fake
    yield m
    await db.close_pools()


def say(m, *lines, user="g1", session="s1"):
    for i, line in enumerate(lines):
        m.enqueue(user, session, "user" if i % 2 == 0 else "assistant", line)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0.05)


async def test_load_unknown_consent_and_no_notes(mem):
    ctx = await mem.load("g1")
    assert ctx.consent == "unknown" and ctx.notes == ""


async def test_load_after_writes_shows_notes(mem, pool):
    await repo.set_consent(pool, "g1", "s0", True)
    await repo.store_batch(pool, "g1", "s0", [PersonalItem("name", "Tên là Minh.", "new")], [])
    ctx = await mem.load("g1")
    assert ctx.consent == "granted"
    assert "Tên là Minh." in ctx.notes
    assert ctx.load_ms < 1000


async def test_refused_guest_shows_nothing(mem, pool):
    await repo.set_consent(pool, "g1", "s0", True)
    await repo.store_batch(pool, "g1", "s0", [PersonalItem("name", "Minh.", "new")], [])
    await mem.set_consent("g1", "s0", False)  # also erases what the yes stored
    ctx = await mem.load("g1")
    assert ctx.consent == "refused" and ctx.notes == ""
    assert await repo.fetch_personal(pool, "g1") == []


async def test_batch_runs_after_n_turns_with_context(mem, pool):
    await repo.set_consent(pool, "g1", "s0", True)
    say(mem, "name=Minh.", "ok", "company=FPT.", "noted")
    await settle()
    assert len(mem.fake.calls) == 1
    say(mem, "did visit FPT", "ok", "hello", "hi")
    await settle()
    assert len(mem.fake.calls) == 2
    stored, context, new = mem.fake.calls[1]
    assert stored == {"company": "FPT.", "name": "Minh."}
    assert [t.text for t in context] == ["name=Minh.", "ok", "company=FPT.", "noted"]
    assert [t.text for t in new][0] == "did visit FPT"
    await mem.flush("g1", "s1")
    assert len(await repo.fetch_episodic(pool, "g1", 10, 90)) == 1


async def test_idle_timer_triggers_a_batch(pool):
    fake = FakeExtractor()
    m = PostgresMemory(replace(CFG, batch_idle_s=0.3), extractor=fake)
    await repo.set_consent(pool, "g1", "s0", True)
    say(m, "name=Minh.")
    await asyncio.sleep(0.8)
    assert len(fake.calls) == 1
    await m.flush("g1", "s1")
    await db.close_pools()


async def test_turns_wait_for_consent_then_go(mem, pool):
    say(mem, "name=Minh.", "May I remember you?", "company=FPT.", "ok", "role=Dev.")
    await settle()
    assert mem.fake.calls == []  # 5 turns >= batch size, but no consent yet
    await mem.set_consent("g1", "s1", True)
    await settle()
    assert len(mem.fake.calls) == 1
    assert len(mem.fake.calls[0][2]) == 5  # everything said before the yes
    assert dict(await repo.fetch_personal(pool, "g1")) == {
        "company": "FPT.", "name": "Minh.", "role": "Dev."
    }


async def test_flush_without_consent_drops_turns(mem, pool):
    say(mem, "name=Minh.", "ok")
    await mem.flush("g1", "s1")
    assert mem.fake.calls == []
    assert await pool.fetchval("SELECT count(*) FROM personal_memory") == 0


async def test_flush_processes_the_rest(mem, pool):
    await repo.set_consent(pool, "g1", "s0", True)
    say(mem, "name=Minh.", "ok")
    await mem.flush("g1", "s1")
    assert len(mem.fake.calls) == 1
    assert await repo.fetch_personal(pool, "g1") == [("name", "Minh.")]
    mem.enqueue("g1", "s1", "user", "late=turn")  # after flush: a new session state, ignored
    await mem.flush("g1", "s1")


async def test_flush_waits_for_batch_in_flight(pool):
    fake = FakeExtractor(delay=0.5)
    m = PostgresMemory(replace(CFG, batch_turns=2), extractor=fake)
    await repo.set_consent(pool, "g1", "s0", True)
    say(m, "name=Minh.", "ok")
    await asyncio.sleep(0.1)  # first batch is extracting
    say(m, "company=FPT.")
    await m.flush("g1", "s1")
    assert len(fake.calls) == 2
    assert dict(await repo.fetch_personal(pool, "g1")) == {"name": "Minh.", "company": "FPT."}
    await db.close_pools()


async def test_failed_extraction_drops_batch_and_continues(pool):
    fake = FakeExtractor(fail=True)
    m = PostgresMemory(replace(CFG, batch_turns=2), extractor=fake)
    await repo.set_consent(pool, "g1", "s0", True)
    say(m, "name=Minh.", "ok")
    await settle()
    fake.fail = False
    say(m, "company=FPT.", "ok")
    await settle()
    assert len(fake.calls) == 2
    assert await repo.fetch_personal(pool, "g1") == [("company", "FPT.")]
    await m.flush("g1", "s1")
    await db.close_pools()


async def test_forget_during_session_writes_nothing_afterwards(mem, pool):
    await repo.set_consent(pool, "g1", "s0", True)
    say(mem, "name=Minh.", "ok", "company=FPT.", "ok")
    await settle()
    say(mem, "role=Dev.")
    n = await mem.forget("g1")
    assert n >= 3
    say(mem, "hobby=chess", "ok", "x=y", "ok")
    await mem.flush("g1", "s1")
    for table in ("personal_memory", "episodic_memory", "memory_consent"):
        assert await pool.fetchval(f"SELECT count(*) FROM {table}") == 0


async def test_database_down_at_load_returns_empty(pool):
    m = PostgresMemory(replace(CFG, dsn="postgresql://postgres@localhost:1/none", load_timeout_s=1))
    ctx = await m.load("g1")
    assert ctx.consent == "unavailable" and ctx.notes == ""
    await db.close_pools()


async def test_database_down_during_session_never_raises(pool):
    fake = FakeExtractor()
    m = PostgresMemory(
        replace(CFG, dsn="postgresql://postgres@localhost:1/none", batch_turns=2), extractor=fake
    )
    say(m, "name=Minh.", "ok", "company=FPT.", "ok")
    await settle()
    await m.flush("g1", "s1")
    assert fake.calls == []
    await db.close_pools()
