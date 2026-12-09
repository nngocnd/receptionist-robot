"""forget_guest's share of Voice ID (Roadmap step 10): the guest's voice print goes with their
memory, so the robot stops recognizing them. Token-server owns the table (voiceid.py); the agent
only deletes from it."""

from memory_pg import db


class VoiceProfiles:
    def __init__(self, dsn: str, pool=None) -> None:
        self._dsn = dsn
        self._fixed_pool = pool  # tests

    async def forget(self, user_id: str) -> int:
        if not (self._dsn or self._fixed_pool):
            return 0
        pool = self._fixed_pool or await db.get_pool(self._dsn)
        status = await pool.execute("DELETE FROM voice_profile WHERE user_id = $1", user_id)
        return int(status.split()[-1])
