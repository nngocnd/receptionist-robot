"""Settings of the Postgres memory, read from the environment once.

agent.py loads the project-root .env into the environment first; this module never opens it.
MEMORY_PG_DSN and OPENROUTER_API_KEY are secrets: they are never logged or put in a repr.
"""

from dataclasses import dataclass, field
import os

OPENROUTER_URL = "https://openrouter.ai/api/v1"


def _float(name: str, default: float) -> float:
    return float(os.getenv(name) or default)


def _int(name: str, default: int) -> int:
    return int(os.getenv(name) or default)


@dataclass(frozen=True)
class Config:
    dsn: str = field(repr=False)
    api_key: str = field(repr=False)
    extract_model: str
    extract_timeout_s: float
    batch_turns: int
    batch_idle_s: float
    load_timeout_s: float
    episodic_limit: int
    retention_days: int
    context_turns: int = 4  # earlier turns sent with each batch, marked as already processed
    max_content_chars: int = 200

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            dsn=os.getenv("MEMORY_PG_DSN", ""),
            api_key=os.getenv("OPENROUTER_API_KEY", ""),
            extract_model=os.getenv("MEMORY_EXTRACT_MODEL", ""),
            extract_timeout_s=_float("MEMORY_EXTRACT_TIMEOUT_S", 20),
            batch_turns=_int("MEMORY_BATCH_TURNS", 6),
            batch_idle_s=_float("MEMORY_BATCH_IDLE_S", 45),
            load_timeout_s=_float("MEMORY_LOAD_TIMEOUT_S", 1),
            episodic_limit=_int("MEMORY_EPISODIC_LIMIT", 10),
            retention_days=_int("MEMORY_EPISODIC_RETENTION_DAYS", 90),
        )
