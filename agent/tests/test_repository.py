"""Resolution, transactions, consent and forget against a real Postgres."""

from datetime import datetime, timedelta

import asyncpg
import pytest

from conftest import needs_pg
from memory_pg import repository as repo
from memory_pg.extract import LOCAL_TZ, EpisodicItem, PersonalItem

pytestmark = needs_pg
NOW = datetime.now(LOCAL_TZ)


async def _personal_rows(pool, user):
    return await pool.fetch(
        "SELECT key, content, status, superseded_by, id FROM personal_memory"
        " WHERE user_id = $1 ORDER BY created_at, status", user
    )


async def test_nothing_is_written_without_consent(pool):
    stats = await repo.store_batch(pool, "g1", "s1", [PersonalItem("name", "Minh.", "new")], [])
    assert stats.skipped_no_consent
    assert await _personal_rows(pool, "g1") == []
    await repo.set_consent(pool, "g1", "s1", False)
    stats = await repo.store_batch(pool, "g1", "s1", [PersonalItem("name", "Minh.", "new")], [])
    assert stats.skipped_no_consent


async def test_personal_insert_ignore_supersede(pool):
    await repo.set_consent(pool, "g1", "s1", True)
    s = await repo.store_batch(pool, "g1", "s1", [PersonalItem("company", "Làm ở FPT.", "new")], [])
    assert (s.inserted, s.ignored, s.superseded) == (1, 0, 0)

    # Same text up to case, diacritics and punctuation: ignored without asking the model.
    s = await repo.store_batch(pool, "g1", "s1", [PersonalItem("company", "lam o FPT", "update")], [])
    assert (s.inserted, s.ignored) == (0, 1)
    # Different text the model marked "same": ignored.
    s = await repo.store_batch(pool, "g1", "s1", [PersonalItem("company", "Works at FPT.", "same")], [])
    assert (s.inserted, s.ignored) == (0, 1)

    s = await repo.store_batch(pool, "g1", "s2", [PersonalItem("company", "Làm ở Viettel.", "update")], [])
    assert (s.inserted, s.superseded) == (1, 1)
    rows = await _personal_rows(pool, "g1")
    old = next(r for r in rows if r["status"] == "superseded")
    new = next(r for r in rows if r["status"] == "active")
    assert old["content"] == "Làm ở FPT." and old["superseded_by"] == new["id"]
    assert await repo.fetch_personal(pool, "g1") == [("company", "Làm ở Viettel.")]


async def test_episodic_insert_and_in_session_dedupe(pool):
    await repo.set_consent(pool, "g1", "s1", True)
    ev = [EpisodicItem("Đến gặp FPT.", NOW), EpisodicItem("đến gặp fpt", NOW)]
    s = await repo.store_batch(pool, "g1", "s1", [], ev)
    assert (s.episodic_inserted, s.episodic_ignored) == (1, 1)
    s = await repo.store_batch(pool, "g1", "s1", [], [EpisodicItem("Đến gặp FPT!", NOW)])
    assert (s.episodic_inserted, s.episodic_ignored) == (0, 1)
    # Another session: the same visit happened again, so it is stored again.
    s = await repo.store_batch(pool, "g1", "s2", [], [EpisodicItem("Đến gặp FPT.", NOW)])
    assert s.episodic_inserted == 1


async def test_episodic_load_is_recent_and_oldest_first(pool):
    await repo.set_consent(pool, "g1", "s1", True)
    items = [EpisodicItem(f"visit {i}", NOW - timedelta(days=i)) for i in range(12)]
    items.append(EpisodicItem("too old", NOW - timedelta(days=100)))
    await repo.store_batch(pool, "g1", "s1", [], items)
    got = await repo.fetch_episodic(pool, "g1", limit=10, days=90)
    assert [c for _, c in got] == [f"visit {i}" for i in range(9, -1, -1)]
    assert await repo.prune_episodic(pool, 90) == 1


async def test_batch_with_both_types_is_all_or_nothing(pool):
    await repo.set_consent(pool, "g1", "s1", True)
    s = await repo.store_batch(
        pool, "g1", "s1", [PersonalItem("name", "Minh.", "new")], [EpisodicItem("Visited.", NOW)]
    )
    assert s.inserted == 1 and s.episodic_inserted == 1

    # An episodic row that the database rejects (NUL byte) rolls back the personal row too.
    with pytest.raises(asyncpg.PostgresError):
        await repo.store_batch(
            pool, "g1", "s1", [PersonalItem("role", "Engineer.", "new")],
            [EpisodicItem("bad\x00row", NOW)],
        )
    assert await repo.fetch_personal(pool, "g1") == [("name", "Minh.")]
    assert len(await repo.fetch_episodic(pool, "g1", 10, 90)) == 1


async def test_concurrent_insert_of_same_key_is_retried_as_update(pool):
    await repo.set_consent(pool, "g1", "s1", True)
    # The other session inserts the key right after our first attempt read the active rows,
    # so our insert hits the unique index. The retry reads again and supersedes its row.
    original = repo._store
    attempts = []

    class RacingConn:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        async def fetch(self, query, *args):
            rows = await self._conn.fetch(query, *args)
            if "status = 'active' FOR UPDATE" in query:
                await pool.execute(
                    "INSERT INTO personal_memory (user_id, key, content) VALUES ('g1', 'name', 'Lan.')"
                )
            return rows

    async def racing_store(conn, *args):
        attempts.append(1)
        return await original(RacingConn(conn) if len(attempts) == 1 else conn, *args)

    repo._store = racing_store
    try:
        s = await repo.store_batch(pool, "g1", "s1", [PersonalItem("name", "Minh.", "new")], [])
    finally:
        repo._store = original
    assert len(attempts) == 2
    assert s.inserted == 1 and s.superseded == 1
    assert await repo.fetch_personal(pool, "g1") == [("name", "Minh.")]
    statuses = sorted(r["status"] for r in await _personal_rows(pool, "g1"))
    assert statuses == ["active", "superseded"]


async def test_forget_removes_everything_of_one_guest_only(pool):
    for user in ("g1", "g2"):
        await repo.set_consent(pool, user, "s", True)
        await repo.store_batch(pool, user, "s", [PersonalItem("name", "A.", "new")], [EpisodicItem("V.", NOW)])
        await repo.store_batch(pool, user, "s2", [PersonalItem("name", "B.", "update")], [])
    n = await repo.forget(pool, "g1")
    assert n == 1 + 1 + 2  # consent, episodic, personal (active + superseded)
    for table in ("personal_memory", "episodic_memory", "memory_consent"):
        assert await pool.fetchval(f"SELECT count(*) FROM {table} WHERE user_id = 'g1'") == 0
        assert await pool.fetchval(f"SELECT count(*) FROM {table} WHERE user_id = 'g2'") > 0
    assert await repo.fetch_consent(pool, "g1") is None
