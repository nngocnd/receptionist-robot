"""Technopark receptionist robot client.

Idle -> activation (pick who is talking for the MVP; swap `wait_for_activation` for a
GPIO button or wake-word detector plus FaceID) -> fetch token -> join LiveKit room -> stream mic,
publish the camera, play agent audio -> room closes (goodbye / idle timeout) -> back to idle.
"""

import asyncio
import logging
import os
from pathlib import Path
import sys

import httpx
from dotenv import load_dotenv
from livekit import rtc

from audio_io import CHANNELS, SAMPLE_RATE, DuplexAudio
from camera import Camera

load_dotenv(Path(__file__).resolve().parent.parent / ".env")  # project-root .env
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("robot")

TOKEN_SERVER_URL = os.getenv("TOKEN_SERVER_URL", "http://localhost:8000")
ROBOT_ID = os.getenv("ROBOT_ID", "robot-01")
ROBOT_KEY = os.getenv("ROBOT_KEY", "")  # this robot's own key, made by token-server/new_robot_key.py
INPUT_DEVICE = os.getenv("AUDIO_INPUT_DEVICE") or None
OUTPUT_DEVICE = os.getenv("AUDIO_OUTPUT_DEVICE") or None
AEC_DELAY_MS = int(os.getenv("AEC_STREAM_DELAY_MS", "50"))
CAMERA_DEVICE = os.getenv("CAMERA_DEVICE", "0")  # index, path or stream URL; empty turns it off
CAMERA_WIDTH = int(os.getenv("CAMERA_WIDTH", "640"))
CAMERA_HEIGHT = int(os.getenv("CAMERA_HEIGHT", "480"))
CAMERA_FPS = float(os.getenv("CAMERA_FPS", "5"))
CAMERA_PREVIEW = os.getenv("CAMERA_PREVIEW", "1") != "0"  # show what the camera sees in a window
CAMERA_MAX_BITRATE = 1_000_000  # enough for the model to read a badge or a sheet of paper
ROBOT_USERS = [u.strip() for u in os.getenv("ROBOT_USERS", "guest-1,guest-2").split(",") if u.strip()]


def _device(value: str | None) -> int | str | None:
    return int(value) if value and value.isdigit() else value


async def wait_for_activation() -> str:
    """MVP trigger and identity: pick a number. Replace with button / wake word and FaceID."""
    menu = "  ".join(f"{i}={user}" for i, user in enumerate(ROBOT_USERS, 1))
    while True:
        choice = (await asyncio.to_thread(input, f"\n[idle] Who is talking? {menu}: ")).strip()
        if choice.isdigit() and 1 <= int(choice) <= len(ROBOT_USERS):
            return ROBOT_USERS[int(choice) - 1]


async def fetch_token(user_id: str) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{TOKEN_SERVER_URL}/token",
            params={"identity": ROBOT_ID, "user_id": user_id},
            headers={"x-robot-key": ROBOT_KEY},
        )
        resp.raise_for_status()
        return resp.json()


async def play_track(track: rtc.Track, audio: DuplexAudio) -> None:
    stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=CHANNELS)
    async for event in stream:
        audio.playback.write(bytes(event.frame.data))
    await stream.aclose()


async def publish_camera(room: rtc.Room) -> Camera | None:
    """Audio is what matters: a missing camera logs a warning and the session goes on."""
    if not CAMERA_DEVICE:
        return None
    camera = Camera(
        _device(CAMERA_DEVICE), CAMERA_WIDTH, CAMERA_HEIGHT, CAMERA_FPS, preview=CAMERA_PREVIEW
    )
    if not await asyncio.to_thread(camera.open):
        log.warning("camera %s not available; continuing with audio only", CAMERA_DEVICE)
        return None
    try:
        track = rtc.LocalVideoTrack.create_video_track("robot-camera", camera.source)
        await room.local_participant.publish_track(
            track,
            rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA,
                # One consumer, so a single sharp layer; simulcast could hand the agent a small one.
                simulcast=False,
                video_encoding=rtc.VideoEncoding(
                    max_bitrate=CAMERA_MAX_BITRATE, max_framerate=CAMERA_FPS
                ),
            ),
        )
    except Exception:
        camera.stop()
        raise
    camera.start()
    log.info("camera %s publishing", CAMERA_DEVICE)
    return camera


async def run_session(user_id: str) -> None:
    info = await fetch_token(user_id)
    loop = asyncio.get_running_loop()
    room = rtc.Room(loop=loop)
    done = asyncio.Event()
    play_tasks: set[asyncio.Task] = set()
    camera: Camera | None = None

    source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
    audio = DuplexAudio(
        loop, source, _device(INPUT_DEVICE), _device(OUTPUT_DEVICE), AEC_DELAY_MS
    )

    @room.on("track_subscribed")
    def _on_track(track: rtc.Track, _pub, participant: rtc.RemoteParticipant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            log.info("playing audio from %s", participant.identity)
            task = asyncio.create_task(play_track(track, audio))
            play_tasks.add(task)
            task.add_done_callback(play_tasks.discard)

    @room.on("participant_disconnected")
    def _on_left(participant: rtc.RemoteParticipant) -> None:
        if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
            log.info("agent left")
            done.set()

    @room.on("disconnected")
    def _on_disconnected(reason) -> None:
        log.info("room disconnected: %s", reason)
        done.set()

    try:
        await room.connect(info["url"], info["token"])
        log.info("joined room %s", info["room"])

        track = rtc.LocalAudioTrack.create_audio_track("robot-mic", source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        audio.start()
        camera = await publish_camera(room)
        await done.wait()
        await asyncio.sleep(0.5)  # let the last words finish playing
    finally:
        if camera:
            await asyncio.to_thread(camera.stop)
        audio.stop()
        for t in play_tasks:
            t.cancel()
        await room.disconnect()
        log.info("session ended")


async def main() -> None:
    while True:
        user_id = await wait_for_activation()
        try:
            await run_session(user_id)
        except Exception:
            log.exception("session failed")
            await asyncio.sleep(2)


if __name__ == "__main__":
    if "--list-devices" in sys.argv:
        import sounddevice as sd

        print(sd.query_devices())
        sys.exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
