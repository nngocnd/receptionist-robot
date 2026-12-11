"""All SQL of the memory. Every function takes the user_id from the agent, never from a model.

Write rule: store_batch writes only while the guest's consent row says 'granted', checked
inside its own transaction with a row lock. forget() deletes that row in its transaction, so a
batch and a forget can't interleave: either the batch lands first and is deleted with the rest,
or the batch finds no consent and writes nothing.
"""

from dataclasses import dataclass
from datetime import datetime
import uuid

import asyncpg

from .extract import EpisodicItem, PersonalItem
from .text import normalize

GRANTED, REFUSED = "granted", "refused"


@dataclass
class StoreStats:
    inserted: int = 0
    superseded: int = 0
    ignored: int = 0
    episodic_inserted: int = 0
    episodic_ignored: int = 0
    skipped_no_consent: bool = False


# --- read path ------------------------------------------------------------------------------

async def fetch_personal(pool: asyncpg.Pool, user_id: str) -> list[tuple[str, str]]:
    """Active facts as (key, content), ordered by key."""
    rows = await pool.fetch(
        "SELECT key, content FROM personal_memory"
        " WHERE user_id = $1 AND status = 'active' ORDER BY key",
        user_id,
    )
    return [(r["key"], r["content"]) for r in rows]


async def fetch_episodic(
    pool: asyncpg.Pool, user_id: str, limit: int, days: int
) -> list[tuple[datetime, str]]:
    """The newest `limit` events of the last `days` days, returned oldest first."""
    rows = await pool.fetch(
        "SELECT occurred_at, content FROM episodic_memory"
        " WHERE user_id = $1 AND occurred_at >= now() - make_interval(days => $3)"
        " ORDER BY occurred_at DESC LIMIT $2",
        user_id, limit, days,
    )
    return [(r["occurred_at"], r["content"]) for r in reversed(rows)]


async def fetch_consent(pool: asyncpg.Pool, user_id: str) -> str | None:
    return await pool.fetchval("SELECT status FROM memory_consent WHERE user_id = $1", user_id)


async def set_consent(pool: asyncpg.Pool, user_id: str, session_id: str, granted: bool) -> None:
    await pool.execute(
        "INSERT INTO memory_consent (user_id, status, source_session_id) VALUES ($1, $2, $3)"
        " ON CONFLICT (user_id) DO UPDATE SET status = EXCLUDED.status,"
        " source_session_id = EXCLUDED.source_session_id, decided_at = now()",
        user_id, GRANTED if granted else REFUSED, session_id,
    )


# --- write path -----------------------------------------------------------------------------

async def _store(
    conn: asyncpg.Connection,
    user_id: str,
    session_id: str,
    personal: list[PersonalItem],
    episodic: list[EpisodicItem],
) -> StoreStats:
    stats = StoreStats()
    async with conn.transaction():
        consent = await conn.fetchval(
            "SELECT status FROM memory_consent WHERE user_id = $1 FOR SHARE", user_id
        )
        if consent != GRANTED:
            stats.skipped_no_consent = True
            return stats

        active = {
            r["key"]: r
            for r in await conn.fetch(
                "SELECT id, key, content FROM personal_memory"
                " WHERE user_id = $1 AND status = 'active' FOR UPDATE",
                user_id,
            )
        }
        for item in personal:
            current = active.get(item.key)
            if current is not None and (
                item.status == "same" or normalize(current["content"]) == normalize(item.content)
            ):
                stats.ignored += 1
                continue
            new_id = uuid.uuid4()
            if current is not None:
                # Free the unique (user_id, key) slot first; superseded_by is checked at commit.
                await conn.execute(
                    "UPDATE personal_memory SET status = 'superseded', superseded_by = $2,"
                    " updated_at = now() WHERE id = $1",
                    current["id"], new_id,
                )
                stats.superseded += 1
            await conn.execute(
                "INSERT INTO personal_memory (id, user_id, key, content, source_session_id)"
                " VALUES ($1, $2, $3, $4, $5)",
                new_id, user_id, item.key, item.content, session_id,
            )
            active[item.key] = {"id": new_id, "key": item.key, "content": item.content}
            stats.inserted += 1

        if episodic:
            seen = {
                normalize(r["content"])
                for r in await conn.fetch(
                    "SELECT content FROM episodic_memory"
                    " WHERE user_id = $1 AND source_session_id = $2",
                    user_id, session_id,
                )
            }
            for item in episodic:
                norm = normalize(item.content)
                if norm in seen:
                    stats.episodic_ignored += 1
                    continue
                seen.add(norm)
                await conn.execute(
                    "INSERT INTO episodic_memory (user_id, content, occurred_at, source_session_id)"
                    " VALUES ($1, $2, $3, $4)",
                    user_id, item.content, item.occurred_at, session_id,
                )
                stats.episodic_inserted += 1
    return stats


async def store_batch(
    pool: asyncpg.Pool,
    user_id: str,
    session_id: str,
    personal: list[PersonalItem],
    episodic: list[EpisodicItem],
) -> StoreStats:
    """Resolve the items against what is stored and write them, all in one transaction.

    Another session of the same guest may insert the same key between our read and our insert;
    the unique index then rejects the transaction, and it is retried once, as an update.
    """
    async with pool.acquire() as conn:
        try:
            return await _store(conn, user_id, session_id, personal, episodic)
        except asyncpg.UniqueViolationError:
            return await _store(conn, user_id, session_id, personal, episodic)


async def forget(pool: asyncpg.Pool, user_id: str) -> int:
    """Delete every row of this guest, consent included. Returns the rows deleted."""
    async with pool.acquire() as conn, conn.transaction():
        consent = await conn.execute("DELETE FROM memory_consent WHERE user_id = $1", user_id)
        episodic = await conn.execute("DELETE FROM episodic_memory WHERE user_id = $1", user_id)
        # superseded_by points inside the same guest's rows: one DELETE removes them all.
        personal = await conn.execute("DELETE FROM personal_memory WHERE user_id = $1", user_id)
    return sum(int(status.split()[-1]) for status in (consent, episodic, personal))


async def prune_episodic(pool: asyncpg.Pool | asyncpg.Connection, days: int) -> int:
    """Delete episodic rows older than the retention period, for every guest. Called at worker
    prewarm (store.warm_up), on a connection of its own."""
    status = await pool.execute(
        "DELETE FROM episodic_memory WHERE occurred_at < now() - make_interval(days => $1)", days
    )
    return int(status.split()[-1])
