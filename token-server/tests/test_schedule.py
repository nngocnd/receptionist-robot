"""Roadmap step 9 on token-server: GET /schedule/upcoming, POST /session/reminder, after_reminder."""

import asyncio
from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient
import jwt  # pyjwt, installed with livekit-api
import pytest

from conftest import MIGRATIONS, TEST_DSN, needs_pg
import main
from schedule import Schedule

NOW = datetime.now(timezone.utc)


def dispatch_metadata(token: str) -> dict:
    claims = jwt.decode(token, options={"verify_signature": False})
    return json.loads(claims["roomConfig"]["agents"][0]["metadata"])


# --- without a database ----------------------------------------------------------------------


class FakeSchedule:
    enabled = True

    def __init__(self, owned: bool = True, claimable: bool = True) -> None:
        self.owned, self.claimable = owned, claimable

    async def owned_reminded(self, robot_id, meeting_id, user_id):
        return self.owned

    async def claim(self, robot_id, meeting_id):
        ok, self.claimable = self.claimable, False  # like the real one: once
        return ok

    async def upcoming(self, robot_id):
        return []

    async def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main.USER_CODES, "lookup", lambda code: "guest-1" if code == "1234" else None)
    with TestClient(main.app) as c:
        yield c


def test_reminder_grant_is_anonymous_and_scheduled(client, monkeypatch):
    monkeypatch.setattr(main, "SCHEDULE", FakeSchedule())
    resp = client.post("/session/reminder", json={"identity": "robot-01", "meeting_id": "m-1"})
    assert resp.status_code == 200
    meta = dispatch_metadata(resp.json()["token"])
    assert meta == {"user_id": None, "trigger": "schedule", "meeting_id": "m-1",
                    "robot_id": "robot-01", "after_reminder": None}


def test_second_reminder_is_409(client, monkeypatch):
    monkeypatch.setattr(main, "SCHEDULE", FakeSchedule())
    body = {"identity": "robot-01", "meeting_id": "m-1"}
    assert client.post("/session/reminder", json=body).status_code == 200
    assert client.post("/session/reminder", json=body).status_code == 409


def test_reminders_off_without_a_database(client):
    assert not main.SCHEDULE.enabled
    assert client.get("/schedule/upcoming", params={"identity": "robot-01"}).json() == []
    body = {"identity": "robot-01", "meeting_id": "m-1"}
    assert client.post("/session/reminder", json=body).status_code == 503


def test_after_reminder_reaches_the_owner(client, monkeypatch):
    monkeypatch.setattr(main, "SCHEDULE", FakeSchedule(owned=True))
    resp = client.post("/token", json={"identity": "robot-01", "code": "1234", "after_reminder": "m-1"})
    meta = dispatch_metadata(resp.json()["token"])
    assert (meta["user_id"], meta["after_reminder"], meta["robot_id"]) == ("guest-1", "m-1", "robot-01")


def test_after_reminder_dropped_for_someone_else(client, monkeypatch):
    monkeypatch.setattr(main, "SCHEDULE", FakeSchedule(owned=False))
    resp = client.post("/token", json={"identity": "robot-01", "code": "1234", "after_reminder": "m-1"})
    assert dispatch_metadata(resp.json()["token"])["after_reminder"] is None


def test_after_reminder_dropped_when_anonymous(client, monkeypatch):
    monkeypatch.setattr(main, "SCHEDULE", FakeSchedule(owned=True))
    resp = client.post("/token", json={"identity": "robot-01", "code": None, "after_reminder": "m-1"})
    meta = dispatch_metadata(resp.json()["token"])
    assert meta["user_id"] is None and meta["after_reminder"] is None


# --- with Postgres ---------------------------------------------------------------------------


async def _reset_and_insert(rows: list[dict]) -> list[str]:
    import asyncpg

    conn = await asyncpg.connect(TEST_DSN)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        for path in sorted(MIGRATIONS.glob("*.sql")):
            await conn.execute(path.read_text(encoding="utf-8"))
        ids = []
        for r in rows:
            ids.append(str(await conn.fetchval(
                """INSERT INTO meeting (user_id, robot_id, guest_name, title, with_whom, starts_at,
                                        remind_at, status, source_session_id)
                   VALUES ($1, $2, 'Minh', 't', 'w', $3, $4, $5, 'room') RETURNING id""",
                r.get("user_id", "guest-1"), r.get("robot_id", "robot-01"),
                NOW + r["starts"], NOW + r["remind"] if r.get("remind") is not None else None,
                r.get("status", "pending"),
            )))
        return ids
    finally:
        await conn.close()


async def _status(meeting_id: str) -> str:
    import asyncpg

    conn = await asyncpg.connect(TEST_DSN)
    try:
        return await conn.fetchval("SELECT status FROM meeting WHERE id = $1::uuid", meeting_id)
    finally:
        await conn.close()


m = timedelta(minutes=1)


@needs_pg
def test_upcoming_returns_this_robots_pending_future_reminders_within_24h(client, monkeypatch):
    due, later, far, other_robot, cancelled, started = asyncio.run(_reset_and_insert([
        {"starts": 30 * m, "remind": -30 * m},
        {"starts": 120 * m, "remind": 60 * m},  # reminder not due yet: the robot sets a timer
        {"starts": 26 * 60 * m, "remind": 25 * 60 * m},  # beyond the 24 h horizon
        {"starts": 30 * m, "remind": -30 * m, "robot_id": "robot-02"},
        {"starts": 30 * m, "remind": -30 * m, "status": "cancelled"},
        {"starts": -1 * m, "remind": -61 * m},  # started without its reminder: missed
    ]))
    monkeypatch.setattr(main, "SCHEDULE", Schedule(TEST_DSN))
    got = client.get("/schedule/upcoming", params={"identity": "robot-01"}).json()
    assert [x["meeting_id"] for x in got] == [due, later]  # by remind_at
    assert set(got[0]) == {"meeting_id", "remind_at", "starts_at"}  # no guest details
    assert asyncio.run(_status(started)) == "missed"
    assert asyncio.run(_status(later)) == "pending"
    assert asyncio.run(_status(far)) == "pending"


@needs_pg
def test_reminder_twice_is_409_and_marks_reminded(client, monkeypatch):
    (mid,) = asyncio.run(_reset_and_insert([{"starts": 30 * m, "remind": -30 * m}]))
    monkeypatch.setattr(main, "SCHEDULE", Schedule(TEST_DSN))
    body = {"identity": "robot-01", "meeting_id": mid}
    assert client.post("/session/reminder", json=body).status_code == 200
    assert client.post("/session/reminder", json=body).status_code == 409
    assert asyncio.run(_status(mid)) == "reminded"
    assert client.get("/schedule/upcoming", params={"identity": "robot-01"}).json() == []


@needs_pg
def test_reminder_for_another_robot_is_409(client, monkeypatch):
    (mid,) = asyncio.run(_reset_and_insert([{"starts": 30 * m, "remind": -30 * m}]))
    monkeypatch.setattr(main, "SCHEDULE", Schedule(TEST_DSN))
    body = {"identity": "robot-02", "meeting_id": mid}
    assert client.post("/session/reminder", json=body).status_code == 409
    assert asyncio.run(_status(mid)) == "pending"
