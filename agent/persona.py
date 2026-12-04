"""The robot's persona with each guest (its name, how it speaks), kept across sessions.

The attributes are declared in PERSONA_FIELDS. The database stores, per guest, only the values
that guest changed, as one JSON object; the defaults stay in code. Adding an attribute is one
line in PERSONA_FIELDS: old rows get its default with no migration.

The guest id is fixed by the agent, never chosen by a model, so one guest cannot change the
robot's persona for another guest.
"""

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

DB_PATH = Path(os.getenv("PERSONA_DB", Path(__file__).parent / "persona.db"))
TIMEOUT_S = 5  # SQLite's wait for a lock; a guest is waiting


@dataclass
class PersonaField:
    description: str
    default: str
    allowed: list[str] | None = None  # None = any value
    max_len: int = 30  # characters, not bytes: "Béo Ú" counts as 5


# The defaults are how the robot behaves for a guest who changed nothing.
PERSONA_FIELDS: dict[str, PersonaField] = {
    "name": PersonaField("Tên khách gọi robot", "Techie"),
    # How to say the name, spelled as Vietnamese is read ("Dyno" -> "Đai-nô"). The voice model
    # reads a foreign spelling the Vietnamese way ("đi-nô") once the guest's audio is gone.
    # "" = read the name as written. Cleared when the name changes without one.
    "name_pronunciation": PersonaField("Cách đọc tên robot", "", max_len=40),
    "self_pronoun": PersonaField("Robot tự xưng", "em", ["em", "mình", "tớ", "tôi"]),
    "guest_pronoun": PersonaField(
        "Robot gọi khách", "anh/chị", ["anh/chị", "anh", "chị", "bạn", "cậu", "quý khách"]
    ),
    "tone": PersonaField(
        "Giọng điệu", "lịch sự", ["lịch sự", "thân thiện", "trang trọng", "vui nhộn"]
    ),
    # auto = reply in the language the guest is using.
    "language": PersonaField("Ngôn ngữ chính", "auto", ["auto", "vi", "en"]),
    # To add an attribute, add one line here (and say how to use it in prompts.render_persona).
}


def normalize(value: str) -> str:
    """One line, single spaces. A free-form value (the name) goes into the system prompt: a
    newline in it would start a line of its own there, e.g. a fake "# New rules" heading."""
    return " ".join(value.split())


def validate(field: str, value: str) -> str | None:
    """An error message for the model, or None if the value is valid."""
    spec = PERSONA_FIELDS.get(field)
    if spec is None:
        return f"Không có thuộc tính '{field}'. Các thuộc tính hợp lệ: {list(PERSONA_FIELDS)}"
    value = normalize(value)
    if not value or len(value) > spec.max_len:
        return f"Giá trị rỗng hoặc dài quá {spec.max_len} ký tự. Hãy hỏi khách giá trị khác."
    if spec.allowed and value not in spec.allowed:
        return f"Chỉ chấp nhận: {spec.allowed}"
    return None


def defaults() -> dict[str, str]:
    return {k: f.default for k, f in PERSONA_FIELDS.items()}


class PersonaStore:
    """Blocking; call it with asyncio.to_thread. One connection, guarded by a lock."""

    def __init__(self, path: Path = DB_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, timeout=TIMEOUT_S, check_same_thread=False)
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL;")  # several job processes share the file
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS persona_memory (
                  guest_id   TEXT PRIMARY KEY,
                  persona    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(persona)),
                  updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )""")
            self.conn.commit()

    def get(self, guest_id: str) -> dict[str, str]:
        """The merged persona: the defaults, plus what this guest changed."""
        with self._lock:
            row = self.conn.execute(
                "SELECT persona FROM persona_memory WHERE guest_id = ?", (guest_id,)
            ).fetchone()
        overrides = json.loads(row[0]) if row else {}
        return {k: overrides.get(k, f.default) for k, f in PERSONA_FIELDS.items()}

    def set(self, guest_id: str, field: str, value: str) -> None:
        self.update(guest_id, {field: value})

    def update(self, guest_id: str, changes: dict[str, str]) -> None:
        """Store several values in one transaction. The caller validates them first: each field
        goes into a JSON path."""
        for field in changes:
            if field not in PERSONA_FIELDS:
                raise ValueError(f"unknown persona field {field!r}")
        with self._lock, self.conn:  # commits, or rolls back on error
            for field, value in changes.items():
                self.conn.execute(
                    """
                    INSERT INTO persona_memory (guest_id, persona) VALUES (?, json_object(?, ?))
                    ON CONFLICT(guest_id) DO UPDATE SET
                      persona = json_set(persona, ?, ?),
                      updated_at = CURRENT_TIMESTAMP
                    """,
                    (guest_id, field, value, f"$.{field}", value),
                )

    def delete(self, guest_id: str) -> None:
        """Back to the defaults: when the guest asks to be forgotten."""
        with self._lock:
            self.conn.execute("DELETE FROM persona_memory WHERE guest_id = ?", (guest_id,))
            self.conn.commit()


_store: PersonaStore | None = None
_store_lock = threading.Lock()


def store() -> PersonaStore:
    """This process's store, opened on first use. Blocking."""
    global _store
    with _store_lock:
        if _store is None:
            _store = PersonaStore()
        return _store
