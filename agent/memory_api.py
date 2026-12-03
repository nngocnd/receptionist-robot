"""The only memory interface agent.py uses, so it does not know the backend.

The backend is memory_pg (Postgres: personal + episodic memory, batch extraction during the
session; docs/step6-memory.md).

The user_id always comes from the job metadata, never from a model. No method may end the
session: load() returns an empty context on failure, and the write path only logs.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

# granted: write and show memory | refused: don't ask, don't write | unknown: ask the guest
# unavailable: the backend can't say (down): don't ask, nothing is shown
Consent = Literal["granted", "refused", "unknown", "unavailable"]


@dataclass
class MemoryContext:
    notes: str = ""  # ready for build_instructions(); "" when there is nothing or on failure
    consent: Consent = "unavailable"
    load_ms: float = 0.0


class MemoryStore(Protocol):
    flush_timeout_s: float

    def warm_up(self) -> None:
        """Blocking setup, from the worker's prewarm thread."""

    async def load(self, user_id: str) -> MemoryContext:
        """At session start, no model call. Never raises."""

    def enqueue(self, user_id: str, session_id: str, role: str, text: str) -> None:
        """Non-blocking; called on every finished transcript turn."""

    async def flush(self, user_id: str, session_id: str) -> None:
        """Process what is left; from the shutdown callback."""

    async def set_consent(self, user_id: str, session_id: str, granted: bool) -> None:
        """The guest's answer to "may I remember you?". Raises if it could not be saved."""

    async def forget(self, user_id: str) -> int:
        """Delete everything about this guest; returns rows deleted. Raises on failure."""

    async def aclose(self) -> None:
        """Close what this event loop opened (DB pool, HTTP clients). Last thing a job does:
        sockets still open when the job's loop closes can crash the worker on Windows."""


def create_memory() -> MemoryStore:
    from memory_pg.store import PostgresMemory

    return PostgresMemory()
