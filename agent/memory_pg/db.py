"""asyncpg connection pool, opened on first use.

One pool per event loop: an asyncpg pool can't be used from another loop, and tests or a
worker process may run more than one. The DSN holds a password: it is never logged.
"""

import asyncio

import asyncpg

# Keyed by the loop object, not id(loop): an id can be reused once a loop is closed.
_pools: dict[asyncio.AbstractEventLoop, asyncpg.Pool] = {}
_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}


async def get_pool(dsn: str) -> asyncpg.Pool:
    if not dsn:
        raise RuntimeError("MEMORY_PG_DSN is not set")
    key = asyncio.get_running_loop()
    if (pool := _pools.get(key)) is not None:
        return pool
    _drop_dead_pools()
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        if key not in _pools:
            # Small and short: a guest is waiting on the read path; the write path is one
            # transaction per batch.
            _pools[key] = await asyncpg.create_pool(
                dsn, min_size=1, max_size=4, command_timeout=5
            )
        return _pools[key]


def _drop_dead_pools() -> None:
    """A job's loop closes when the job ends; its pool can't be closed politely any more.
    terminate() drops the sockets without the loop, so connections don't pile up."""
    for loop in [lp for lp in _pools if lp.is_closed()]:
        pool = _pools.pop(loop)
        _locks.pop(loop, None)
        try:
            pool.terminate()
        except Exception:
            pass


async def close_pools() -> None:
    key = asyncio.get_running_loop()
    _locks.pop(key, None)
    if (pool := _pools.pop(key, None)) is not None:
        await pool.close()
