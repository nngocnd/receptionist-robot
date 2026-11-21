"""Issues LiveKit join tokens to robots and dispatches the receptionist agent.

GET /token?identity=robot-01&user_id=guest-2  ->  {"url": ..., "token": ..., "room": ...}

Each robot sends its own key in the x-robot-key header, checked against ROBOT_KEYS for its
identity (see robot_keys.py). Each call creates a fresh room name, so every conversation is its own session
(and its own memory). `user_id` says who is talking; it reaches the agent as job metadata.
"""

import logging
import os
from pathlib import Path
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from livekit import api

import robot_keys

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

app = FastAPI(title="Technopark robot token server")


@app.get("/token")
def token(
    identity: str = "robot-01", user_id: str = "", x_robot_key: str = Header(default="")
) -> dict:
    if ROBOT_KEYS and not robot_keys.is_valid(ROBOT_KEYS, identity, x_robot_key):
        log.warning("token refused for robot %r", identity)
        raise HTTPException(status_code=401, detail="bad robot id or key")
    if not robot_keys.ROBOT_ID.match(identity):
        raise HTTPException(status_code=400, detail="bad robot id")

    room = f"reception-{identity}-{uuid.uuid4().hex[:8]}"
    jwt = (
        api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_room_config(
            api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(agent_name=AGENT_NAME, metadata=user_id)]
            )
        )
        .to_jwt()
    )
    return {"url": LIVEKIT_URL, "token": jwt, "room": room}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
