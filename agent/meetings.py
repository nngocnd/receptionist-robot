"""Meetings a guest books by voice, and the reminder rule (Roadmap step 9, docs/step9-schedule.md).

The agent writes the `meeting` table (migrations/002_meeting.sql) through the booking tools on
Receptionist; token-server reads it to remind. The user id and the robot id always come from job
metadata, never from the model. Same Postgres as the memory (MEMORY_PG_DSN), same pool per loop.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import os
import uuid

from memory_pg import db

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
MAX_TEXT = 120  # title, with_whom, guest_name, location: one short line each


def load_timezone(name: str) -> tzinfo:
    """ZoneInfo needs the tzdata package on Windows; Vietnam has no DST, so a fixed offset is exact."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        if name == "Asia/Ho_Chi_Minh":
            return timezone(timedelta(hours=7), name)
        raise


def _int(name: str, default: int) -> int:
    return int(os.getenv(name) or default)


@dataclass(frozen=True)
class Settings:
    offset_min: int = 60  # reminder this long before the meeting...
    short_offset_min: int = 15  # ...or this long, if it was booked less than offset_min ahead
    max_days_ahead: int = 90
    tz: tzinfo = timezone(timedelta(hours=7), "Asia/Ho_Chi_Minh")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            offset_min=_int("REMINDER_OFFSET_MIN", 60),
            short_offset_min=_int("REMINDER_SHORT_OFFSET_MIN", 15),
            max_days_ahead=_int("MEETING_MAX_DAYS_AHEAD", 90),
            tz=load_timezone(os.getenv("ROBOT_TIMEZONE") or "Asia/Ho_Chi_Minh"),
        )


@dataclass(frozen=True)
class Proposal:
    """A meeting the guest asked for, validated, not saved yet."""

    starts_at: datetime  # timezone-aware
    title: str
    with_whom: str
    guest_name: str
    location: str | None = None


@dataclass(frozen=True)
class Meeting:
    id: str
    user_id: str
    guest_name: str
    title: str
    with_whom: str
    location: str | None
    starts_at: datetime
    status: str


def clean(value: str | None) -> str:
    """One line, no surrounding spaces, at most MAX_TEXT characters: these go into prompts."""
    return " ".join(str(value or "").split())[:MAX_TEXT]


def parse_time(value: str, tz: tzinfo) -> datetime | None:
    """ISO 8601. Without an offset, the robot's time zone is assumed."""
    try:
        at = datetime.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None
    return at.replace(tzinfo=tz) if at.tzinfo is None else at


def reminder_for(starts_at: datetime, now: datetime, s: Settings) -> tuple[datetime | None, str]:
    """(remind_at, status at insert), from the time left when it is booked:
    >= offset: offset before | short offset to offset: short offset before | less: no reminder."""
    left = starts_at - now
    if left >= timedelta(minutes=s.offset_min):
        return starts_at - timedelta(minutes=s.offset_min), "pending"
    if left >= timedelta(minutes=s.short_offset_min):
        return starts_at - timedelta(minutes=s.short_offset_min), "pending"
    return None, "reminded"  # too close to remind: nothing will fire for it


def validate(
    starts_at: str,
    title: str,
    with_whom: str,
    guest_name: str,
    location: str | None,
    now: datetime,
    s: Settings,
) -> Proposal | str:
    """A Proposal, or a sentence for the robot saying what to ask the guest."""
    at = parse_time(starts_at, s.tz)
    if at is None:
        return (
            "The time could not be read. Pass starts_at as ISO 8601 with the offset, "
            "for example 2026-12-07T15:00:00+07:00, then try again."
        )
    if at <= now:
        return "That time has already passed. Ask the guest for a time in the future."
    if at > now + timedelta(days=s.max_days_ahead):
        return (
            f"Meetings can be booked at most {s.max_days_ahead} days ahead. "
            "Ask the guest for an earlier date."
        )
    title, with_whom, guest_name = clean(title), clean(with_whom), clean(guest_name)
    if not title:
        return "Ask the guest what the meeting is about: the reminder announces the topic."
    if not with_whom:
        return "Ask the guest who the meeting is with: a person or a company."
    if not guest_name:
        return "Ask the guest's name: the reminder calls them by name."
    return Proposal(at, title, with_whom, guest_name, clean(location) or None)


def spoken_time(at: datetime, tz: tzinfo) -> str:
    """'Monday 7 December 2026 at 15:00': the model says it in the guest's language."""
    t = at.astimezone(tz)
    return f"{WEEKDAYS[t.weekday()]} {t.day} {MONTHS[t.month - 1]} {t.year} at {t:%H:%M}"


def describe(m: Meeting | Proposal, tz: tzinfo, with_location: bool = True) -> str:
    text = f"about '{m.title}' with {m.with_whom}, {spoken_time(m.starts_at, tz)}"
    if with_location and m.location:
        text += f", at {m.location}"
    return text


def _meeting(row) -> Meeting:
    return Meeting(
        id=str(row["id"]),
        user_id=row["user_id"],
        guest_name=row["guest_name"],
        title=row["title"],
        with_whom=row["with_whom"],
        location=row["location"],
        starts_at=row["starts_at"],
        status=row["status"],
    )


_COLUMNS = "id, user_id, guest_name, title, with_whom, location, starts_at, status"


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip())
    except ValueError:
        return None


class MeetingStore:
    """The `meeting` table. Every method raises on a database error: the tools turn that into
    a sentence for the guest."""

    def __init__(self, dsn: str, settings: Settings | None = None, pool=None) -> None:
        self._dsn = dsn
        self.settings = settings or Settings.from_env()
        self._fixed_pool = pool  # tests

    async def _pool(self):
        return self._fixed_pool or await db.get_pool(self._dsn)

    async def insert(
        self, user_id: str, robot_id: str, session_id: str, p: Proposal, now: datetime
    ) -> Meeting:
        remind_at, status = reminder_for(p.starts_at, now, self.settings)
        pool = await self._pool()
        row = await pool.fetchrow(
            f"""INSERT INTO meeting (user_id, robot_id, guest_name, title, with_whom, location,
                                     starts_at, remind_at, status, source_session_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                RETURNING {_COLUMNS}""",
            user_id, robot_id, p.guest_name, p.title, p.with_whom, p.location,
            p.starts_at, remind_at, status, session_id,
        )
        return _meeting(row)

    async def upcoming(self, user_id: str) -> list[Meeting]:
        """Not cancelled, not missed, not started yet; soonest first."""
        pool = await self._pool()
        rows = await pool.fetch(
            f"""SELECT {_COLUMNS} FROM meeting
                WHERE user_id = $1 AND status IN ('pending', 'reminded') AND starts_at > now()
                ORDER BY starts_at LIMIT 10""",
            user_id,
        )
        return [_meeting(r) for r in rows]

    async def cancel(self, user_id: str, meeting_id: str) -> Meeting | None:
        """Only the owner's meeting, only if it has not started. None: no such meeting."""
        mid = _uuid(meeting_id)
        if mid is None:
            return None
        pool = await self._pool()
        row = await pool.fetchrow(
            f"""UPDATE meeting SET status = 'cancelled', updated_at = now()
                WHERE id = $1 AND user_id = $2 AND status IN ('pending', 'reminded')
                  AND starts_at > now()
                RETURNING {_COLUMNS}""",
            mid, user_id,
        )
        return _meeting(row) if row else None

    async def get(self, meeting_id: str, user_id: str | None = None) -> Meeting | None:
        """user_id given: only if it is that guest's meeting."""
        mid = _uuid(meeting_id)
        if mid is None:
            return None
        pool = await self._pool()
        row = await pool.fetchrow(
            f"SELECT {_COLUMNS} FROM meeting WHERE id = $1 AND ($2::text IS NULL OR user_id = $2)",
            mid, user_id,
        )
        return _meeting(row) if row else None

    async def forget(self, user_id: str) -> int:
        """forget_guest: every meeting of the guest goes, so no reminder will name them."""
        pool = await self._pool()
        status = await pool.execute("DELETE FROM meeting WHERE user_id = $1", user_id)
        return int(status.split()[-1])
