"""Meeting reminders on the token-server side (Roadmap step 9, docs/step9-schedule.md).

The agent books meetings into the `meeting` table (agent/migrations/002_meeting.sql). Robots
never read the database: they poll GET /schedule/due and start a reminder with
POST /session/reminder, both here. The robot id always comes from the robot's key.
"""

import asyncio
import logging
import uuid

import asyncpg

log = logging.getLogger("uvicorn.error")


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip())
    except ValueError:
        return None


class Schedule:
    """Raises on a database error; the endpoints turn that into 503."""

    def __init__(self, dsn: str, pool: asyncpg.Pool | None = None) -> None:
        self._dsn = dsn
        self._pool = pool
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self._dsn or self._pool)

    async def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    self._pool = await asyncpg.create_pool(
                        self._dsn, min_size=1, max_size=4, command_timeout=5
                    )
        return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def mark_missed(self) -> int:
        """Pending meetings that started without their reminder: no reminder will run for them."""
        pool = await self.pool()
        status = await pool.execute(
            "UPDATE meeting SET status = 'missed', updated_at = now()"
            " WHERE status = 'pending' AND starts_at <= now()"
        )
        if (n := int(status.split()[-1])) > 0:
            log.info("meetings missed: %d", n)
        return n

    async def due(self, robot_id: str) -> list[dict]:
        """This robot's pending meetings whose reminder time has come and that have not started.
        No guest name or details: the robot does not need them."""
        await self.mark_missed()
        pool = await self.pool()
        rows = await pool.fetch(
            """SELECT id, remind_at, starts_at FROM meeting
               WHERE robot_id = $1 AND status = 'pending'
                 AND remind_at <= now() AND starts_at > now()
               ORDER BY starts_at""",
            robot_id,
        )
        return [
            {
                "meeting_id": str(r["id"]),
                "remind_at": r["remind_at"].isoformat(),
                "starts_at": r["starts_at"].isoformat(),
            }
            for r in rows
        ]

    async def claim(self, robot_id: str, meeting_id: str) -> bool:
        """Mark the meeting reminded, in one statement, so a reminder runs once. False: it is not
        this robot's, or not pending any more, or it has started."""
        mid = _uuid(meeting_id)
        if mid is None:
            return False
        pool = await self.pool()
        row = await pool.fetchrow(
            """UPDATE meeting SET status = 'reminded', reminded_at = now(), updated_at = now()
               WHERE id = $1 AND robot_id = $2 AND status = 'pending' AND starts_at > now()
               RETURNING id""",
            mid, robot_id,
        )
        return row is not None

    async def owned_reminded(self, robot_id: str, meeting_id: str, user_id: str) -> bool:
        """For "after_reminder": the meeting this robot just announced belongs to this guest."""
        mid = _uuid(meeting_id)
        if mid is None:
            return False
        pool = await self.pool()
        return bool(
            await pool.fetchval(
                """SELECT 1 FROM meeting
                   WHERE id = $1 AND robot_id = $2 AND user_id = $3 AND status = 'reminded'""",
                mid, robot_id, user_id,
            )
        )
