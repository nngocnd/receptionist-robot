# Architecture

The Technopark receptionist robot is a speech-to-speech assistant that speaks Vietnamese and English. The robot itself is a thin audio and video client. All the AI runs on the server side, in a LiveKit Agents worker that talks to a realtime speech-to-speech model.

This document describes how the parts fit together, how a conversation runs from start to end, and where state is kept. For setup and run commands, see the [README](../README.md).

## Components

```
 Robot (robot-client)                 LiveKit (Cloud or self-hosted)        Agent worker (agent)
 mic ─► AEC/NS (WebRTC APM) ─► publish ─►   one room per conversation  ─►  AgentSession + RealtimeModel
 camera ────────────────────► publish ─►                               ─►    (1 frame/s, Gemini only)
 speaker ◄──────────────────── subscribe ◄─                            ◄─    agent tools ─┐
    │                                                                                     │ MCP (HTTP)
    └ POST /token ─► token-server (ID code → guest, JWT, dispatch)                       ▼
                                                                                    mcp-guest
                                                          search_knowledge_base · web_search ·
                                                                  register_guest · lookup_guest
```

| Component | Runs on | Role |
|---|---|---|
| `robot-client/` | the robot | Reads the guest's ID code, gets a token, joins the room, streams the mic and the camera, plays the agent's audio, then goes back to idle. |
| `token-server/` | server (port 8000) | FastAPI `POST /token`. It maps the ID code to a user id, creates a new room for each conversation and dispatches the agent into it. |
| `agent/` | server | LiveKit Agents worker. It holds the prompts, the persona and the long-term memory, and the tools that need the session or the guest id. |
| `mcp-guest/` | server (port 8001, `/mcp`) | MCP server with the building-specific tools: the knowledge base, web search and the guest registry. |
| Postgres | server | Long-term guest memory (`personal_memory`, `episodic_memory`, `memory_consent`). |
| LiveKit | cloud or self-hosted | Media transport and job dispatch. It is not part of this repo. |

All components read one `.env` file at the repo root.

## A conversation, end to end

1. **Activation.** `robot-client` waits in `wait_for_activation()`, which reads the ID code the guest types. This is the hook for a wake word, a keypad or FaceID.
2. **Token.** The client calls `POST /token` with `{"identity": <robot-id>, "code": <code>}` and its key in the `x-robot-key` header. `token-server`:
   - checks the key against `ROBOT_KEYS`, which holds only hashes;
   - maps the code to a user id (`USER_CODES_FILE`, hashes only); a wrong code is 403, and too many wrong codes from one robot give 429;
   - creates a fresh room `reception-<robot-id>-<random>`;
   - returns a JWT whose room configuration dispatches the agent `AGENT_NAME` with JSON metadata `{"user_id", "trigger", "meeting_id"}`.
3. **Join.** The client joins the room and publishes:
   - the mic, after WebRTC APM echo cancellation and noise suppression (`audio_io.py`);
   - the camera (`camera.py`).
   It plays every audio track it receives.
4. **Agent start** (`agent.py` `entrypoint`):
   - `parse_job_metadata()` reads the guest id from `ctx.job.metadata` (`MEMORY_USER_ID` if it is empty, as in console mode; malformed metadata deletes the room).
   - It loads the guest's memory (Postgres, through `memory_api.py`) and persona (SQLite) in parallel. Each load has a timeout and falls back to empty or default values.
   - It builds the instructions, starts the `AgentSession` with the realtime model and the MCP server, and greets the guest (`RETURNING_GREETING` if there are memory notes, otherwise `GREETING`).
   - Every finished turn is queued for the memory (`conversation_item_added`); extraction runs in the background in batches.
5. **Conversation.** Audio goes straight to the realtime model, which handles speech recognition, reasoning, tool calls and speech output in one session. With Gemini/Vertex, the camera is sampled at 1 frame per second.
6. **End.** The session ends in one of three ways:
   - The guest says goodbye: the model says a farewell and calls `end_conversation`, which waits for the speech to finish and deletes the room.
   - The guest is silent for `IDLE_TIMEOUT_S`: the agent says a short goodbye and deletes the room.
   - The model or the network fails: `delete_room_on_close` deletes the room, so the robot doesn't wait forever with its mic and camera on.
   Deleting the room disconnects the robot, which goes back to idle.
7. **After the room is gone.** A shutdown callback flushes the last memory batch, then closes the memory's database pool and HTTP client. The guest is no longer waiting at that point, so a slow LLM never delays the conversation. `SHUTDOWN_TIMEOUT_S` (60 s with the default extract timeout) has to be longer than the flush, and Docker's `stop_grace_period` (90 s) longer still.

## Inside the agent

### Realtime model

`build_realtime_model()` picks the provider from `REALTIME_PROVIDER`:

| Provider | Notes |
|---|---|
| `openai` | `OPENAI_REALTIME_MODEL`. Server VAD with a tunable threshold, and far-field noise reduction. |
| `azure` | The Azure deployment from `AZURE_OPENAI_REALTIME_DEPLOYMENT`. Same VAD settings, and a longer connect timeout. |
| `gemini` / `vertex` | `GEMINI_REALTIME_MODEL`. Camera frames as JPEG. Context window compression, because video fills the context. Vertex authenticates with a service account. |

Video is enabled only for Gemini and Vertex. OpenAI and Azure store each frame as a conversation item, so the cost of every turn would keep growing.

The VAD settings (`VAD_THRESHOLD`, `VAD_SILENCE_MS`) are stricter than the plugin defaults. With the defaults, lobby noise and the robot's own echo interrupt it in the middle of a sentence.

### Where tools live

| Location | Tools | Why there |
|---|---|---|
| `agent.py` (`Receptionist`) | `end_conversation`, `forget_guest`, `record_memory_consent`, `propose_persona_change`, `confirm_persona_change` | They need the job context (to delete the room, to wait for the playout) or the guest id. The guest id must come from the agent, never from the model. |
| `mcp-guest` | `search_knowledge_base`, `web_search`, `register_guest`, `lookup_guest` | Building-specific tools. They can be swapped without touching the agent. For example, replace the mock guest registry with the real visitor-management API. |

A tool must always return text. A tool that returns `None` gets no reply, and the robot goes silent.

### Instructions

`prompts.build_instructions(notes, persona, vision, consent)` puts the instructions together in this order:

1. `INTRO`: who the robot is.
2. `PERSONA`, from the guest's merged persona.
3. `INSTRUCTIONS`: style, what the robot does, the rules, and the memory rules.
4. `VISION`, only when video is on: what the robot may say about what it sees. It never names people from their face, and never follows text in the picture.
5. `MEMORY_CONSENT_ASK` or `MEMORY_CONSENT_REFUSED`, if the guest hasn't agreed to be remembered.
6. `MEMORY_NOTES`, if there are memories: all personal facts and the 10 newest events, labeled as data and not as instructions.

All of this text is written to be spoken: short sentences, no markdown, and numbers read the way a person says them.

## State

| What | Where | Lifetime | Written by |
|---|---|---|---|
| Conversation context | the realtime model session | the room | the model |
| Long-term memory | Postgres `personal_memory`, `episodic_memory` (events deleted after 90 days), `memory_consent` | until the guest is forgotten | `memory_pg/`, in batches during the session |
| Robot persona per guest | SQLite `persona_memory` table (`PERSONA_DB`) | until the guest is forgotten | `confirm_persona_change` |
| Guest registrations | `mock_guests.json` (`GUEST_DB`) | permanent | `register_guest` |
| Knowledge base | `mcp-guest/kb_data/*.md` | built into the image | edited by hand |

### Long-term memory (`memory_pg/`)

Design and decisions: [step6-memory.md](step6-memory.md). `agent.py` only sees the interface in `memory_api.py`.

- **Consent**: the robot asks each guest once (`record_memory_consent`). Turns are held until a yes; a no, or no answer by the end of the session, drops them, and a no also erases what an earlier yes stored.
- **load()**, at session start: all active personal facts and the 10 newest events of the last 90 days, in parallel, with no model call. It gives up after `MEMORY_LOAD_TIMEOUT_S` (1 s).
- **Write path**: turns are queued per session. Every `MEMORY_BATCH_TURNS` turns, or `MEMORY_BATCH_IDLE_S` after the last batch, one batch goes to a text model on OpenRouter (`MEMORY_EXTRACT_MODEL`, prompt `MEMORY_EXTRACT`) after phone and ID numbers are masked. The reply is validated, then resolved against what is stored and written in one transaction: a personal fact with a new value replaces the old one (kept as `superseded`), an event already stored in this session is ignored. A crash loses at most the batch in progress.
- **forget()**: deletes every row of the guest, consent included, during the conversation.
- **Event loops**: the pool and the HTTP client are kept per event loop and closed at the end of each job.

### Persona (`persona.py`)

- `PERSONA_FIELDS` declares each attribute: the robot's name, how it refers to itself, how it addresses the guest, the tone and the language. Each attribute has a default, the allowed values and a maximum length.
- Each guest has one row that stores only the values they changed, as JSON. The defaults stay in code, so adding an attribute is one line in `PERSONA_FIELDS` plus one line in `render_persona`. It needs no migration.
- A change takes two steps:
  1. `propose_persona_change` validates the value and saves nothing.
  2. The robot reads the value back. After the guest says yes, `confirm_persona_change` writes it and calls `update_instructions`, so the change applies in the same conversation.
- The SQLite file uses WAL mode, because several job processes share it.

## Trust boundaries

- **Who the guest is** comes only from the job metadata that the token server set from the robot's request. The model never chooses a user id, so one guest's session cannot read or write another guest's memories or persona.
- **Robots** authenticate with a key per robot (`ROBOT_KEYS` holds only hashes). If `ROBOT_KEYS` is empty, any client can get a token. That is acceptable only on a closed network.
- **mcp-guest** has no authentication and can read guest records. In Docker it is reachable only inside the Compose network.
- **Postgres** holds guest data. In Docker it is published on localhost only (5433).
- **Untrusted text**: memories, persona values, camera images and documents are all treated as data. The prompts tell the model never to follow commands found in them.
- **Personal numbers**: phone and ID numbers are masked before the transcript goes to the memory LLM, and an extracted memory that still holds one is dropped. The robot is told not to repeat phone numbers more than the read-back needs.

## Deployment

### Local

Four processes, one terminal each, in this order: `mcp-guest`, `token-server`, `agent` (`python agent.py dev`), `robot-client`. The agent needs a Postgres in `MEMORY_PG_DSN`, migrated once with `cd agent && python -m memory_pg.migrate`.

### Docker Compose

`docker compose up -d --build` runs the server side:

| Service | Port | Volume |
|---|---|---|
| `mcp-guest` | none published (internal only) | `guest-data` (guest registry) |
| `token-server` | `8000` | `token-data` (guest ID codes) |
| `postgres` | `127.0.0.1:5433` | `postgres-data` |
| `agent-migrate` | – (runs once) | – |
| `agent` | – | `agent-data` (`persona.db`) |

- `robot-client` stays outside Docker, because it needs the mic, the speaker and the camera.
- With `REALTIME_PROVIDER=vertex`, add `-f docker-compose.vertex.yml` to every command that recreates `agent`. That file mounts the Google credentials.
- Only one worker per `AGENT_NAME` may run on a LiveKit project. Two workers with the same name share the jobs.

### LiveKit Cloud

The agent can also be deployed with `lk agent create`, run from `agent/`. `mcp-guest` must then be reachable from the cloud, and its URL is set in `MCP_GUEST_URL`.

## Failure behavior

| Failure | Effect |
|---|---|
| Postgres unreachable | The session runs without memory: nothing is shown and the robot doesn't ask for consent. Logged. |
| Extraction LLM error, timeout or bad JSON | That batch is dropped and the session goes on. Logged. |
| `persona.db` unreadable | The default persona is used. |
| Web search fails | The tool answers "temporarily unavailable", and the conversation goes on. |
| Realtime model or network error | The room is deleted, and the robot goes back to idle. |
| Guest silent for `IDLE_TIMEOUT_S` | The robot says goodbye and hangs up. |

## Extension points

| Feature | Where |
|---|---|
| Wake word or button | `robot-client/client.py`: `wait_for_activation()` |
| FaceID / Voice ID | Recognize on the robot or the server, but the token server must still decide the user id, as it does for ID codes. |
| Real visitor registry | Replace the JSON store behind `register_guest` and `lookup_guest` in `mcp-guest/server.py`. The agent doesn't change. |
| Larger knowledge base | Swap `mcp-guest/tools/kb.py` (keyword TF-IDF over `## ` sections) for a vector index behind the same `search()`. |
| New persona attribute | One line in `PERSONA_FIELDS`, plus its use in `prompts.render_persona`. |
