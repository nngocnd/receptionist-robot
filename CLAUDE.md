# CLAUDE.md
 
This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.
 
## Secrets
 
- **Never read `.env`** (or any `.env.*` file other than `.env.example`): no Read, cat, grep, sed, or scripts that load and print it. It contains the user's real API keys.
- To find out which variables exist, read `.env.example`. If you need to know whether a key is set or valid, ask the user to check, or run the program and read its error.
- Never print, log, or commit secret values.
 
## Commands
 
All four components read the single `.env` in the repo root. Use the venv at `.venv` (Windows: `.venv\Scripts\python.exe`). Tests exist in `agent/tests/` (the Postgres memory, see `memory_pg/` below, the persona, anonymous sessions, meetings), `token-server/tests/` (reminder endpoints) and `robot-client/tests/` (state machine, identify, wake word rule, scheduler); there is no linter config.
 
```bash
pip install -r agent/requirements.txt -r mcp-guest/requirements.txt -r token-server/requirements.txt -r robot-client/requirements.txt
 
# local run, one terminal each, in this order
cd mcp-guest    && python server.py                          # MCP server, :8001/mcp
cd token-server && uvicorn main:app --host 0.0.0.0 --port 8000
cd agent        && python agent.py dev                       # registers the worker with LiveKit
cd robot-client && python client.py                          # --list-devices to pick mic/speaker
 
# Docker: server side only (robot-client needs the mic and speaker)
docker compose up -d --build                                 # mcp-guest, token-server, postgres, agent-migrate, agent
docker compose -f docker-compose.yml -f docker-compose.vertex.yml up -d --build   # REALTIME_PROVIDER=vertex
docker compose logs -f agent
```
 
- Only one worker per `AGENT_NAME` may run on a LiveKit project: stop the `agent` container before running `python agent.py dev`, or the two share the jobs.
- With `REALTIME_PROVIDER=vertex`, every compose command that recreates `agent` needs the vertex override file. Without it, sessions die after a few seconds because the Google credentials are missing.
- In `.env`, keep comments off the lines with empty values: Docker reads `KEY=   # comment` as the value.
 
## Architecture
 
```
robot-client ──POST /token (ID code)──► token-server ──dispatch(agent_name, metadata=JSON)──► LiveKit room
     │ mic/speaker over WebRTC                                                           │
     └──────────────────────────── room per conversation ─────────────── agent (LiveKit Agents worker)
                                                                            └─ MCP over HTTP ─► mcp-guest
```
 
- **robot-client/**: a thin client.
  - `activation.py`: the state machine IDLE → IDENTIFYING → CONNECTING → IN_SESSION → COOLDOWN → IDLE, driving `RobotIO` in `client.py`. Only IDLE accepts a wake or a reminder (step 9: `request_reminder`). A reminder goes IDLE → CONNECTING → IN_SESSION (announcement) → IDENTIFYING (listen window, `presence.py`).
  - `schedule.py`: timers, not polling. Fetches `GET /schedule/upcoming` (next 24 h) at startup, on every return to IDLE (`poke()`) and every `SCHEDULE_REFRESH_S` (15 min), sleeps until the earliest `remind_at`, and hands the due meeting to the controller when it is IDLE.
  - `wakeword.py`: openWakeWord `hey_jarvis` on the raw mic (`WAKEWORD_AUDIO_SOURCE=raw|apm`), 80 ms frames at 16 kHz; a wake = score ≥ `WAKEWORD_THRESHOLD` for `WAKEWORD_PATIENCE` frames. Model missing → key press. Eval: `robot-client/evals/wakeword/`.
  - `identify.py`: the identification slot. The ID code is typed (`console_keys.py`, cancellable); 2 wrong codes, Esc or the 20 s timeout → anonymous session. `IDENTIFY_MODE=voice` (step 10): prompt, a fixed `IDENTIFY_CLIP_S` recording, `POST /session/identify`. It returns the token-server grant: the client never learns or sends a `user_id`.
  - `audio_io.py` opens the mic once for the whole run: the tap feeds the wake word (IDLE) or identify, the WebRTC APM output feeds LiveKit only in a session. Reopened every 5 s if the device fails. There is no camera (removed 2026-12-09).
- **token-server/**: FastAPI `POST /token` with `{"identity", "code"}`.
  - No `code` (null) → anonymous session, `user_id` null. Otherwise it maps the ID code to a `user_id` (`user_codes.py`, file `USER_CODES_FILE` of SHA-256 → user id, reread on change; `new_user_code.py` adds a guest). A wrong code is 403; `CODE_MAX_FAILURES` wrong codes per robot within `CODE_LOCKOUT_S` give 429 (`attempts.py`, in memory, one worker).
  - Creates a fresh room per conversation and dispatches the agent with JSON metadata `{"user_id", "trigger", "meeting_id", "robot_id", "after_reminder"}`.
  - Step 9 (`schedule.py`): `GET /schedule/upcoming` and `POST /session/reminder` (409 once reminded) on the `meeting` table. `after_reminder` reaches the agent only if the meeting is that guest's.
  - Step 10 (`voiceid.py`): `POST /session/identify` (WAV body) embeds the clip with ReDimNet2 (`VOICEID_MODEL`: an .onnx path or `hub:...`), matches the `voice_profile` table (accept + margin, every decision logged) and returns a grant; unknown or any failure → anonymous. `enroll.py` enrolls team members (dev tool).
  - Robots authenticate with `x-robot-key`. `ROBOT_KEYS` stores only hashes; `new_robot_key.py` creates a key.
- **mcp-guest/**: the building-specific tools, served over MCP.
  - `search_knowledge_base`: `kb_data/*.md`. Each `## ` section is one chunk, matched ignoring Vietnamese diacritics.
  - `web_search` (Tavily), and `register_guest` / `lookup_guest` (mock registry in `mock_guests.json`).
- **agent/**: everything the AI does.
  - **`agent.py`**: `build_realtime_model()` chooses the speech-to-speech model by `REALTIME_PROVIDER`: `openai`, `azure`, `gemini` or `vertex`.
    - Audio only on every provider: the camera was removed (2026-12-09).
    - The tools on `Receptionist` are the ones that need the job context or a guest id the model must not choose: `end_conversation`, `forget_guest`, `propose_persona_change`, `confirm_persona_change`, and the meeting tools (`propose_meeting`, `confirm_meeting`, `list_my_meetings`, `cancel_meeting`; `meetings.py`).
    - `trigger == "schedule"` runs `run_announcement()` instead: the `Announcer` agent (no tools, no memory, audio input off) speaks the reminder, then the room is deleted.
    - A tool must return text: a tool returning None gets no reply, and the robot goes silent.
    - `parse_job_metadata()` reads the dispatch metadata once into `JobInfo`. Empty metadata (console mode) uses `MEMORY_USER_ID`; malformed metadata deletes the room. The model never sees these values.
    - `user_id` null = anonymous session: no memory load or write, no consent question, and the `GUEST_TOOLS` (forget, consent, persona change) are removed before the session starts.
  - **Session lifecycle**:
    - The session ends on a goodbye (`end_conversation` deletes the room), after `IDLE_TIMEOUT_S` of silence, or on an error (`delete_room_on_close`).
    - The last memory batch is flushed in a shutdown callback, after the room is gone. `SHUTDOWN_TIMEOUT_S` is derived from the backend's `flush_timeout_s`.
  - **`memory_api.py`**: the only memory interface `agent.py` uses (`load`, `enqueue`, `flush`, `set_consent`, `forget`, `aclose`); `create_memory()` returns the `memory_pg/` store.
  - **`memory_pg/`**: the Postgres memory of step 6 (`docs/step6-memory.md`).
    - Tables `personal_memory` (one active row per key, old rows `superseded`), `episodic_memory` (append-only, deleted after `MEMORY_EPISODIC_RETENTION_DAYS`=90 at worker prewarm), `memory_consent`. Schema in `agent/migrations/`, applied by `python -m memory_pg.migrate` (compose: `agent-migrate`).
    - `store.py`: turns are queued per session; a batch runs every `MEMORY_BATCH_TURNS` turns or `MEMORY_BATCH_IDLE_S`; `flush()` at shutdown does the rest. `extract.py`: one OpenRouter call per batch (`MEMORY_EXTRACT_MODEL`), then validation. `repository.py`: resolution and the write in one transaction.
    - Consent: the robot asks once per guest (`record_memory_consent`). Turns are held until a yes; a no or no answer drops them, and a no also erases what an earlier yes stored. `forget_guest` deletes immediately, consent included.
    - Event loops: each job may run on its own loop (always in `dev` on Windows). Anything holding sockets (asyncpg pool, OpenAI client) is kept per loop, and `aclose()` closes it at the end of the shutdown callback. Sockets left open when a job's loop closed made the worker exit with code 3, and a client reused from a closed loop lost a batch ("Event loop is closed").
    - Tests: `cd agent && MEMORY_TEST_PG_DSN=<throwaway db> python -m pytest` (the DB is wiped). Eval: `python evals/memory/run_eval.py --model <id> [--model <id>]` after every change to `MEMORY_EXTRACT` or `PERSONAL_KEYS`.
    - The user id always comes from job metadata, never from the model. Phone and ID numbers are removed before extraction (`text.py`).
    - If Postgres or OpenRouter is unreachable, or `MEMORY_PG_DSN` / `MEMORY_EXTRACT_MODEL` is unset, the robot works without memory.
  - **`persona.py`**: per-guest robot persona in SQLite (`PERSONA_DB`).
    - `PERSONA_FIELDS` declares the attributes with their defaults and allowed values. Only overrides are stored, as JSON, so adding a field needs no migration: one line in `PERSONA_FIELDS`, plus its use in `render_persona` in `prompts.py`.
    - A change takes two steps: propose (validate only), then confirm after the guest's yes. On confirm the agent calls `update_instructions`.
  - **`prompts.py`**: all model-facing text.
    - `build_instructions()` puts together: `INTRO`, the persona, `INSTRUCTIONS`, then the memory notes.
    - `MEMORY_EXTRACT` is the extraction prompt, and `MEMORY_CONSENT_*` tell the robot when to ask for consent.
    - The text is written for speech: short sentences, no markdown.
 
## Roadmap
 
Work in this order. Finish and test a step before starting the next; do not build ahead. Update the status here when a step is done.
 
| # | Step | Status |
|---|---|---|
| 1 | Basic voice conversation | Done |
| 2 | Receptionist persona + Vietnamese/English | Done |
| 3 | Knowledge Base tool (`search_knowledge_base`) | Done |
| 4 | Tavily web search (`web_search`) | Done |
| 5 | User identification by ID code | Done |
| 6 | Long-term memory on Postgres | Done: unit tests and eval pass, manual test on the robot passed (consent, facts, update). Mem0 and Qdrant removed. Not yet tried on the robot: two guests, Postgres down, `forget_guest` |
| 7 | Rename robot (persona memory) | Done in code: `name` is a persona field, unit tests pass (`tests/test_persona.py`). Not yet tried on the robot: rename by voice, then a second session |
| 8 | Wake word "hey jarvis" + identification slot | Done in code: unit tests pass (`robot-client/tests/`, `agent/tests/test_anonymous.py`). To do on the robot: record the eval set, run `evals/wakeword/run_eval.py`, choose the threshold and the tap point, then the manual test (`docs/step8-wakeword.md`) |
| 9 | Meeting setup + scheduled wake-up | Done in code: unit tests pass (`agent/tests/test_meetings.py`, `token-server/tests/`, `robot-client/tests/test_schedule.py`; the Postgres ones need `MEMORY_TEST_PG_DSN`). To do: apply migration `002_meeting`, the manual test in `docs/step9-schedule.md` |
| 10 | Voice ID (ReDimNet2) | Milestone 1 done in code: unit tests pass (`token-server/tests/test_voiceid.py`, `robot-client/tests/test_identify.py`). To do: apply migration `003_voice_profile`, enroll 2-3 team members, the manual test in `docs/step10-voiceid.md`. Later milestones not started |
| 11 | Camera for OpenAI/Azure | Dropped (2026-12-09): the camera was removed, the robot is audio only |
 
### Step 5: user identification by ID code
 
- After activation, the user enters an ID code. This replaces picking from `ROBOT_USERS` in `wait_for_activation()`.
- The client sends the code to token-server. **Token-server maps the code to `user_id`**; the client never sends a `user_id` it chose itself. Limit wrong attempts per robot.
- Dispatch metadata becomes JSON: `{"user_id": "...", "trigger": "wake_word" | "schedule", "meeting_id": null}`. The agent parses it once; the model never sees or sets these values.
- Decided: the code is typed on the robot (digits, 4 to 16), and token-server keeps the mapping as a JSON file of hashes. Postgres may replace the file in step 6.
 
### Step 6: long-term memory on Postgres
 
Decision: a self-built memory on Postgres replaces Mem0 + Qdrant. Start from branch `backup/memory-postgres-20261203`, not from scratch.
 
```
Start session → load memory → build instruction → Voice agent → tools
                    ↑                                   │ transcript event
   Postgres (personal, episodic) ← store ← resolution + validation ← extraction ← transcript queue (batches)
```
 
- Put it behind one interface so `agent.py` does not know the backend: `load(user_id)`, `enqueue(turn)`, `flush()`, `forget(user_id)`.
- Two memory types:
  - *personal*: stable facts about the guest (name, company, preferences). Load all of them.
  - *episodic*: things that happened (visits, meetings booked, requests). Load only the recent ones.
- Read path: `load()` at session start, no model call, results go into `build_instructions()`.
- Write path: transcript turns go into a queue. Extraction runs **in batches during the session**, not only at shutdown. Shutdown only flushes what is left, so a crash loses at most one batch.
- Resolution + validation: compare with stored memories, then add / update / ignore. A newer fact replaces an older one. Keep removing phone and ID numbers before extraction.
- Keep these rules from the Mem0 version:
  - The user id comes from job metadata, never from the model.
  - If Postgres or the LLM is unreachable, the robot works without memory.
  - Memory written during a session takes effect from the next session.
  - `SHUTDOWN_TIMEOUT_S` must outlast the final flush.
- Add an eval in `agent/evals/`: sample conversations plus the memories expected from them. Run it after every change to the extraction prompt.
- Decided (2026-12-03): follow `docs/step6-memory.md`; from the backup branch only the infrastructure was reused (pool, migrations, redaction, compose). The robot asks each guest once for consent before anything is stored. Episodic rows are deleted after 90 days. The extraction model is `openai/gpt-6-luna`, chosen by the user from the eval results. After the manual test, Mem0, Qdrant and the `MEMORY_BACKEND` flag were removed; old Mem0 memories (test data) were not migrated.
 
### Step 7: rename robot

Design and how-to: `docs/step7-rename.md`.
 
- Check that the robot name is a field in `PERSONA_FIELDS` and that a confirmed change takes effect in the same session through `update_instructions`.
- Checked (2026-12-04): both hold, covered by `agent/tests/test_persona.py`. Persona values are collapsed to one line (`persona.normalize`), so a name cannot add lines to the system prompt.
- Robot test (2026-12-04): a renamed "Dyno" was said "Đai-nô" in the session but "đi-nô" in the next one: once the guest's audio is gone, the voice model reads the spelling the Vietnamese way. Fix: field `name_pronunciation`, passed as `pronunciation` with a new name, saved with it in one confirm, and cleared when the name changes without one.
 
### Step 8: wake word

Design and how-to: `docs/step8-wakeword.md`.

- Runs on robot-client. Listen only while idle, so the robot never wakes itself while speaking.
- Decided (2026-12-05): pre-trained `hey_jarvis` (no custom "Hey Dyno" model yet); the ID code is typed; the robot is a laptop, so feedback is sound only; the detector gets the raw mic by default, and the eval decides raw vs. APM.
 
### Step 9: meeting setup + scheduled wake-up

Design and how-to: `docs/step9-schedule.md`. It supersedes the first bullet below: the tools live on `Receptionist` (`agent/meetings.py`), not in mcp-guest, because the meeting belongs to the metadata `user_id`.
 
- mcp-guest: tools `create_meeting`, `list_meetings`, `cancel_meeting`, writing to a `Schedule` table in Postgres. Store times with a time zone (Asia/Ho_Chi_Minh).
- The scheduler runs on robot-client, but the client never reads the database. It fetches a token-server endpoint (`GET /schedule/upcoming`, authenticated with `x-robot-key`).
- Changed (2026-12-09): the 30 s poll of `GET /schedule/due` was replaced by timers on the robot (`docs/step9-schedule.md`, Client).
- A reminder fires **60 minutes** before the meeting. Each meeting has a status `pending` → `reminded`, so a reminder fires once.
- The client keeps a state: `idle` or `in_session`. If a reminder comes due during a session, it waits until the room closes, then starts the reminder session.
- The reminder session is dispatched with `trigger: "schedule"` and the `meeting_id`. The agent speaks first and announces the meeting.
- Out of scope: if nobody is near the robot, the reminder is missed. No retry, no delivery confirmation.
- Built (2026-12-05): the reminder session is an announcement with `user_id` null and no audio input; whoever answers within the listen window is identified and gets a normal session. Table `meeting` (`agent/migrations/002_meeting.sql`) adds `guest_name` (the reminder says it). Token-server reads the same Postgres (`MEMORY_PG_DSN`); unset, reminders are off. `forget_guest` deletes all the guest's meetings.
 
### Step 10: Voice ID (ReDimNet2)

Design and how-to: `docs/step10-voiceid.md`.

- Built (2026-12-05), Milestone 1 only: ReDimNet2 B6 as ONNX (`soniqo/ReDimNet2-B6-ONNX-FP32`, onnxruntime, no torch) in `token-server/models/` (git-ignored); temporary thresholds 0.5 / 0.1 until the eval; `forget_guest` also deletes the voice profile.

- Needs enrollment: a few voice samples per guest, stored as embeddings by `user_id`.
- It produces the same `user_id` as step 5, so memory code does not change. When confidence is low, fall back to the ID code.
 
### Step 11: camera for OpenAI/Azure
 
- Dropped (2026-12-09): the user removed the camera (`camera.py`, video input, the `VISION` prompt, `opencv-python`). Earlier plan: a `look_at_camera` tool sending the latest frame as one image.
 
### Engineering
 
- Add unit tests for PII removal and the code → `user_id` mapping in token-server (`persona.py` has them). Add ruff.
- Log latency: end of user speech → start of robot reply, and memory load time at session start.
 
## Notes
 
- The README describes an "Expansion hooks" table (wake word, FaceID) and lists what was verified. Read it before changing the audio path.
- Branch `backup/memory-postgres-20261203` and the `git stash` hold an earlier Postgres memory design (name-based identification, `customers` table, in-session `save_fact` tools). Step 6 did not adopt it; keep it only for reference. `agent/evals/out/` is eval output from that design.
 