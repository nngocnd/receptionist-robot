"""Per-robot keys. Each robot sends its own key; the server keeps only the keys' SHA-256.

    ROBOT_KEYS=robot-01:<sha256 hex>,robot-02:<sha256 hex>    (server .env)
    ROBOT_ID=robot-01  ROBOT_KEY=<the key itself>              (that robot's .env)

Make a key with `python token-server/new_robot_key.py robot-03`. To revoke one, remove its
entry from ROBOT_KEYS and restart the token server.
"""

import hashlib
import hmac
import re
import secrets

ROBOT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # also ends up in the room name


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return secrets.token_urlsafe(32)


def parse(value: str) -> dict[str, str]:
    """`robot-01:<hash>,robot-02:<hash>` -> {robot id: hash}. Raises on a malformed entry."""
    keys = {}
    for entry in filter(None, (e.strip() for e in value.split(","))):
        robot, sep, digest = entry.partition(":")
        robot, digest = robot.strip(), digest.strip().lower()
        if not sep or not ROBOT_ID.match(robot) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"bad ROBOT_KEYS entry for {robot or entry[:20]!r}: want robot-id:<sha256 hex>")
        if robot in keys:
            raise ValueError(f"ROBOT_KEYS lists {robot!r} twice")
        keys[robot] = digest
    return keys


def is_valid(keys: dict[str, str], robot: str, key: str) -> bool:
    expected = keys.get(robot)
    # Compare even for an unknown robot, so the timing doesn't say which robot ids exist.
    return hmac.compare_digest(expected or "0" * 64, hash_key(key)) and expected is not None
