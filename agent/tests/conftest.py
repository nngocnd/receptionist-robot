"""Test setup. Tests that need Postgres run only when MEMORY_TEST_PG_DSN is set, and they WIPE
that database: point it at a throwaway one, never at the real memory.

    MEMORY_TEST_PG_DSN=postgresql://postgres@localhost:55432/memory_test python -m pytest
"""

import os
from pathlib import Path
import sys

import pytest

AGENT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT_DIR))

TEST_DSN = os.getenv("MEMORY_TEST_PG_DSN", "")
needs_pg = pytest.mark.skipif(not TEST_DSN, reason="MEMORY_TEST_PG_DSN not set")


@pytest.fixture
async def pool():
    import asyncpg

    from memory_pg.migrate import migrate

    conn = await asyncpg.connect(TEST_DSN)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    await migrate(TEST_DSN)
    p = await asyncpg.create_pool(TEST_DSN, min_size=1, max_size=4)
    yield p
    await p.close()
