"""PostgresMemory: the memory_api.MemoryStore interface on Postgres.

Per session, turns wait in an in-process list. A background task takes them as one batch when
MEMORY_BATCH_TURNS new turns are waiting, or MEMORY_BATCH_IDLE_S after the last batch if at
least one is. One batch runs at a time per session, in order. flush() at shutdown processes the
rest. If the process crashes, the batch not yet processed is lost; earlier ones are stored.

Turns are held, not processed, until the guest agreed to be remembered. If the session ends
without a yes, or with a no, they are dropped.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import logging
import time

from prompts import render_memory_notes

from . import db, repository
from .config import Config
from .extract import LOCAL_TZ, ExtractionError, Extractor, Turn

logger = logging.getLogger("memory.pg")


@dataclass
class _Session:
    user_id: str
    session_id: str
    pending: list[Turn] = field(default_factory=list)
    processed: list[Turn] = field(default_factory=list)  # the last few, as context
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # held while a batch runs
    last_batch: float = field(default_factory=time.monotonic)
    closed: bool = False  # flush() started: no more turns, the worker stops
    forgotten: bool = False  # forget() ran: nothing more is written
    task: asyncio.Task | None = None


class PostgresMemory:
    def __init__(self, cfg: Config | None = None, extractor: Extractor | None = None) -> None:
        self.cfg = cfg or Config.from_env()
        self._extractor = extractor
        self._sessions: dict[str, _Session] = {}

    @property
    def flush_timeout_s(self) -> float:
        # A batch may be in flight when the session ends, then the final one runs.
        return 2 * self.cfg.extract_timeout_s + 10

    def _get_extractor(self) -> Extractor | None:
        if self._extractor is None:
            try:
                self._extractor = Extractor(
                    self.cfg.api_key,
                    self.cfg.extract_model,
                    self.cfg.extract_timeout_s,
                    self.cfg.max_content_chars,
                )
            except RuntimeError as e:
                logger.warning("memory extraction off: %s", e)
        return self._extractor

    async def _pool(self):
        return await db.get_pool(self.cfg.dsn)

    # --- setup ----------------------------------------------------------------------------

    def warm_up(self) -> None:
        """Blocking, from the worker's prewarm thread: drop episodic rows past retention."""

        async def prune() -> None:
            import asyncpg

            conn = await asyncpg.connect(self.cfg.dsn, timeout=5)
            try:
                status = await conn.execute(
                    "DELETE FROM episodic_memory"
                    " WHERE occurred_at < now() - make_interval(days => $1)",
                    self.cfg.retention_days,
                )
                if (n := int(status.split()[-1])) > 0:
                    logger.info("episodic memory pruned rows=%d", n)
            finally:
                await conn.close()

        self._get_extractor()  # logs once if extraction is not configured
        if self.cfg.dsn:
            asyncio.run(prune())

    # --- read path ------------------------------------------------------------------------

    async def load(self, user_id: str):
        from memory_api import MemoryContext  # avoids an import cycle at module load

        start = time.perf_counter()

        async def fetch():
            pool = await self._pool()
            return await asyncio.gather(
                repository.fetch_consent(pool, user_id),
                repository.fetch_personal(pool, user_id),
                repository.fetch_episodic(
                    pool, user_id, self.cfg.episodic_limit, self.cfg.retention_days
                ),
                return_exceptions=True,
            )

        try:
            consent, personal, episodic = await asyncio.wait_for(fetch(), self.cfg.load_timeout_s)
        except Exception as e:
            logger.warning("memory load failed user=%s: %s: %s", user_id, type(e).__name__, e)
            return MemoryContext(load_ms=(time.perf_counter() - start) * 1000)

        for name, part in (("consent", consent), ("personal", personal), ("episodic", episodic)):
            if isinstance(part, BaseException):
                logger.warning("memory load: %s query failed user=%s: %s", name, user_id, part)
        if isinstance(consent, BaseException):
            # Not knowing the consent, the robot neither asks nor shows anything.
            return MemoryContext(load_ms=(time.perf_counter() - start) * 1000)
        state = consent or "unknown"
        notes = ""
        if state == repository.GRANTED:
            facts = [] if isinstance(personal, BaseException) else [c for _, c in personal]
            events = [] if isinstance(episodic, BaseException) else [
                (at.astimezone(LOCAL_TZ).date().isoformat(), c) for at, c in episodic
            ]
            notes = render_memory_notes(facts, events)
        return MemoryContext(notes=notes, consent=state, load_ms=(time.perf_counter() - start) * 1000)

    # --- write path -----------------------------------------------------------------------

    def enqueue(self, user_id: str, session_id: str, role: str, text: str) -> None:
        if role not in ("user", "assistant") or not text or not text.strip():
            return
        s = self._sessions.get(session_id)
        if s is None:
            s = self._sessions[session_id] = _Session(user_id, session_id)
            s.task = asyncio.create_task(self._worker(s), name=f"memory-{session_id}")
        if s.closed or s.forgotten:
            return
        s.pending.append(Turn(role, text.strip(), datetime.now(LOCAL_TZ)))
        s.wake.set()

    def _due(self, s: _Session) -> bool:
        if not s.pending:
            return False
        idle = time.monotonic() - s.last_batch >= self.cfg.batch_idle_s
        return len(s.pending) >= self.cfg.batch_turns or idle

    async def _worker(self, s: _Session) -> None:
        while not s.closed:
            timeout = None
            if s.pending:
                timeout = max(0.0, s.last_batch + self.cfg.batch_idle_s - time.monotonic())
            try:
                await asyncio.wait_for(s.wake.wait(), timeout)
            except TimeoutError:
                pass
            s.wake.clear()
            if not s.closed and self._due(s):
                await self._run_batch(s)

    async def _run_batch(self, s: _Session, final: bool = False) -> None:
        async with s.lock:
            if s.forgotten or not s.pending:
                return
            s.last_batch = time.monotonic()
            try:
                pool = await self._pool()
                consent = await repository.fetch_consent(pool, s.user_id)
            except Exception as e:
                logger.warning("memory batch dropped user=%s turns=%d: database: %s",
                               s.user_id, len(s.pending), e)
                s.pending.clear()
                return
            if consent != repository.GRANTED:
                if consent == repository.REFUSED or final:
                    logger.info("memory turns dropped user=%s turns=%d: consent %s",
                                s.user_id, len(s.pending), consent or "not given")
                    s.pending.clear()
                return  # not answered yet: keep the turns until the guest answers

            batch, s.pending = s.pending, []
            context = s.processed[-self.cfg.context_turns:]
            s.processed = (context + batch)[-self.cfg.context_turns:]
            if not any(t.role == "user" for t in batch):
                return
            extractor = self._get_extractor()
            if extractor is None:
                return
            try:
                stored = dict(await repository.fetch_personal(pool, s.user_id))
                result = await extractor.extract(stored, context, batch)
                for reason in result.dropped:
                    logger.info("memory item dropped user=%s: %s", s.user_id, reason)
                if s.forgotten:
                    return
                stats = await repository.store_batch(
                    pool, s.user_id, s.session_id, result.personal, result.episodic
                )
            except ExtractionError as e:
                logger.warning("memory batch dropped user=%s turns=%d: %s",
                               s.user_id, len(batch), e)
                return
            except Exception as e:
                logger.warning("memory batch dropped user=%s turns=%d: %s: %s",
                               s.user_id, len(batch), type(e).__name__, e)
                return
            logger.info(
                "memory batch stored user=%s turns=%d personal +%d ~%d =%d episodic +%d =%d"
                " extract_s=%.2f cost=%s",
                s.user_id, len(batch), stats.inserted, stats.superseded, stats.ignored,
                stats.episodic_inserted, stats.episodic_ignored, result.latency_s,
                result.usage.get("cost", "?"),
            )

    async def flush(self, user_id: str, session_id: str) -> None:
        s = self._sessions.pop(session_id, None)
        if s is None:
            return
        s.closed = True
        s.wake.set()
        if s.task is not None:
            await s.task  # lets a batch in flight finish
        await self._run_batch(s, final=True)

    # --- consent and forget ---------------------------------------------------------------

    async def set_consent(self, user_id: str, session_id: str, granted: bool) -> None:
        pool = await self._pool()
        if granted:
            await repository.set_consent(pool, user_id, session_id, True)
        else:
            # "Don't remember me" also removes what an earlier yes stored.
            for s in self._user_sessions(user_id):
                s.pending.clear()
            await repository.forget(pool, user_id)
            await repository.set_consent(pool, user_id, session_id, False)
        for s in self._user_sessions(user_id):
            s.last_batch = float("-inf")  # turns held for the answer are due now
            s.wake.set()
        logger.info("memory consent user=%s %s", user_id, "granted" if granted else "refused")

    async def forget(self, user_id: str) -> int:
        for s in self._user_sessions(user_id):
            s.forgotten = True
            s.pending.clear()
        for s in self._user_sessions(user_id):
            async with s.lock:  # wait for a batch in flight; it sees `forgotten` or no consent
                pass
        pool = await self._pool()
        n = await repository.forget(pool, user_id)
        logger.info("memory erased user=%s rows=%d", user_id, n)
        return n

    async def aclose(self) -> None:
        # Sessions of this loop still running (another job on the same loop) keep their pool.
        loop = asyncio.get_running_loop()
        if any(s.task is not None and s.task.get_loop() is loop and not s.task.done()
               for s in self._sessions.values()):
            return
        if self._extractor is not None:
            await self._extractor.aclose()
        await db.close_pools()

    def _user_sessions(self, user_id: str) -> list[_Session]:
        return [s for s in self._sessions.values() if s.user_id == user_id]
