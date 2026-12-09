"""Technopark receptionist robot client.

Idle (listening for "hey jarvis") -> identify the guest (ID code typed, or voice: IDENTIFY_MODE) -> token server maps the
code to a guest and returns a token (no code: an anonymous session) -> join a LiveKit room ->
stream mic, publish the camera, play agent audio -> room closes (goodbye / idle timeout) ->
cooldown -> idle. The states are in activation.py, the identification slot in identify.py
(docs/step8-wakeword.md).
"""

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path
import sys

import httpx
from dotenv import load_dotenv
from livekit import rtc

import console_keys
from activation import Controller, Grant, State, Timing, TokenServerUnreachable
from audio_io import CHANNELS, SAMPLE_RATE, TAP_RAW, DuplexAudio
from camera import Camera
from identify import IDENTIFIERS, CODE_MAX, CodeRefused, IdentifyContext, MicRecorder
from presence import SpeechGate
from schedule import DueMeeting, Scheduler
from sounds import load_sounds

load_dotenv(Path(__file__).resolve().parent.parent / ".env")  # project-root .env
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("robot")


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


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

# Roadmap step 8: wake word + identification (docs/step8-wakeword.md)
ACTIVATION_MODE = os.getenv("ACTIVATION_MODE", "wakeword")  # wakeword | key (Enter, for development)
WAKEWORD_MODEL = os.getenv("WAKEWORD_MODEL", "hey_jarvis")  # pre-trained name or an .onnx path
WAKEWORD_THRESHOLD = float(os.getenv("WAKEWORD_THRESHOLD", "0.5"))
WAKEWORD_PATIENCE = int(os.getenv("WAKEWORD_PATIENCE", "2"))
WAKEWORD_COOLDOWN_S = float(os.getenv("WAKEWORD_COOLDOWN_S", "1.5"))
WAKEWORD_AUDIO_SOURCE = os.getenv("WAKEWORD_AUDIO_SOURCE", TAP_RAW)  # raw | apm: see the doc
WAKEWORD_SPEEX_NS = _bool("WAKEWORD_SPEEX_NS", False)  # openWakeWord's own noise suppression
WAKEWORD_VAD_THRESHOLD = float(os.getenv("WAKEWORD_VAD_THRESHOLD", "0"))  # 0 = its VAD off
WAKEWORD_DEBUG_SAVE = _bool("WAKEWORD_DEBUG_SAVE", False)  # 3 s before each wake, local files
IDENTIFY_MODE = os.getenv("IDENTIFY_MODE", "code")  # code | voice (step 10) | none (always anonymous)
IDENTIFY_CLIP_S = float(os.getenv("IDENTIFY_CLIP_S", "5"))  # voice: fixed recording (Milestone 1)
IDENTIFY_TIMEOUT_S = float(os.getenv("IDENTIFY_TIMEOUT_S", "20"))
IDENTIFY_CODE_TRIES = int(os.getenv("IDENTIFY_CODE_TRIES", "2"))
MIC_RETRY_S = 5.0

# Roadmap step 9: meeting reminders (docs/step9-schedule.md)
SCHEDULE_POLL_S = float(os.getenv("SCHEDULE_POLL_S", "30"))  # 0 turns reminders off
REMINDER_LISTEN_WINDOW_S = float(os.getenv("REMINDER_LISTEN_WINDOW_S", "30"))
REMINDER_MAX_S = float(os.getenv("REMINDER_MAX_S", "60"))  # announcement room left after this
REMINDER_SPEECH_DBFS = float(os.getenv("REMINDER_SPEECH_DBFS", "-35"))  # louder = someone spoke


def _device(value: str | None) -> int | str | None:
    return int(value) if value and value.isdigit() else value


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


class RobotIO:
    """The robot's hardware and network, driven by activation.Controller."""

    def __init__(self, loop: asyncio.AbstractEventLoop, detector, identify) -> None:
        self._loop = loop
        self.audio: DuplexAudio | None = None  # opened and reopened by keep_mic_open()
        self.detector = detector  # None: key press instead of the wake word
        self._identify = identify
        self._sounds = load_sounds()
        self._recorder = MicRecorder()
        self._state = State.IDLE
        self._source: rtc.AudioSource | None = None  # the current session's mic track
        self._listener: SpeechGate | None = None  # after a reminder: did someone answer?
        self._key_task: asyncio.Task | None = None
        self.on_wake: Callable[[], object] = lambda: None  # set to Controller.on_wake

    # --- mic routing -------------------------------------------------------------------------

    def enter(self, state: State) -> None:
        self._state = state
        self._route()
        if self._key_task:
            self._key_task.cancel()
            self._key_task = None
        if state is State.IDLE:
            if self.detector:
                print('\n[idle] say "hey jarvis"')
            else:
                self._key_task = asyncio.create_task(self._wait_key())

    def _route(self) -> None:
        """IDLE: mic to the wake word only. IDENTIFYING: to identify(), or to the speech gate in
        the listen window after a reminder. Session: to LiveKit."""
        if not self.audio:
            return
        tap = None
        if self._state is State.IDLE and self.detector:
            tap = self.detector.feed
        elif self._state is State.IDENTIFYING:
            tap = self._listener.feed if self._listener else self._recorder.feed
        self.audio.set_tap(tap)
        self.audio.set_source(self._source if self._state is State.IN_SESSION else None)

    async def _wait_key(self) -> None:
        await console_keys.wait_for_enter("\n[idle] press Enter to talk")
        self.on_wake()

    async def keep_mic_open(self) -> None:
        """Opens the mic and speaker, and reopens them every MIC_RETRY_S while they fail."""
        while True:
            if self.audio and self.audio.healthy:
                await asyncio.sleep(1)
                continue
            if self.audio:
                log.error("audio stream stopped (mic or speaker disconnected?); reopening")
                self.audio.stop()
                self.audio = None
            try:
                audio = DuplexAudio(
                    self._loop, _device(INPUT_DEVICE), _device(OUTPUT_DEVICE), AEC_DELAY_MS,
                    tap_point=WAKEWORD_AUDIO_SOURCE,
                )
                audio.start()
            except Exception as e:
                log.error("cannot open the mic/speaker (%s); retrying in %.0f s", e, MIC_RETRY_S)
                await asyncio.sleep(MIC_RETRY_S)
                continue
            self.audio = audio
            self._route()
            log.info("mic and speaker open")

    # --- feedback ----------------------------------------------------------------------------

    def play(self, sound: str) -> None:
        if self.audio and sound in self._sounds:
            self.audio.playback.write(self._sounds[sound])

    async def wait_quiet(self) -> None:
        for _ in range(600):  # 30 s at most
            if not self.audio or self.audio.playback.pending_s() == 0:
                return
            await asyncio.sleep(0.05)

    def reset_detector(self) -> None:
        if self.detector:
            self.detector.reset()

    async def wait_for_speech(self, timeout: float) -> bool:
        """After a reminder: someone speaks, or presses Enter, within `timeout` seconds."""
        gate = SpeechGate(self._loop, REMINDER_SPEECH_DBFS)
        self._listener = gate
        self._route()
        key = asyncio.create_task(console_keys.wait_for_enter(
            f"\n[reminder] speak (or press Enter) within {timeout:.0f} s to talk with the robot"
        ))
        heard = asyncio.create_task(gate.wait(timeout))
        try:
            done, _ = await asyncio.wait({key, heard}, return_when=asyncio.FIRST_COMPLETED)
            return key in done or heard.result()
        finally:
            for t in (key, heard):
                t.cancel()
            self._listener = None
            self._route()

    # --- identification and token ------------------------------------------------------------

    async def identify(self, after_reminder: str | None = None) -> Grant | None:
        ctx = IdentifyContext(
            play=self.play,
            fetch_token=lambda code: self.fetch_token(code, after_reminder),
            read_code=lambda prompt: console_keys.read_line(prompt, allowed="0123456789", max_len=CODE_MAX),
            recorder=self._recorder,
            max_tries=IDENTIFY_CODE_TRIES,
            send_clip=lambda wav: self.fetch_voice_grant(wav, after_reminder),
            wait_quiet=self.wait_quiet,
            clip_s=IDENTIFY_CLIP_S,
        )
        try:
            return await self._identify(ctx)
        finally:
            self._recorder.take()  # nothing heard while identifying is kept

    async def fetch_token(self, code: str | None, after_reminder: str | None = None) -> Grant:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{TOKEN_SERVER_URL}/token",
                    json={"identity": ROBOT_ID, "code": code, "after_reminder": after_reminder},
                    headers={"x-robot-key": ROBOT_KEY},
                )
        except httpx.TransportError as e:
            raise TokenServerUnreachable(str(e)) from e
        if resp.status_code == 403 and code is not None:
            detail = resp.json().get("detail", {})
            left = detail.get("tries_left") if isinstance(detail, dict) else None
            raise CodeRefused(f"wrong code ({left} tries left)" if left is not None else "wrong code")
        if resp.status_code == 429:
            wait = resp.headers.get("Retry-After", "?")
            raise CodeRefused(f"too many wrong codes, try again in {wait} s", locked=True)
        if resp.status_code >= 500:
            raise TokenServerUnreachable(f"token server error {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    async def fetch_voice_grant(self, wav: bytes, after_reminder: str | None = None) -> Grant:
        """Step 10: the token server matches the voice; an unknown one gets an anonymous grant."""
        params = {"identity": ROBOT_ID}
        if after_reminder:
            params["after_reminder"] = after_reminder
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    f"{TOKEN_SERVER_URL}/session/identify",
                    params=params,
                    content=wav,
                    headers={"x-robot-key": ROBOT_KEY, "content-type": "audio/wav"},
                )
        except httpx.TransportError as e:
            raise TokenServerUnreachable(str(e)) from e
        if resp.status_code >= 500:
            raise TokenServerUnreachable(f"token server error {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    # --- meeting reminders (step 9) ----------------------------------------------------------

    async def fetch_due(self) -> list[dict]:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{TOKEN_SERVER_URL}/schedule/due",
                params={"identity": ROBOT_ID},
                headers={"x-robot-key": ROBOT_KEY},
            )
        resp.raise_for_status()
        return resp.json()

    async def fetch_reminder(self, meeting_id: str) -> Grant | None:
        """The announcement session's grant; None if the meeting is no longer pending (409)."""
        print("\n[reminder] Nhắc lịch họp / Meeting reminder")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{TOKEN_SERVER_URL}/session/reminder",
                    json={"identity": ROBOT_ID, "meeting_id": meeting_id},
                    headers={"x-robot-key": ROBOT_KEY},
                )
        except httpx.TransportError as e:
            raise TokenServerUnreachable(str(e)) from e
        if resp.status_code == 409:
            log.info("meeting %s is no longer pending; no reminder", meeting_id)
            return None
        if resp.status_code >= 500:
            raise TokenServerUnreachable(f"token server error {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    # --- session -----------------------------------------------------------------------------

    async def run_session(self, info: Grant, joined: Callable[[], None]) -> None:
        room = rtc.Room(loop=self._loop)
        done = asyncio.Event()
        play_tasks: set[asyncio.Task] = set()
        camera: Camera | None = None

        @room.on("track_subscribed")
        def _on_track(track: rtc.Track, _pub, participant: rtc.RemoteParticipant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                log.info("playing audio from %s", participant.identity)
                task = asyncio.create_task(self._play_track(track))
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

            self._source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
            track = rtc.LocalAudioTrack.create_audio_track("robot-mic", self._source)
            await room.local_participant.publish_track(
                track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            )
            joined()  # IN_SESSION: the mic now goes to the room
            camera = await publish_camera(room)
            await done.wait()
            await asyncio.sleep(0.5)  # let the last words reach the playback buffer
        finally:
            self._source = None
            self._route()
            if camera:
                await asyncio.to_thread(camera.stop)
            for t in play_tasks:
                t.cancel()
            await room.disconnect()
            log.info("session ended")

    async def _play_track(self, track: rtc.Track) -> None:
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=CHANNELS)
        async for event in stream:
            if self.audio:
                self.audio.playback.write(bytes(event.frame.data))
        await stream.aclose()


def load_detector(loop: asyncio.AbstractEventLoop, on_wake: Callable[[float], object]):
    """The wake word detector, or None (key press) if the model can't be loaded."""
    if ACTIVATION_MODE == "key":
        return None
    if ACTIVATION_MODE != "wakeword":
        raise SystemExit(f"ACTIVATION_MODE must be wakeword or key, not {ACTIVATION_MODE!r}")
    from wakeword import DetectionRule, WakeWordDetector, WakeWordUnavailable, load_model

    try:
        model = load_model(WAKEWORD_MODEL, WAKEWORD_SPEEX_NS, WAKEWORD_VAD_THRESHOLD)
    except WakeWordUnavailable as e:
        log.error("wake word off, falling back to the key press: %s", e)
        return None
    detector = WakeWordDetector(
        model,
        WAKEWORD_MODEL,
        DetectionRule(WAKEWORD_THRESHOLD, WAKEWORD_PATIENCE),
        loop,
        on_wake,
        debug_save=WAKEWORD_DEBUG_SAVE,
    )
    log.info(
        "wake word %r: threshold %.2f, patience %d, audio %s%s",
        WAKEWORD_MODEL, WAKEWORD_THRESHOLD, WAKEWORD_PATIENCE, WAKEWORD_AUDIO_SOURCE,
        ", saving debug clips" if WAKEWORD_DEBUG_SAVE else "",
    )
    return detector


async def main() -> None:
    if IDENTIFY_MODE not in IDENTIFIERS:
        raise SystemExit(
            f"IDENTIFY_MODE must be one of {', '.join(IDENTIFIERS)}, not {IDENTIFY_MODE!r}"
        )
    loop = asyncio.get_running_loop()
    controller: Controller | None = None
    detector = load_detector(loop, lambda score: controller and controller.on_wake(score))
    robot = RobotIO(loop, detector, IDENTIFIERS[IDENTIFY_MODE])
    controller = Controller(
        robot,
        Timing(IDENTIFY_TIMEOUT_S, WAKEWORD_COOLDOWN_S, REMINDER_LISTEN_WINDOW_S, REMINDER_MAX_S),
    )
    robot.on_wake = controller.on_wake
    if detector:
        detector.start()
    mic = asyncio.create_task(robot.keep_mic_open())

    def start_reminder(m: DueMeeting) -> bool:
        return controller.request_reminder(lambda: robot.fetch_reminder(m.meeting_id), m.meeting_id)

    tasks = [mic]
    if SCHEDULE_POLL_S > 0:
        scheduler = Scheduler(robot.fetch_due, start_reminder, poll_s=SCHEDULE_POLL_S)
        tasks.append(asyncio.create_task(scheduler.run()))
    else:
        log.info("meeting reminders off (SCHEDULE_POLL_S=0)")
    try:
        await controller.run()
    finally:
        for t in tasks:
            t.cancel()
        if detector:
            detector.stop()
        if robot.audio:
            robot.audio.stop()


if __name__ == "__main__":
    if "--list-devices" in sys.argv:
        import sounddevice as sd

        print(sd.query_devices())
        sys.exit(0)
    if "--download-model" in sys.argv:
        from wakeword import download_model

        download_model(WAKEWORD_MODEL)
        print(f"downloaded {WAKEWORD_MODEL}")
        sys.exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
