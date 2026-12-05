"""Issues LiveKit join tokens to robots and dispatches the receptionist agent.

POST /token  {"identity": "robot-01", "code": "12345678"}  ->  {"url": ..., "token": ..., "room": ...}
POST /token  {"identity": "robot-01", "code": null}        ->  same, for an anonymous session

Each robot sends its own key in the x-robot-key header, checked against ROBOT_KEYS for its
identity (see robot_keys.py). `code` is the ID code the guest typed; this server maps it to a
user_id (see user_codes.py), so a robot can never pick who it is talking to. Wrong codes are
limited per robot (CODE_MAX_FAILURES within CODE_LOCKOUT_S). No code at all (the guest gave
none, Roadmap step 8) gives an anonymous session: "user_id" null, so the agent uses no memory.
A wrong code is never turned into an anonymous session here: the robot decides that. Each call creates a fresh room
name, so every conversation is its own session. The agent gets JSON job metadata:
{"user_id": ... | null, "trigger": "wake_word" | "schedule", "meeting_id": ... | null,
 "robot_id": ..., "after_reminder": ... | null}.

Meeting reminders (Roadmap step 9, docs/step9-schedule.md; see schedule.py):
GET  /schedule/due?identity=robot-01            ->  [{"meeting_id", "remind_at", "starts_at"}]
POST /session/reminder {"identity", "meeting_id"} ->  a grant for the announcement session, or 409
POST /token may carry "after_reminder": the meeting just announced. It reaches the agent only if
that meeting belongs to the guest the code identifies.
"""

from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query
from livekit import api
from pydantic import BaseModel, Field

from attempts import Attempts
import robot_keys
from schedule import Schedule
import user_codes

load_dotenv(Path(__file__).resolve().parent.parent / ".env")  # project-root .env

LIVEKIT_URL = os.environ["LIVEKIT_URL"]
LIVEKIT_API_KEY = os.environ["LIVEKIT_API_KEY"]
LIVEKIT_API_SECRET = os.environ["LIVEKIT_API_SECRET"]
AGENT_NAME = os.getenv("AGENT_NAME", "technopark-receptionist")
ROBOT_KEYS = robot_keys.parse(os.getenv("ROBOT_KEYS", ""))
log = logging.getLogger("uvicorn.error")
if not ROBOT_KEYS:
    if os.getenv("ROBOT_SHARED_KEY"):
        # The old shared key is gone; starting without keys would quietly let anyone in.
        raise SystemExit("ROBOT_SHARED_KEY is no longer used: set ROBOT_KEYS (see .env.example)")
    log.warning("ROBOT_KEYS is empty: any client can get a token. Set it before robots join over a network.")

USER_CODES = user_codes.UserCodes(Path(os.getenv("USER_CODES_FILE") or user_codes.DEFAULT_FILE))
if not len(USER_CODES):
    log.warning("no ID codes in %s: every code is refused. Add one with new_user_code.py", USER_CODES.path)
ATTEMPTS = Attempts(
    max_failures=int(os.getenv("CODE_MAX_FAILURES", "5")),
    window_s=float(os.getenv("CODE_LOCKOUT_S", "300")),
)
# The agent's Postgres (memory and meetings). Unset: no reminders, everything else works.
SCHEDULE = Schedule(os.getenv("MEMORY_PG_DSN", ""))
if not SCHEDULE.enabled:
    log.warning("MEMORY_PG_DSN is not set: meeting reminders are off")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await SCHEDULE.close()


app = FastAPI(title="Technopark robot token server", lifespan=lifespan)


class TokenRequest(BaseModel):
    identity: str = Field(default="robot-01", max_length=64)
    code: str | None = Field(default=None, max_length=64)  # None: anonymous session
    after_reminder: str | None = Field(default=None, max_length=64)  # meeting just announced


class ReminderRequest(BaseModel):
    identity: str = Field(default="robot-01", max_length=64)
    meeting_id: str = Field(max_length=64)


def check_robot(identity: str, key: str) -> None:
    if ROBOT_KEYS and not robot_keys.is_valid(ROBOT_KEYS, identity, key):
        log.warning("request refused for robot %r", identity)
        raise HTTPException(status_code=401, detail="bad robot id or key")
    if not robot_keys.ROBOT_ID.match(identity):
        raise HTTPException(status_code=400, detail="bad robot id")


def grant(identity: str, metadata: dict) -> dict:
    """A fresh room for this conversation, with the agent dispatched into it."""
    room = f"reception-{identity}-{uuid.uuid4().hex[:8]}"
    jwt = (
        api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_room_config(
            api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME, metadata=json.dumps(metadata))]
            )
        )
        .to_jwt()
    )
    return {"url": LIVEKIT_URL, "token": jwt, "room": room}


def check_code(identity: str, code: str) -> str:
    """The user_id for this code, or 403 (wrong) / 429 (too many wrong codes on this robot)."""
    wait = ATTEMPTS.retry_after(identity)
    if wait:
        raise HTTPException(
            status_code=429, detail="too many wrong codes", headers={"Retry-After": str(wait)}
        )
    user_id = USER_CODES.lookup(code)
    if user_id is None:
        left = ATTEMPTS.fail(identity)
        log.warning("wrong ID code on robot %r, %d tries left", identity, left)
        raise HTTPException(status_code=403, detail={"error": "wrong code", "tries_left": left})
    ATTEMPTS.reset(identity)
    return user_id


async def checked_after_reminder(identity: str, meeting_id: str | None, user_id: str | None) -> str | None:
    """The announced meeting's id, only if it is this guest's: anyone else hears nothing more."""
    if not meeting_id or user_id is None or not SCHEDULE.enabled:
        return None
    try:
        if await SCHEDULE.owned_reminded(identity, meeting_id, user_id):
            return meeting_id
    except Exception:
        log.exception("after_reminder check failed; the session starts without it")
    return None


@app.post("/token")
async def token(req: TokenRequest, x_robot_key: str = Header(default="")) -> dict:
    identity = req.identity
    check_robot(identity, x_robot_key)

    user_id = None if req.code is None else check_code(identity, req.code)
    after_reminder = await checked_after_reminder(identity, req.after_reminder, user_id)

    # trigger "wake_word" = the guest started this session (also after a reminder: they answered).
    info = grant(identity, {
        "user_id": user_id, "trigger": "wake_word", "meeting_id": None,
        "robot_id": identity, "after_reminder": after_reminder,
    })
    log.info(
        "token issued robot=%s user=%s room=%s%s", identity, user_id or "anonymous", info["room"],
        f" after_reminder={after_reminder}" if after_reminder else "",
    )
    return info


@app.get("/schedule/due")
async def schedule_due(
    identity: str = Query(default="robot-01", max_length=64), x_robot_key: str = Header(default="")
) -> list[dict]:
    check_robot(identity, x_robot_key)
    if not SCHEDULE.enabled:
        return []
    try:
        return await SCHEDULE.due(identity)
    except Exception:
        log.exception("schedule query failed")
        raise HTTPException(status_code=503, detail="schedule unavailable") from None


@app.post("/session/reminder")
async def session_reminder(req: ReminderRequest, x_robot_key: str = Header(default="")) -> dict:
    """Marks the meeting reminded and returns a grant for the announcement session. user_id is
    null on purpose: nobody near the robot has been identified, so no memory is loaded."""
    identity = req.identity
    check_robot(identity, x_robot_key)
    if not SCHEDULE.enabled:
        raise HTTPException(status_code=503, detail="schedule unavailable")
    try:
        claimed = await SCHEDULE.claim(identity, req.meeting_id)
    except Exception:
        log.exception("reminder claim failed")
        raise HTTPException(status_code=503, detail="schedule unavailable") from None
    if not claimed:
        raise HTTPException(status_code=409, detail="meeting is not pending")
    info = grant(identity, {
        "user_id": None, "trigger": "schedule", "meeting_id": req.meeting_id,
        "robot_id": identity, "after_reminder": None,
    })
    log.info("reminder issued robot=%s meeting=%s room=%s", identity, req.meeting_id, info["room"])
    return info


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
