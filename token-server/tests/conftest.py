"""Test setup. Tests that need Postgres run only when MEMORY_TEST_PG_DSN is set, and they WIPE
that database: point it at a throwaway one, never at the real one.

    cd token-server && MEMORY_TEST_PG_DSN=postgresql://postgres@localhost:55432/memory_test python -m pytest
"""

import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# main.py reads these at import; the tests never talk to LiveKit.
os.environ.update(
    LIVEKIT_URL="wss://test.invalid", LIVEKIT_API_KEY="test-key",
    LIVEKIT_API_SECRET="test-secret-test-secret-test-secret", ROBOT_KEYS="", MEMORY_PG_DSN="",
)
os.environ.pop("ROBOT_SHARED_KEY", None)

TEST_DSN = os.getenv("MEMORY_TEST_PG_DSN", "")
needs_pg = pytest.mark.skipif(not TEST_DSN, reason="MEMORY_TEST_PG_DSN not set")
MIGRATIONS = Path(__file__).resolve().parents[2] / "agent" / "migrations"
