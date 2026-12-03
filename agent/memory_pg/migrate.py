"""Apply the SQL files in agent/migrations/ that have not run yet, in name order.

    cd agent && python -m memory_pg.migrate

Safe to run from several processes at once: an advisory lock serializes them, and all
pending files run in one transaction, so a failing file leaves nothing half-applied.
"""

import asyncio
import logging
import os
from pathlib import Path

import asyncpg

logger = logging.getLogger("memory.migrate")

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_LOCK_KEY = "memory_pg.migrate"


async def migrate(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Returns the versions applied by this call."""
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _LOCK_KEY)
            await conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                     version    text PRIMARY KEY,
                     applied_at timestamptz NOT NULL DEFAULT now())"""
            )
            done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
            applied = []
            for path in sorted(directory.glob("*.sql")):
                if path.stem in done:
                    continue
                logger.info("applying migration %s", path.stem)
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.stem)
                applied.append(path.stem)
            return applied
    finally:
        await conn.close()


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")  # project-root .env, like agent.py
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    dsn = os.getenv("MEMORY_PG_DSN")
    if not dsn:
        raise SystemExit("MEMORY_PG_DSN is not set")
    applied = asyncio.run(migrate(dsn))
    logger.info("applied: %s", ", ".join(applied) if applied else "nothing, already up to date")


if __name__ == "__main__":
    main()
