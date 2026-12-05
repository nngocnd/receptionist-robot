# Step 8: Wake word + identification slot

Status: implemented (2026-12-05), unit tests pass. Still to do on the robot: the eval, then the manual test. Numbers marked *(proposed)* are starting values until the eval.

Code: `robot-client/activation.py` (states), `wakeword.py` (detector), `identify.py` (slot), `console_keys.py` (cancellable typed input), `sounds.py`, `client.py` (`RobotIO`); `token-server/main.py` (anonymous tokens); `agent/agent.py` + `prompts.py` (anonymous sessions). Tests: `robot-client/tests/`, `agent/tests/test_anonymous.py`.

## Goal

The robot sits idle until someone says **"hey jarvis"**, identifies the guest, and starts a session. After this step the robot runs fully hands-free, with the ID code (step 5) as the way to identify a guest. Voice ID (step 10) later replaces the inside of the identification slot without changing anything else.

## Flow

```
mic always on (robot-client)
  → openWakeWord detects "hey jarvis"
  → identify() → user_id or None          (step 8: ID code; step 10: Voice ID)
  → token-server dispatches with user_id in metadata (null = anonymous)
  → agent: user_id → load memory; null → memory off
```

## Scope

In scope:
- Wake word with the **pre-trained openWakeWord model `hey_jarvis`**. No custom training.
- The client state machine, shared with step 9.
- The `identify()` slot, implemented with the ID code.
- **Anonymous sessions** (`user_id` null): step 10 needs them for unknown voices.

Out of scope:
- Voice ID (step 10).
- A custom "Hey Dyno" model. The wake word stays "hey jarvis" even though the persona is called Dyno; revisit later.
- Saying the wake word during a session.
- Several people speaking at once.

## Audio path

- `audio_io.py` owns the mic and opens it once (48 kHz, 10 ms blocks). It splits the raw mic stream: the tap (wake word or identify) and the APM → LiveKit. The detector thread resamples to 16 kHz mono int16 and scores 80 ms frames (1280 samples).
- IDLE: frames go to openWakeWord.
- IDENTIFYING: frames go to `identify()`'s recorder (memory only, dropped when it ends; used by step 10).
- IN_SESSION: frames go through the APM to LiveKit.
- Tap point: `WAKEWORD_AUDIO_SOURCE=raw|apm`, default **raw** (decided 2026-12-05, to be confirmed by the eval). The detector only runs in IDLE, when the robot is silent, so echo cancellation adds little (COOLDOWN covers the robot's last sentence), while noise suppression and AGC can distort the keyword and lower openWakeWord's scores.
- openWakeWord's own Speex noise suppression (`WAKEWORD_SPEEX_NS`, Linux only) and VAD (`WAKEWORD_VAD_THRESHOLD`) stay off, in case the lobby turns out too noisy.
- Audio heard while idle is not stored and not sent anywhere, except with the debug flag below.

## Identification slot

```python
async def identify(ctx: IdentifyContext) -> Grant | None:
    """Return the token server's grant for the identified guest, or None for an anonymous session."""
```

- Changed from the draft (`-> user_id`): the client never learns a `user_id` (step 5), so `identify()` returns the token server's answer for that guest (`{"url", "token", "room"}`). Getting it has no side effect: the room and the agent dispatch only exist once the robot joins. CONNECTING then only fetches a token for an anonymous session.
- Lives in robot-client, called in the IDENTIFYING state. `IdentifyContext` gives it the sound player, the mic recorder and `fetch_token`, so step 10 can record a clip without changing the state machine. Identifiers are registered in `identify.IDENTIFIERS`.
- **Step 8 implementation: ID code, typed** (decided 2026-12-05). Play the prompt `sounds/ask_code.wav` (Vietnamese + English, to be recorded; until then a chime and a terminal prompt); read the digits from the keyboard, hidden; send them to token-server, which maps them to `user_id` (step 5). Esc / empty Enter, a wrong code after `IDENTIFY_CODE_TRIES`=2 *(proposed)* tries, or a locked robot (429) → `None`. A malformed code (not 4 to 16 digits) uses a try but is not sent.
- The client never sends a `user_id` it chose. Token-server always does the mapping.

## Anonymous sessions

- The robot asks token-server for a token with `"code": null`. Token-server never turns a wrong code into an anonymous session: the robot decides that.
- Dispatch metadata: `{"user_id": null, "trigger": "wake_word", "meeting_id": null}`.
- Agent: no `load()`, no queueing, no consent question, `forget_guest` and persona changes unavailable (nothing to attach them to). The four `GUEST_TOOLS` are removed before the session starts, and each also refuses by itself. The prompt drops the memory and persona-change rules and tells the robot the guest is unidentified.
- The robot still answers KB and web-search questions normally.

## Client state machine

```
IDLE ──"hey jarvis"──► IDENTIFYING ──identify() done──► CONNECTING ──room joined──► IN_SESSION
  ▲                        │ timeout                        ▲                           │ room closed
  │                        ▼                                │ reminder due (step 9)     ▼
  └─────────────────── COOLDOWN ◄────────────────────────── │ ◄────────────────────── COOLDOWN
```

| State | Mic goes to | What happens |
|---|---|---|
| IDLE | wake word | Only state where a wake counts |
| IDENTIFYING | `identify()` | Wake sound, then `identify()`. Timeout 20 s *(proposed)* → COOLDOWN |
| CONNECTING | nothing | Fetch token, join the room |
| IN_SESSION | LiveKit | Conversation |
| COOLDOWN | nothing | Wait until the speaker is quiet, then 1.5 s *(proposed)*, then `reset()` the detector, back to IDLE |

- A reminder (step 9) starts from IDLE only and skips IDENTIFYING: the meeting gives the `user_id`. Hook: `Controller.request_reminder(fetch_grant)`, which returns False outside IDLE.
- Every state change is logged with a timestamp.

## Detection rule

A wake counts when the `hey_jarvis` score is ≥ `WAKEWORD_THRESHOLD` for `WAKEWORD_PATIENCE` consecutive frames. Both are tuned with the eval.

## Feedback

- On wake: a short sound within 300 ms *(proposed)*.
- On identify timeout: a short "going back to sleep" sound.
- On a wrong code: a short double tone; on a token-server error: a low tone.
- The robot is a laptop (decided 2026-12-05): no light or screen, sounds and terminal only. Any `sounds/<name>.wav` replaces the built-in tone.

## Configuration

```
ACTIVATION_MODE=wakeword
WAKEWORD_MODEL=hey_jarvis
WAKEWORD_THRESHOLD=0.5
WAKEWORD_PATIENCE=2
WAKEWORD_COOLDOWN_S=1.5
WAKEWORD_AUDIO_SOURCE=raw
WAKEWORD_SPEEX_NS=false
WAKEWORD_VAD_THRESHOLD=0
IDENTIFY_MODE=code
IDENTIFY_TIMEOUT_S=20
IDENTIFY_CODE_TRIES=2
WAKEWORD_DEBUG_SAVE=false
```

- The model is not downloaded at start (so a missing file really falls back): `python client.py --download-model` once. `WAKEWORD_MODEL` also takes the path of an `.onnx` file (a custom model later).
- On Linux, `openwakeword` requires `tflite-runtime`, which has no wheel for recent Pythons; the client only uses ONNX, so install it with `pip install --no-deps openwakeword` plus `onnxruntime scipy scikit-learn tqdm requests`.

- `ACTIVATION_MODE=key` keeps the key press for development.
- `IDENTIFY_MODE`: `code` now; `voice` in step 10; `none` = always anonymous (for testing).
- `WAKEWORD_DEBUG_SAVE=true` saves the 3 s of 16 kHz audio before each detection to `robot-client/wakeword_debug/` (git-ignored), locally, for tuning only.

## Failure handling

| Failure | Behavior |
|---|---|
| Wake word model fails to load | log, fall back to `ACTIVATION_MODE=key` |
| Mic disconnected | log, reopen every 5 s *(proposed)* (`RobotIO.keep_mic_open`) |
| `identify()` raises | log, continue as anonymous |
| token-server unreachable | error sound, COOLDOWN |

## Eval (`robot-client/evals/wakeword/`)

Tools: `record.py` (raw mic clips, 48 kHz, into `data/`, git-ignored) and `run_eval.py` (report per tap point, patience and threshold; `--out report.md`).

Recorded with the robot's own mic in the lobby, **raw only** (no APM). File names of positives carry the distance: `positives/<speaker>_1m_*.wav`, `_3m_`:
- **Positives:** ≥ 10 speakers *(proposed)*, Vietnamese and English speakers, 10 × "hey jarvis" each, at 1 m and 3 m.
- **Near misses:** "Jarvis" alone, "hey Siri", "OK Google", close-sounding Vietnamese phrases.
- **Background:** ≥ 3 h *(proposed)* of lobby audio plus the robot's own speech through its speaker.

`run_eval.py` runs the set twice, raw → detector and raw → APM (same settings as `audio_io.py`) → detector, and reports per threshold: detection rate (all, 1 m, 3 m), false wakes per hour (with the cooldown after each wake), wakes on near misses, median detection latency (from the end of the speech, energy based). Keep whichever tap point is better, write the result and the numbers here, set `WAKEWORD_AUDIO_SOURCE` and `WAKEWORD_THRESHOLD` in `.env.example`.

Targets *(proposed)*: detection ≥ 95% at 1 m and ≥ 90% at 3 m; ≤ 1 false wake per 10 h; 0 wakes from the robot's own speech.

While recording, also collect voice clips for the step 10 eval (same people, with their consent).

## Done criteria

- Unit tests: every state transition; wake ignored outside IDLE; cooldown; identify timeout; reminder only from IDLE; anonymous session never loads or writes memory.
- Eval report meets the targets; the chosen threshold is in `.env.example`.
- Manual test on the robot:
  1. "hey jarvis" at 1 m and 3 m → wake sound → code prompt → code → session with that guest's memory.
  2. No code → anonymous session; the robot still answers a KB question; nothing written to memory.
  3. 10 minutes of talk near the robot without the wake word → no wake.
  4. "hey jarvis" during a session → nothing extra happens.
  5. Session ends with a goodbye → the robot does not wake from its own last sentence.
  6. Remove the model file → key-press fallback, reason logged.

## Open questions

Not decided yet. Do not pick a value on your own: ask, or run the eval first.

- Detector before or after the WebRTC APM: default raw; the eval decides (see Eval). Remove this item once the numbers are written here.
- Robot CPU: the robot is a laptop; check the detector's CPU use there during the eval.

Decided (2026-12-05): the ID code is typed; the robot is a laptop with no light or screen.
