# Technopark Receptionist Robot (MVP)

A speech-to-speech receptionist that speaks Vietnamese and English. The robot runs a thin audio and video client. All the AI runs in a LiveKit Agents worker that uses a realtime model (OpenAI Realtime by default, or Gemini Live, which can also see through the robot's camera).

```
 Robot (robot-client)                LiveKit (Cloud/self-host)        Agent worker (agent)
 mic ─► AEC/NS (WebRTC APM) ─► publish ─►  room per session  ─► AgentSession + RealtimeModel
 camera ────────────────────► publish ─►                     ─►   (1 frame/s, Gemini only)
 speaker ◄──────────────────── subscribe ◄─                  ◄─   tools:
    │                                                              ├ end_conversation
    └ POST /token ─► token-server (ID code → guest, JWT, dispatch)  └ MCP ─► mcp-guest
                                                                       ├ search_knowledge_base → kb_data/*.md
                                                                       ├ web_search → Tavily
                                                                       └ register_guest, lookup_guest
```

| Folder | What it is |
|---|---|
| `robot-client/` | Runs on the robot. The guest types their ID code, it joins a room, streams the mic (with echo cancellation and noise suppression) and the camera, and plays the agent's audio. It goes back to idle when the room closes. |
| `agent/` | LiveKit Agents worker. Holds the persona and VI/EN rules (`prompts.py`) and the goodbye and idle hang-up. It gets every other tool from the MCP server. |
| `mcp-guest/` | MCP server (streamable HTTP, `:8001/mcp`) with the KB retriever, web search, and a mock guest registry stored in `mock_guests.json`. |
| `token-server/` | FastAPI `POST /token`. It maps the guest's ID code to their user id, creates a fresh room for each conversation and dispatches the agent `technopark-receptionist` into it. |

**Session memory.** The realtime model's chat context lasts as long as the room. The session ends when the guest says goodbye (the model calls `end_conversation`), after `IDLE_TIMEOUT_S` of silence, or when the session fails on a model or network error. At that point the room is deleted, the chat context goes with it, and the robot returns to idle.

**Long-term memory (per person, Postgres).** Design in `docs/step6-memory.md`. The robot asks each guest once whether it may remember them, and stores nothing before a yes. During the conversation, the transcript is extracted in batches (every `MEMORY_BATCH_TURNS` turns or `MEMORY_BATCH_IDLE_S` seconds) by a cheap text model on OpenRouter (`MEMORY_EXTRACT_MODEL`), after phone and ID numbers are removed. Stable facts (name, company, role, preferences, ...) go to `personal_memory`, where a newer value replaces the older one; events go to `episodic_memory` and are deleted after 90 days. At session start the agent loads all facts and the 10 newest events, with no model call. Setup: set `MEMORY_PG_DSN`, `OPENROUTER_API_KEY` and `MEMORY_EXTRACT_MODEL`, then run `cd agent && python -m memory_pg.migrate` (Docker runs it as `agent-migrate`; set `POSTGRES_PASSWORD`). If Postgres or OpenRouter is down, the robot works without memory. Tests: `cd agent && MEMORY_TEST_PG_DSN=<a throwaway database, it is wiped> python -m pytest`. Extraction eval: `python evals/memory/run_eval.py --model <openrouter id>`.

**Robot persona (per person).** A guest can change how the robot is with them: its name ("từ giờ mày tên Béo Ú"), how it refers to itself and to the guest, its tone, and its language. The attributes, their defaults and their allowed values are declared in `PERSONA_FIELDS` in `agent/persona.py`; adding one is one line there, plus a line in `render_persona` in `prompts.py` that says how to use it. A change takes two steps: the model calls `propose_persona_change`, which validates the value but saves nothing, reads it back to the guest, and calls `confirm_persona_change` after a yes. The value is then written to SQLite and the session's instructions are updated at once. Each person has one row holding only what they changed, as JSON; the defaults stay in code, so a new attribute needs no migration. Only that guest sees the change; everyone else still talks to Techie. `forget_guest` also erases the persona. The file is `PERSONA_DB` (`agent/persona.db` by default, `/data/persona.db` in the `agent-data` volume under Docker). If the file can't be read, the robot uses the defaults.

**Camera context.** During a conversation the robot publishes its camera to the room, and the agent passes 1 frame per second to the model. The guest can show a badge or a paper and ask about it. The camera is on only during a conversation, and a missing camera leaves the robot working with audio only. Frames go to Google but are not saved by this project or put in memory. This needs `REALTIME_PROVIDER=gemini` or `vertex`. OpenAI and Azure stay audio-only, because they keep every frame as a conversation item and each turn would cost more than the last. The rules for what the robot may say about what it sees, such as never naming people by their face, are in `VISION` in `prompts.py`.

## Setup

```bash
python -m venv .venv && .venv/Scripts/activate      # Linux/robot: source .venv/bin/activate
pip install -r agent/requirements.txt -r mcp-guest/requirements.txt -r token-server/requirements.txt -r robot-client/requirements.txt
cp .env.example .env   # fill in LIVEKIT_*, OPENAI_API_KEY (or GOOGLE_API_KEY), TAVILY_API_KEY
```

All components read the single `.env` in the project root.

**Guest ID codes.** Give each guest a code with `python token-server/new_user_code.py guest-1` (random 8 digits, or pass your own as a second argument). The code is printed once; only its SHA-256 is saved, in `token-server/user_codes.json` (`USER_CODES_FILE`), which is not committed. The token server rereads the file when it changes. To revoke a code, delete its line. After `CODE_MAX_FAILURES` wrong codes (default 5) within `CODE_LOCKOUT_S` (default 300 s), that robot is refused until the window passes. Under Docker the file lives in the `token-data` volume: `docker compose exec token-server python new_user_code.py guest-1`.

## Run (4 terminals)

```bash
cd mcp-guest    && python server.py                       # :8001/mcp
cd token-server && uvicorn main:app --host 0.0.0.0 --port 8000
cd agent        && python agent.py dev                    # registers worker with LiveKit
cd robot-client && python client.py                       # on the robot; --list-devices to pick mic/speaker
```

## Run with Docker

Docker Compose runs the server side: `mcp-guest`, `token-server`, `postgres` (guest memory, on localhost:5433), `agent-migrate` (applies the schema, then exits) and `agent`. `.env` needs `POSTGRES_PASSWORD`. `robot-client` stays outside Docker because it needs the mic, speaker and camera, so run it as above. LiveKit is not included.

```bash
docker compose up -d --build     # add -f docker-compose.yml -f docker-compose.vertex.yml when REALTIME_PROVIDER=vertex
docker compose ps                # mcp-guest and agent should become healthy
docker compose logs -f agent
```

- **`.env`:** Compose reads the same file. Keep comments off the lines of empty values: `OPENAI_API_KEY=   # comment` makes the comment the value in Docker. `LIVEKIT_URL` must be reachable from the containers and from the robot, so `localhost` won't work.
- **One worker at a time:** stop any `python agent.py dev` first. Workers on the same LiveKit project with the same `AGENT_NAME` share the jobs.
- **Logs:** the container runs `agent.py start`, which logs JSON at INFO. Set `LIVEKIT_LOG_LEVEL=DEBUG` to see lines such as `executing tool`.
- **Memories:** they live in the `postgres-data` volume; `docker compose down -v` deletes them. Schema changes go in `agent/migrations/` and are applied by `agent-migrate` at the next `up`.
- **Guest records:** they live in the `guest-data` volume, not `mcp-guest/mock_guests.json`. The volume starts empty and `docker compose down -v` deletes it.
- **Knowledge base:** `kb_data/` is built into the image, so run `docker compose up -d --build` after changing it.
- **Vertex:** with `REALTIME_PROVIDER=vertex`, any `docker compose` command that recreates `agent` needs `-f docker-compose.yml -f docker-compose.vertex.yml`. Without it the agent loses its Google credentials and every session ends a few seconds after it starts.
- **Network:** port 8000 is published for robots. Postgres is published on localhost:5433 only, so `python agent.py dev` can use it. Set `ROBOT_KEYS` when other machines can reach it: each robot gets its own key from `python token-server/new_robot_key.py <robot-id>`, puts it in `ROBOT_KEY`, and the server keeps only its hash. To revoke a robot, remove its entry and run `docker compose up -d token-server`. `mcp-guest` is only reachable inside the Compose network.

To deploy the agent to LiveKit Cloud, run `lk agent create` from `agent/`, then set the secrets with `lk agent update-secrets`. The MCP server must be reachable from the cloud: deploy it somewhere, give it `TAVILY_API_KEY`, and set `MCP_GUEST_URL` on the agent.

## Configuration notes

- **Model:** set `REALTIME_PROVIDER=openai|azure|gemini|vertex`. Test them with Vietnamese accents before you commit to one.
- **Vertex AI (Gemini with a service account):** set `REALTIME_PROVIDER=vertex` and `GOOGLE_APPLICATION_CREDENTIALS` to the absolute path of the key file. The project comes from the key. Keep the key out of git. The Live models were not found in `asia-southeast1`, so keep the default `us-central1`.
- **Camera:** `CAMERA_DEVICE` takes an index, a path or a stream URL, and an empty value turns the camera off. Raise `CAMERA_WIDTH` and `CAMERA_HEIGHT` if the model can't read small text. A "Robot camera" window shows the picture during a conversation; closing it doesn't stop the camera. Set `CAMERA_PREVIEW=0` on a robot without a screen.
- **Knowledge base:** `mcp-guest/kb_data/*.md` currently holds **sample data**, so replace it. Each `## ` section is one chunk. Matching ignores Vietnamese diacritics. When the KB grows past a few dozen pages, swap `mcp-guest/tools/kb.py` for a vector index.
- **Echo:** if the robot interrupts itself, tune `AEC_STREAM_DELAY_MS` (the speaker-to-mic latency, usually 30–150 ms) or use a mic array with hardware AEC.
- **Activation (step 8, `docs/step8-wakeword.md`):** the robot listens for "hey jarvis" (openWakeWord), then asks for the ID code in the terminal (Esc or 20 s without a code = anonymous session, no memory). Download the model once with `python client.py --download-model`; if it is missing the client falls back to pressing Enter (`ACTIVATION_MODE=key` does that on purpose). The states are in `activation.py`, the identification slot in `identify.py`: it returns the token server's grant, never a user id. On Linux, `pip install openwakeword` wants `tflite-runtime`, which has no wheel for recent Pythons: install it with `--no-deps` plus `onnxruntime scipy scikit-learn tqdm requests`. Client tests: `cd robot-client && python -m pytest`.

## Expansion hooks

| Feature | Where |
|---|---|
| Wake word | `robot-client/wakeword.py` (openWakeWord, `WAKEWORD_MODEL` takes a custom `.onnx`) |
| Voice ID | `robot-client/identify.py`: add an identifier to `IDENTIFIERS` (`IDENTIFY_MODE=voice`, step 10) |
| FaceID | Recognize faces on the robot, then send the identity as participant attributes or metadata before joining |
| FaceID memory | Recognize on the robot or the server, but the token server must still decide the user id (as it does for ID codes) |

## What was verified

Verified on Windows with Python 3.12: the KB search (VI and EN), registering and looking up guests through LiveKit's own MCP client against `mcp-guest`, minting tokens with agent dispatch, the WebRTC APM, and the full-duplex audio stream. A live voice conversation still needs real LiveKit, OpenAI or Google, and Tavily keys.

Camera, verified on Vertex AI (`gemini-3.8-live`, `us-central1`) through real LiveKit: synthetic frames sent through `Camera` and `publish_camera`, with typed questions in Vietnamese and English that the agent answered correctly from the picture. A scripted guest then held full spoken conversations the same way, with Vietnamese and English speech on the mic track and the picture changing during the questions: the agent read each item, refused a command written on a paper, and hung up after the goodbye. A simulated session error sent the room down in about a second. A real webcam was tested locally only. A conversation with a real microphone and speaker, including echo behavior on Gemini, has not been tested.
