"""ID codes that guests type on the robot, mapped to their user_id. Only the codes' SHA-256 is kept.

    USER_CODES_FILE (default token-server/user_codes.json):
    {"<sha256 of code>": "guest-1", "<sha256 of code>": "guest-2"}

Add a guest with `python token-server/new_user_code.py guest-3`. To revoke a code, delete its line.
The server rereads the file when it changes, so neither needs a restart.

A code is 4 to 16 digits, so its hash can be brute-forced by whoever gets the file: keep the
file on the server only. Online guessing is limited by `Attempts` in main.py.
"""

import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading

from robot_keys import ROBOT_ID, hash_key

CODE = re.compile(r"^[0-9]{4,16}$")
USER_ID = ROBOT_ID  # same rule: letters, digits, - and _; it is also a memory key
DEFAULT_FILE = Path(__file__).resolve().parent / "user_codes.json"
log = logging.getLogger("uvicorn.error")


def normalize(code: str) -> str:
    """Drop the spaces and dashes a guest may type between groups of digits."""
    return re.sub(r"[\s-]", "", code)


def new_code(length: int = 8) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(length))


def load(path: Path) -> dict[str, str]:
    """{code hash: user_id}. A missing file is empty; a malformed one raises ValueError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object of code hash -> user id")
    for digest, user_id in data.items():
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"{path}: {digest[:20]!r} is not a lowercase sha256 hex")
        if not isinstance(user_id, str) or not USER_ID.match(user_id):
            raise ValueError(f"{path}: bad user id {user_id!r} (letters, digits, - and _ only)")
    return data


def add(path: Path, code: str, user_id: str) -> None:
    """Store one more code. Refuses a code that is already taken, by anyone."""
    code = normalize(code)
    if not CODE.match(code):
        raise ValueError("a code is 4 to 16 digits")
    if not USER_ID.match(user_id):
        raise ValueError("a user id is letters, digits, - and _ only")
    codes = load(path)
    if hash_key(code) in codes:
        raise ValueError("this code is already in use")
    codes[hash_key(code)] = user_id
    # Write a temp file and swap it in, so the server never reads half a file.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(codes, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class UserCodes:
    """The code file, reread whenever its modification time changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mtime: int | None = None
        self._codes = load(path)  # fail at startup on a malformed file
        self._mtime = self._stat()

    def __len__(self) -> int:
        return len(self._codes)

    def _stat(self) -> int | None:
        try:
            return self.path.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def _refresh(self) -> None:
        mtime = self._stat()
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            self._codes = load(self.path)
            log.info("user codes reloaded: %d codes", len(self._codes))
        except ValueError:
            # Keep the codes that worked; a typo in the file shouldn't lock every guest out.
            log.exception("user codes file is malformed; keeping the previous codes")

    def lookup(self, code: str) -> str | None:
        code = normalize(code)
        if not CODE.match(code):
            return None
        with self._lock:
            self._refresh()
            return self._codes.get(hash_key(code))
