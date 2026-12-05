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
{"user_id": ... | null, "trigger": "wake_word" | "schedule", "meeting_id": null}.
"""

import json
import logging
import os
from pathlib import Path
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from livekit import api
from pydantic import BaseModel, Field

from attempts import Attempts
import robot_keys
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

app = FastAPI(title="Technopark robot token server")


class TokenRequest(BaseModel):
    identity: str = Field(default="robot-01", max_length=64)
    code: str | None = Field(default=None, max_length=64)  # None: anonymous session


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


@app.post("/token")
def token(req: TokenRequest, x_robot_key: str = Header(default="")) -> dict:
    identity = req.identity
    if ROBOT_KEYS and not robot_keys.is_valid(ROBOT_KEYS, identity, x_robot_key):
        log.warning("token refused for robot %r", identity)
        raise HTTPException(status_code=401, detail="bad robot id or key")
    if not robot_keys.ROBOT_ID.match(identity):
        raise HTTPException(status_code=400, detail="bad robot id")

    user_id = None if req.code is None else check_code(identity, req.code)

    # trigger "wake_word" = the guest started this session; "schedule" arrives with Roadmap step 9.
    metadata = json.dumps({"user_id": user_id, "trigger": "wake_word", "meeting_id": None})
    room = f"reception-{identity}-{uuid.uuid4().hex[:8]}"
    jwt = (
        api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_room_config(
            api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME, metadata=metadata)]
            )
        )
        .to_jwt()
    )
    log.info("token issued robot=%s user=%s room=%s", identity, user_id or "anonymous", room)
    return {"url": LIVEKIT_URL, "token": jwt, "room": room}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
