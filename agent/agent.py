"""Technopark receptionist: LiveKit Agents worker with a realtime speech-to-speech model.

Run:  python agent.py dev      (local development, connects to LIVEKIT_URL)
      python agent.py start    (production)
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
import re
import threading
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types as genai_types
from livekit import api
from livekit.agents import (
    Agent,
    AgentSession,
    APIConnectOptions,
    ConversationItemAddedEvent,
    JobContext,
    JobProcess,
    RunContext,
    UserStateChangedEvent,
    WorkerOptions,
    cli,
    function_tool,
    get_job_context,
    mcp,
    room_io,
)
# Plugins must be imported at module level (they register on the main thread).
from livekit.agents.utils import images
from livekit.agents.voice import VoiceActivityVideoSampler
from livekit.plugins import google, openai
from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad

import meetings
import persona as persona_store
import voice_profile
from memory_api import MemoryContext, create_memory
from persona import PERSONA_FIELDS, normalize, validate
from prompts import (
    ANNOUNCE_GENERIC,
    GREETING,
    RETURNING_GREETING,
    announce_instructions,
    build_announcer_instructions,
    build_instructions,
)

load_dotenv(Path(__file__).resolve().parent.parent / ".env")  # project-root .env
logger = logging.getLogger("receptionist")

AGENT_NAME = os.getenv("AGENT_NAME", "technopark-receptionist")
MCP_GUEST_URL = os.getenv("MCP_GUEST_URL", "http://localhost:8001/mcp")
REALTIME_PROVIDER = os.getenv("REALTIME_PROVIDER", "openai")  # openai | azure | gemini | vertex
# Gemini takes frames as a live video input. OpenAI and Azure store each frame as a permanent
# conversation item, so the cost of every turn would keep growing: they stay audio-only.
VIDEO_ENABLED = REALTIME_PROVIDER in ("gemini", "vertex")
REALTIME_CONNECT_TIMEOUT_S = float(os.getenv("REALTIME_CONNECT_TIMEOUT_S", "30"))
IDLE_TIMEOUT_S = float(os.getenv("IDLE_TIMEOUT_S", "45"))
VAD_THRESHOLD = float(os.getenv("VAD_THRESHOLD", "0.8"))  # higher = less sensitive
VAD_SILENCE_MS = int(os.getenv("VAD_SILENCE_MS", "600"))  # pause that ends the user's turn
# Only for a session with no job metadata at all (console mode, the Agents playground).
MEMORY_USER_ID = os.getenv("MEMORY_USER_ID", "guest-1")
CONSOLE_ROBOT_ID = os.getenv("CONSOLE_ROBOT_ID", "robot-01")  # the robot meetings booked there go to
USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # same rule as token-server's user_codes.py
ROBOT_ID = USER_ID  # same rule as token-server's robot_keys.py
MEMORY = create_memory()  # Postgres memory (memory_pg/), through memory_api.py
# Roadmap step 9: meetings, in the same database as the memory (docs/step9-schedule.md)
MEETINGS = meetings.MeetingStore(os.getenv("MEMORY_PG_DSN", ""))
VOICE_PROFILES = voice_profile.VoiceProfiles(os.getenv("MEMORY_PG_DSN", ""))  # step 10: forget only
MEETING_TIMEOUT_S = 5  # a tool call or a session start waits this long for the database
ANNOUNCE_MAX_S = 45  # the reminder announcement; the robot closes the room itself after 60 s
FORGET_TIMEOUT_S = 5  # in a tool call, while the guest waits; retried at shutdown on failure
# The default 10 s would kill the job during the final memory flush. Must outlast it.
SHUTDOWN_TIMEOUT_S = MEMORY.flush_timeout_s + 10


def build_turn_detection() -> ServerVad:
    """Server VAD with a tunable threshold; the plugin defaults trigger on lobby noise."""
    return ServerVad(
        type="server_vad",
        threshold=VAD_THRESHOLD,
        prefix_padding_ms=300,
        silence_duration_ms=VAD_SILENCE_MS,
        create_response=True,
        interrupt_response=True,
    )


def build_realtime_model():
    if REALTIME_PROVIDER == "azure":
        # Reads AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY from the environment.
        model = openai.realtime.RealtimeModel.with_azure(
            azure_deployment=os.environ["AZURE_OPENAI_REALTIME_DEPLOYMENT"],
            voice=os.getenv("REALTIME_VOICE", "marin"),
            # Azure's plugin default (threshold 0.5, 200 ms silence) lets speaker echo
            # and lobby noise cancel the robot mid-sentence.
            turn_detection=build_turn_detection(),
            input_audio_noise_reduction="far_field",
        )
        # with_azure() doesn't forward conn_options; the default 10 s handshake
        # timeout is too short for some Azure hosts.
        model._opts.conn_options = APIConnectOptions(
            max_retry=3, retry_interval=2.0, timeout=REALTIME_CONNECT_TIMEOUT_S
        )
        return model
    if VIDEO_ENABLED:
        return google.realtime.RealtimeModel(
            # gemini reads GOOGLE_API_KEY. vertex reads the service account key named by
            # GOOGLE_APPLICATION_CREDENTIALS, which also gives the project.
            vertexai=REALTIME_PROVIDER == "vertex",
            model=os.getenv("GEMINI_REALTIME_MODEL", "gemini-3.8-live"),
            voice=os.getenv("REALTIME_VOICE", "Puck"),
            temperature=0.6,
            # The plugin default upscales every frame to 1024 px on the audio event loop.
            # The camera already sends the size we want (CAMERA_WIDTH, CAMERA_HEIGHT).
            image_encode_options=images.EncodeOptions(format="JPEG", quality=75),
            # Video fills the context fast; without this Gemini cuts the session short.
            context_window_compression=genai_types.ContextWindowCompressionConfig(
                sliding_window=genai_types.SlidingWindow()
            ),
        )
    return openai.realtime.RealtimeModel(
        model=os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime"),
        voice=os.getenv("REALTIME_VOICE", "marin"),
        temperature=0.7,
        turn_detection=build_turn_detection(),
        input_audio_noise_reduction="far_field",
    )


@dataclass(frozen=True)
class JobInfo:
    """Who is talking and why the session started. Set by the token server, never by the model."""

    user_id: str | None  # None: anonymous session (no ID code): no memory, no persona changes
    trigger: str = "wake_word"  # "wake_word" (the guest started it) | "schedule" (a reminder)
    meeting_id: str | None = None  # schedule: the meeting to announce
    robot_id: str | None = None  # the robot in the room: meetings booked here are reminded by it
    after_reminder: str | None = None  # meeting announced just before; token-server checked owner


def parse_job_metadata(raw: str) -> JobInfo:
    """Token-server dispatch metadata:
    {"user_id", "trigger", "meeting_id", "robot_id", "after_reminder"}.

    "user_id": null is an anonymous session (the guest gave no ID code, Roadmap step 8), and always
    for trigger "schedule" (nobody is identified yet when a reminder starts, step 9). Empty metadata
    (console mode, the Agents playground) uses MEMORY_USER_ID. Anything else that doesn't parse
    raises ValueError: guessing a user would mix one guest's memories into another's.
    """
    if not raw:
        return JobInfo(MEMORY_USER_ID, robot_id=CONSOLE_ROBOT_ID)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError("job metadata is not JSON") from e
    if not isinstance(data, dict):
        raise ValueError("job metadata is not a JSON object")
    user_id, trigger, meeting_id = data.get("user_id"), data.get("trigger"), data.get("meeting_id")
    robot_id, after_reminder = data.get("robot_id"), data.get("after_reminder")
    if user_id is not None and (not isinstance(user_id, str) or not USER_ID.match(user_id)):
        raise ValueError(f"bad user_id in job metadata: {user_id!r}")
    if trigger not in ("wake_word", "schedule"):
        raise ValueError(f"bad trigger in job metadata: {trigger!r}")
    if trigger == "schedule" and user_id is not None:
        raise ValueError("a reminder session must not carry a user_id")
    for name, value in (("meeting_id", meeting_id), ("after_reminder", after_reminder)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"bad {name} in job metadata: {value!r}")
    if robot_id is not None and (not isinstance(robot_id, str) or not ROBOT_ID.match(robot_id)):
        raise ValueError(f"bad robot_id in job metadata: {robot_id!r}")
    return JobInfo(user_id, trigger, meeting_id, robot_id, after_reminder)


async def hang_up() -> None:
    """Delete the room: disconnects the robot and ends the session."""
    ctx = get_job_context()
    try:
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
    except api.TwirpError as e:
        # The idle goodbye and the model's end_conversation can both hang up: already gone.
        if e.code != "not_found":
            raise


# Tools that store something for the guest: an anonymous session has no one to attach it to.
GUEST_TOOLS = frozenset(
    {
        "forget_guest", "record_memory_consent", "propose_persona_change", "confirm_persona_change",
        "propose_meeting", "confirm_meeting", "list_my_meetings", "cancel_meeting",
    }
)
NOT_IDENTIFIED = (
    "This guest has no ID code, so nothing can be stored or kept for next time. Tell the guest "
    "briefly; they can enter their ID code when they start their next conversation."
)
NOT_IDENTIFIED_MEETING = (
    "You need to know who the guest is to book, list or cancel their meetings, and this guest has "
    "no ID code. Tell them briefly; they can enter their ID code when they start their next "
    "conversation."
)
MEETINGS_DOWN = (
    "The meeting list can't be reached because of a technical problem. Nothing was changed. "
    "Apologize and suggest asking the front desk staff or trying again later."
)


def local_now() -> datetime:
    return datetime.now(MEETINGS.settings.tz)


async def forget_everything(user_id: str) -> None:
    """Memory, meetings and the voice print, all attempted; raises the first failure (retried at
    shutdown)."""
    results = await asyncio.gather(
        MEMORY.forget(user_id), MEETINGS.forget(user_id), VOICE_PROFILES.forget(user_id),
        return_exceptions=True,
    )
    for r in results:
        if isinstance(r, BaseException):
            raise r


def tool_name(tool) -> str:
    info = getattr(tool, "info", None)
    return getattr(info, "name", "")


class Receptionist(Agent):
    def __init__(
        self,
        user_id: str | None,
        session_id: str,
        mem: MemoryContext,
        persona: dict[str, str],
        robot_id: str | None = None,
        just_reminded: meetings.Meeting | None = None,
    ) -> None:
        self.user_id = user_id
        self.session_id = session_id
        self.robot_id = robot_id
        # Kept to rebuild the instructions when the persona or the consent changes.
        self.notes = mem.notes
        self.consent = mem.consent
        self.persona = persona
        self.just_reminded = just_reminded  # only ever this guest's own meeting
        self.pending: dict[str, str] | None = None  # proposed persona change, not saved yet
        self.meeting: meetings.Proposal | None = None  # proposed meeting, not saved yet
        self.forgotten = False  # forget_guest ran: nothing of this session is stored
        self.forget_pending = False  # it failed: retry at shutdown
        super().__init__(instructions=self._build_instructions())

    @property
    def identified(self) -> bool:
        return self.user_id is not None

    def _build_instructions(self) -> str:
        tz = MEETINGS.settings.tz
        reminded = self.just_reminded
        return build_instructions(
            self.notes,
            self.persona,
            vision=VIDEO_ENABLED,
            consent=self.consent,
            identified=self.identified,
            now=meetings.spoken_time(local_now(), tz),
            just_reminded=(reminded.id, meetings.describe(reminded, tz)) if reminded else None,
        )

    async def drop_guest_tools(self) -> None:
        """Anonymous session: remove the tools that store something for the guest. Call it
        before session.start(), so the model never sees them."""
        await self.update_tools([t for t in self.tools if tool_name(t) not in GUEST_TOOLS])

    async def _refresh_instructions(self) -> None:
        try:
            await self.update_instructions(self._build_instructions())
        except Exception:
            # The model still has the change in the conversation, so it can follow it.
            logger.exception("instructions update failed user=%s", self.user_id)

    # Stays here rather than on the MCP server: it needs the job context and the playout.
    @function_tool
    async def end_conversation(self, context: RunContext) -> None:
        """End the conversation after the guest says goodbye. Say your farewell first."""
        await context.wait_for_playout()
        await hang_up()

    @function_tool
    async def forget_guest(self, context: RunContext) -> str:
        """Erase everything remembered about this guest, at their explicit request."""
        if not self.identified:
            return NOT_IDENTIFIED
        self.forgotten = True
        self.notes = ""
        self.meeting = self.just_reminded = None
        try:
            await asyncio.to_thread(lambda: persona_store.store().delete(self.user_id))
        except Exception:
            logger.exception("persona erase failed user=%s", self.user_id)
        try:
            await asyncio.wait_for(forget_everything(self.user_id), FORGET_TIMEOUT_S)
        except Exception:
            logger.exception("memory erase failed user=%s; retrying at session end", self.user_id)
            self.forget_pending = True
            # Must return text: a tool returning None gets no reply, and the robot goes silent.
            return "Everything will be erased when the conversation ends. Tell the guest."
        return "Everything about the guest has been erased. Tell the guest."

    # Here, not on the MCP server: the guest id must come from the agent, not from the model.
    @function_tool
    async def record_memory_consent(self, context: RunContext, agreed: bool) -> str:
        """Save the guest's answer to whether you may remember them for next visits.

        Args:
            agreed: True only if the guest clearly said yes.
        """
        if not self.identified:
            return NOT_IDENTIFIED
        if self.forgotten:
            return "The guest asked to be forgotten in this conversation. Nothing is stored."
        if self.consent == "unavailable":
            return "Memory is not available right now. Tell the guest you can't remember them today."
        try:
            await MEMORY.set_consent(self.user_id, self.session_id, agreed)
        except Exception:
            logger.exception("consent save failed user=%s", self.user_id)
            return "Not saved because of a technical problem. Tell the guest you'll ask next time."
        self.consent = "granted" if agreed else "refused"
        if not agreed:
            self.notes = ""
        await self._refresh_instructions()
        if agreed:
            return "Saved: you may remember this guest. Thank them briefly and carry on."
        return "Saved: nothing about this guest will be remembered. Acknowledge it briefly."

    # Here, not on the MCP server: the guest id must come from the agent, not from the model.
    @function_tool
    async def propose_persona_change(
        self, context: RunContext, field: str, value: str, pronunciation: str = ""
    ) -> str:
        """Note that the guest wants to change one of your persona attributes. Does NOT save it.

        Args:
            field: The attribute: name, name_pronunciation, self_pronoun, guest_pronoun, tone
                or language.
            value: The new value the guest wants.
            pronunciation: Only with field "name": how the guest says the name, spelled the way
                a Vietnamese reader would say it aloud, e.g. "Đai-nô" for "Dyno". Leave it empty
                if the name is read as it is written.
        """
        if not self.identified:
            return NOT_IDENTIFIED
        if err := validate(field, value):
            return err
        changes = {field: normalize(value)}
        if field == "name":
            # A new name without a pronunciation must not keep the old name's pronunciation.
            pron = normalize(pronunciation)
            if pron and (err := validate("name_pronunciation", pron)):
                return err
            changes["name_pronunciation"] = pron
        self.pending = changes
        said = f" (read '{changes['name_pronunciation']}')" if changes.get("name_pronunciation") else ""
        return (
            f"Not saved yet. Ask the guest to confirm: change {PERSONA_FIELDS[field].description} "
            f"to '{changes[field]}'{said}? Call confirm_persona_change only after a clear yes."
        )

    @function_tool
    async def confirm_persona_change(self, context: RunContext) -> str:
        """Save the change just proposed. Call it only after the guest clearly agreed."""
        if not self.identified:
            return NOT_IDENTIFIED
        if not self.pending:
            return "Nothing has been proposed. Call propose_persona_change first."
        changes = self.pending
        self.pending = None
        fields = ",".join(changes)
        store = persona_store.store
        try:
            await asyncio.to_thread(lambda: store().update(self.user_id, changes))
            persona = await asyncio.to_thread(lambda: store().get(self.user_id))
        except Exception:
            logger.exception("persona save failed user=%s fields=%s", self.user_id, fields)
            return (
                "Not saved because of a technical problem. Use the new value for this "
                "conversation, and tell the guest you may not remember it next time."
            )
        logger.info("persona changed user=%s fields=%s", self.user_id, fields)
        self.persona = persona
        # Saved anyway if this fails: the next session starts with it.
        await self._refresh_instructions()
        saved = ", ".join(f"{k} = '{v}'" for k, v in changes.items())
        return f"Saved: {saved}. Use it from now on and confirm it to the guest."

    # --- meetings (Roadmap step 9) -----------------------------------------------------------
    # Here, not on the MCP server: the meeting belongs to the user id from the job metadata, and
    # there is deliberately no parameter for another person.

    @function_tool
    async def propose_meeting(
        self,
        context: RunContext,
        starts_at: str,
        title: str,
        with_whom: str,
        guest_name: str,
        location: str = "",
    ) -> str:
        """Check a meeting the guest wants to book for themselves. Does NOT save it.

        Args:
            starts_at: When it starts, ISO 8601 with the offset, e.g. 2026-12-07T15:00:00+07:00.
            title: What the meeting is about; the reminder announces it.
            with_whom: The person or company the meeting is with.
            guest_name: The guest's name, as the reminder should say it.
            location: Where it takes place, if the guest said. Not announced.
        """
        if not self.identified:
            return NOT_IDENTIFIED_MEETING
        if self.robot_id is None:
            return "Meetings can't be booked from this device. Tell the guest briefly."
        s = MEETINGS.settings
        result = meetings.validate(starts_at, title, with_whom, guest_name, location, local_now(), s)
        if isinstance(result, str):
            self.meeting = None
            return result
        self.meeting = result
        remind_at, _ = meetings.reminder_for(result.starts_at, local_now(), s)
        when = (
            f"You will remind them aloud at the front desk at {remind_at.astimezone(s.tz):%H:%M}"
            if remind_at
            else "It starts too soon for a reminder; tell them so"
        )
        return (
            f"Not saved yet. Read back to {result.guest_name}: a meeting "
            f"{meetings.describe(result, s.tz)}. {when}, with their name, the time, the topic and "
            "who it is with. Call confirm_meeting only after a clear yes."
        )

    @function_tool
    async def confirm_meeting(self, context: RunContext) -> str:
        """Save the meeting just proposed. Call it only after the guest clearly agreed."""
        if not self.identified:
            return NOT_IDENTIFIED_MEETING
        if not self.meeting:
            return "Nothing has been proposed. Call propose_meeting first."
        proposal, self.meeting = self.meeting, None
        now = local_now()
        if proposal.starts_at <= now:
            return "That time has passed in the meantime. Ask the guest for a new time."
        try:
            saved = await asyncio.wait_for(
                MEETINGS.insert(self.user_id, self.robot_id, self.session_id, proposal, now),
                MEETING_TIMEOUT_S,
            )
        except Exception:
            logger.exception("meeting save failed user=%s", self.user_id)
            return (
                "The meeting could not be saved because of a technical problem, so there will be "
                "no reminder. Apologize and suggest trying again later."
            )
        logger.info("meeting booked user=%s meeting=%s", self.user_id, saved.id)
        return f"Saved: the meeting {meetings.describe(saved, MEETINGS.settings.tz)}. Confirm it to the guest."

    @function_tool
    async def list_my_meetings(self, context: RunContext) -> str:
        """The guest's own upcoming meetings, soonest first."""
        if not self.identified:
            return NOT_IDENTIFIED_MEETING
        try:
            found = await asyncio.wait_for(MEETINGS.upcoming(self.user_id), MEETING_TIMEOUT_S)
        except Exception:
            logger.exception("meeting list failed user=%s", self.user_id)
            return MEETINGS_DOWN
        if not found:
            return "The guest has no upcoming meetings."
        tz = MEETINGS.settings.tz
        lines = "\n".join(f"- id {m.id}: {meetings.describe(m, tz)}" for m in found)
        return f"Upcoming meetings (don't read the ids aloud):\n{lines}"

    @function_tool
    async def cancel_meeting(self, context: RunContext, meeting_id: str) -> str:
        """Cancel one of the guest's own meetings, after they confirmed which one.

        Args:
            meeting_id: The id from list_my_meetings, or of the meeting just announced.
        """
        if not self.identified:
            return NOT_IDENTIFIED_MEETING
        try:
            cancelled = await asyncio.wait_for(
                MEETINGS.cancel(self.user_id, meeting_id), MEETING_TIMEOUT_S
            )
        except Exception:
            logger.exception("meeting cancel failed user=%s", self.user_id)
            return MEETINGS_DOWN
        if cancelled is None:
            return (
                "No upcoming meeting of this guest has that id. Call list_my_meetings to find it."
            )
        logger.info("meeting cancelled user=%s meeting=%s", self.user_id, cancelled.id)
        return (
            f"Cancelled: the meeting {meetings.describe(cancelled, MEETINGS.settings.tz)}. "
            "There will be no reminder. Confirm it to the guest."
        )


class Announcer(Agent):
    """The reminder announcement (trigger "schedule"): no memory, no tools, nothing stored.
    The session hears nothing (audio input off) and the entrypoint deletes the room after it."""

    def __init__(self) -> None:
        super().__init__(instructions=build_announcer_instructions(persona_store.defaults()))


def announcement(meeting: meetings.Meeting | None) -> str:
    if meeting is None:
        return ANNOUNCE_GENERIC
    tz = MEETINGS.settings.tz
    return announce_instructions(
        meeting.guest_name, f"{meeting.starts_at.astimezone(tz):%H:%M}", meeting.title, meeting.with_whom
    )


async def run_announcement(ctx: JobContext, job: JobInfo) -> None:
    """Speak first, announce the meeting, end the room. Whoever answers is identified afterwards
    by the robot, in a new session (docs/step9-schedule.md)."""
    meeting = None
    try:
        if job.meeting_id:
            meeting = await asyncio.wait_for(MEETINGS.get(job.meeting_id), MEETING_TIMEOUT_S)
        if meeting is None:
            logger.warning("meeting %s not found: generic announcement", job.meeting_id)
    except Exception:
        logger.exception("meeting %s load failed: generic announcement", job.meeting_id)

    async def _close() -> None:
        try:
            await asyncio.wait_for(MEMORY.aclose(), 5)  # the pool the meeting load opened
        except Exception:
            logger.exception("database close failed")

    ctx.add_shutdown_callback(_close)
    session = AgentSession(llm=build_realtime_model())
    await session.start(
        room=ctx.room,
        agent=Announcer(),
        room_options=room_io.RoomOptions(
            audio_input=False,  # nothing a bystander says reaches the model
            video_input=False,
            delete_room_on_close=True,
        ),
    )
    try:
        handle = session.generate_reply(instructions=announcement(meeting))
        await asyncio.wait_for(handle.wait_for_playout(), ANNOUNCE_MAX_S)
    except Exception:
        logger.exception("announcement failed meeting=%s", job.meeting_id)
    finally:
        await hang_up()


def prewarm(proc: JobProcess) -> None:
    """Set up the persona table and prune old episodic memory before a guest arrives. In a
    thread, so a slow database never delays the process start."""

    def warm() -> None:
        try:
            persona_store.store()
        except Exception:
            logger.exception("persona table setup failed; will retry when a session starts")
        try:
            MEMORY.warm_up()
        except Exception:
            logger.exception("memory warm-up failed; will retry when a session starts")

    threading.Thread(target=warm, daemon=True).start()


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()

    try:
        job = parse_job_metadata(ctx.job.metadata)
    except ValueError:
        # Delete the room so the robot goes back to idle instead of waiting for an agent.
        logger.exception("refusing session in room %s", ctx.room.name)
        await hang_up()
        return
    user_id = job.user_id
    logger.info(
        "session start user=%s trigger=%s meeting=%s after_reminder=%s",
        user_id, job.trigger, job.meeting_id, job.after_reminder,
    )
    if job.trigger == "schedule":
        await run_announcement(ctx, job)
        return
    session_id = ctx.room.name

    async def load_memory() -> MemoryContext:
        if user_id is None:
            return MemoryContext()  # anonymous: nothing to load, consent "unavailable"
        try:
            mem = await MEMORY.load(user_id)
        except Exception:  # load() shouldn't raise; a bug in it must not cost the session
            logger.exception("memory load failed; continuing without memory")
            mem = MemoryContext()
        logger.info(
            "memory loaded user=%s consent=%s notes=%d chars load_ms=%.0f",
            user_id, mem.consent, len(mem.notes), mem.load_ms,
        )
        return mem

    async def load_persona() -> dict[str, str]:
        if user_id is None:
            return persona_store.defaults()
        try:
            load = asyncio.to_thread(lambda: persona_store.store().get(user_id))
            return await asyncio.wait_for(load, timeout=5)
        except Exception:
            logger.exception("persona load failed; using the default persona")
            return persona_store.defaults()

    async def load_reminded() -> meetings.Meeting | None:
        """The meeting announced just before this session, if it is this guest's."""
        if user_id is None or not job.after_reminder:
            return None
        try:
            get = MEETINGS.get(job.after_reminder, user_id=user_id)
            return await asyncio.wait_for(get, MEETING_TIMEOUT_S)
        except Exception:
            logger.exception("announced meeting load failed; continuing without it")
            return None

    mem, persona, reminded = await asyncio.gather(load_memory(), load_persona(), load_reminded())
    receptionist = Receptionist(user_id, session_id, mem, persona, job.robot_id, reminded)
    if user_id is None:
        await receptionist.drop_guest_tools()

    session = AgentSession(
        llm=build_realtime_model(),
        mcp_servers=[
            mcp.MCPServerHTTP(
                url=MCP_GUEST_URL,
                timeout=10,
                # Per-call limit (default 5 s); must outlast web_search's 15 s Tavily timeout.
                client_session_timeout_seconds=20,
            )
        ],
        user_away_timeout=IDLE_TIMEOUT_S,
        # Same rate either way: Gemini reports the guest as speaking only when they interrupt, so
        # the default sampler stays at 0.3 fps and a paper held up during a question arrives too late.
        video_sampler=VoiceActivityVideoSampler(speaking_fps=1.0, silent_fps=1.0),
    )

    @session.on("user_state_changed")
    def _on_user_state(ev: UserStateChangedEvent) -> None:
        if ev.new_state == "away":
            asyncio.create_task(_idle_goodbye())

    async def _idle_goodbye() -> None:
        logger.info("guest idle, closing session")
        handle = session.generate_reply(
            instructions="The guest has been silent for a while. Say a brief, polite goodbye "
            "in the language of the conversation (Vietnamese if unsure)."
        )
        await handle.wait_for_playout()
        await hang_up()

    # Every finished turn goes to the memory queue; extraction runs in the background.
    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        if user_id is None or receptionist.forgotten or getattr(item, "type", None) != "message":
            return
        try:
            MEMORY.enqueue(user_id, session_id, item.role, item.text_content or "")
        except Exception:
            logger.exception("memory enqueue failed")

    # Runs after the room is gone, so a slow LLM never delays the conversation.
    async def _flush_memory() -> None:
        try:
            if user_id is None:
                return  # anonymous: nothing was queued
            if receptionist.forget_pending:
                await forget_everything(user_id)
                return
            if receptionist.forgotten:
                return
            await asyncio.wait_for(MEMORY.flush(user_id, session_id), MEMORY.flush_timeout_s)
        except TimeoutError:
            logger.error("memory flush timed out user=%s: the last batch was lost", user_id)
        except Exception:
            logger.exception("memory flush failed user=%s: the last batch was lost", user_id)
        finally:
            try:
                await asyncio.wait_for(MEMORY.aclose(), 5)
            except Exception:
                logger.exception("memory close failed")

    ctx.add_shutdown_callback(_flush_memory)

    await session.start(
        room=ctx.room,
        agent=receptionist,
        room_options=room_io.RoomOptions(
            video_input=VIDEO_ENABLED,
            # If the session dies (model or network error), this sends the robot back to idle.
            # Without it the robot waits in the room forever with its mic and camera on.
            delete_room_on_close=True,
        ),
    )
    await session.generate_reply(instructions=RETURNING_GREETING if mem.notes else GREETING)


if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            agent_name=AGENT_NAME,
            shutdown_process_timeout=SHUTDOWN_TIMEOUT_S,
        )
    )
