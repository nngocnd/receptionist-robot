# Step 10: Voice ID (ReDimNet2)
 
Status: draft for review. Numbers marked *(proposed)* are starting values, not decisions.

Milestone 1: built in code (2026-12-05), unit tests pass. Not yet tried on the robot. See "Milestone 1: how it was built" at the end.
 
Depends on step 8: the state machine, the `identify()` slot and anonymous sessions are already there. This step only replaces what happens inside `identify()`, and adds enrollment.
 
## Goal
 
After the wake word, the robot asks who is speaking and recognizes the guest by voice. The ID code stays as a fallback.
 
## Milestone 1: end-to-end flow (build this first)
 
First make the whole path run once, in its simplest form: "hey jarvis" → prompt → guest answers → `user_id` → agent loads that guest's memory → robot greets the right person. Accuracy, thresholds and edge cases come after. Build only what this table puts in Milestone 1; the rest of this doc is the target for later.
 
| Part of this doc | Milestone 1 | Later |
|---|---|---|
| Prompt + recording in `identify()` | Yes, fixed ~5 s recording | VAD, clip-too-short handling |
| `POST /session/identify` + matching | Yes, with a temporary threshold | `VOICEID_ACCEPT` / `VOICEID_MARGIN` from the eval |
| Unknown → anonymous session | Yes | |
| Enrollment | **A script** (`enroll.py --user guest-1 a.wav b.wav …`), team members only | In-session enrollment with consent |
| Profile update, ID code fallback | | Yes |
| Eval, model choice | | Yes, including the mentor's Vietnamese fine-tune |
 
Rules for Milestone 1:
- Load the model through `VOICEID_MODEL`, so the mentor's Vietnamese fine-tune drops in without code changes.
- **Log the score of every identification** (best match, second best, decision). These logs are how the real thresholds get picked.
- The enrollment script is a development tool, not in the target design: never use it for real guests. Keep the team's enrollment WAV files (internal test data), because a new model means re-enrolling everyone.
 
Done when: 2–3 enrolled team members are each greeted by name with their own memory, and an unenrolled person gets an anonymous session.
 
## Flow
 
```
"hey jarvis" → identify():
    play pre-recorded "who is speaking" prompt
    record the guest's answer
    POST /session/identify (clip) → token-server: ReDimNet2 embedding → match → user_id or unknown
→ dispatch with user_id (or null) → agent loads memory (or runs anonymous)
```
 
## Scope
 
In scope:
- `IDENTIFY_MODE=voice`: prompt, recording, server-side matching.
- Enrollment of new guests, with consent.
- Updating a profile from confident matches.
- ID code fallback.
 
Out of scope:
- Anti-spoofing (a recording of someone's voice).
- Identifying a second guest who joins mid-session.
 
## Prompt and recording (robot-client)
 
- The prompt is **pre-recorded audio** (Vietnamese + English), not spoken by the agent: `user_id` must be known before the session starts, so step 6's memory read path stays unchanged.
- The prompt should invite a full sentence, e.g. *"Xin chào, mình là Dyno. Bạn tên gì và hôm nay cần mình giúp gì?"*. Longer answers match better.
- Recording stops at end of speech (VAD, 700 ms *(proposed)* of silence) or after 8 s *(proposed)*. Less than 1.5 s *(proposed)* of speech → replay the prompt once; still too short → anonymous.
- The clip is sent once to token-server and not kept on the robot.
 
## Matching (token-server)
 
Matching runs on the server: profiles are shared by all robots, and the client never chooses a `user_id`.
 
```
POST /session/identify          (x-robot-key)
body: WAV, 16 kHz mono
→ 200 {"token": "...", "room": "...", "identified": true|false}
```
 
1. Compute the ReDimNet2 embedding.
2. Cosine similarity against every `active` profile.
3. Best ≥ `VOICEID_ACCEPT` **and** ahead of the second best by ≥ `VOICEID_MARGIN` → that `user_id`.
4. Otherwise → unknown. **Never guess**: loading another guest's memory is worse than loading none.
5. Dispatch metadata: `{"user_id": "<id or null>", "trigger": "wake_word", "voice_clip_ref": "<id>"}`. `voice_clip_ref` points to the clip kept temporarily for enrollment (below).
 
## Enrollment (unknown guest)
 
- The session starts anonymous (step 8).
- The agent asks once whether the guest wants the robot to **remember them and recognize their voice**. One consent covers memory and the voice profile; a voice print is biometric data.
- **Yes:** collect 10–15 s *(proposed)* of the guest's speech: the identification clip plus their next turns (agent side). Token-server computes the averaged embedding, creates a new `user_id`, stores the profile. Memory writes start, with this session's queued turns included (as in step 6).
- **No:** stays anonymous. Nothing stored; the clip is deleted.
- **Raw audio is never stored.** The temporary clip is deleted when enrollment finishes or the session ends, whichever comes first.
 
## Profile update
 
When a match is very confident (≥ `VOICEID_UPDATE`), blend the new embedding into the stored one (weighted by `n_samples`). This tracks small changes in a voice over time.
 
## Data model (Postgres, same database as step 6)
 
```sql
CREATE TABLE voice_profile (
    user_id      TEXT PRIMARY KEY,
    embedding    REAL[]      NOT NULL,     -- ReDimNet2 vector
    model        TEXT        NOT NULL,     -- model name + version; a new model means re-enrollment
    n_samples    INT         NOT NULL,
    status       TEXT        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
```
 
`forget_guest` deletes the voice profile together with memory and consent.
 
## ID code fallback
 
The step 8 code path stays available:
- the guest says they were not recognized ("không phải tôi" / "that's not me");
- the same voice comes back unknown twice in a row;
- `VOICEID_*` fails to load.
 
## Configuration
 
```
IDENTIFY_MODE=voice
IDENTIFY_MAX_CLIP_S=8
IDENTIFY_MIN_SPEECH_S=1.5
VOICEID_MODEL=
VOICEID_ACCEPT=
VOICEID_MARGIN=
VOICEID_UPDATE=
VOICEID_ENROLL_MIN_S=10
```
 
`VOICEID_ACCEPT`, `VOICEID_MARGIN`, `VOICEID_UPDATE` stay empty until the eval sets them.
 
## Failure handling
 
| Failure | Behavior |
|---|---|
| ReDimNet2 fails or times out | anonymous session, logged |
| Clip too short twice | anonymous session |
| Enrollment fails | session continues anonymous; the agent says the voice could not be saved |
 
## Eval (`token-server/evals/voiceid/`)
 
- ≥ 15 speakers *(proposed)*, enrolled from 10–15 s each, tested on other clips of 2–8 s, Vietnamese and English, quiet and lobby noise, recorded with the robot's mic.
- Report: correct match rate, **false match rate** (wrong person accepted), unknown rate, each by clip length; embedding latency on the token-server CPU.
- Choose thresholds for a false match rate near zero *(≤ 0.5%, proposed)*, accepting more "unknown".
 
## Done criteria
 
- Unit tests: accept / margin / unknown rules; enrollment stores no raw audio; temporary clip deleted on session end; `forget` deletes the profile; profile update math.
- Eval report meets the target; thresholds in `.env.example`.
- Manual test on the robot:
  1. Enrolled guest A → recognized, A's memory loaded.
  2. Unknown guest C → anonymous → agrees → enrolled; next session C is recognized.
  3. A and B (enrolled) in turn: never swapped.
  4. A says "không phải tôi" → ID code fallback works.
  5. C declines → nothing stored, next time C is unknown again.
  6. A asks to be forgotten → next time A is unknown.
 
## Open questions
 
Not decided yet. Do not pick a value on your own: ask, or run the eval first.
 
- ReDimNet2 latency on the token-server CPU (it adds to the wait before the robot answers).
- Does the guest's answer to the prompt also go to the agent as the first user turn, or does the agent greet again?
- Legal check of the consent wording (biometric data).

## Milestone 1: how it was built

What exists, and where it differs from the target above.

- **Model**: ReDimNet2 B6 (`b6-vb2+vox2_v0-lm`), as the ONNX export `soniqo/ReDimNet2-B6-ONNX-FP32` (MIT, 49 MB, 192-dim L2-normalized embedding, a fixed 6 s window of 16 kHz float samples). It runs on onnxruntime, so token-server needs no torch. It takes about 1.4 s per clip on the dev laptop's CPU; the latency question stays open.
  - Get it: download `ReDimNet2B6.onnx` from that Hugging Face repo into `token-server/models/` (git-ignored), check its sha256 against the repo's `config.json`, and set `VOICEID_MODEL=models/ReDimNet2B6.onnx` (relative to `token-server/`).
  - `VOICEID_MODEL` also takes `hub:<owner>/<repo>:<entry>:k=v,...` (torch.hub, e.g. `hub:PalabraAI/redimnet2:redimnet2:model_name=b6,train_type=lm`), which needs torch and torchaudio installed by hand. The mentor's fine-tune drops in either way: exported to ONNX (preferred), or through hub.
  - Profiles store the model name (the ONNX file name, or the hub spec): a profile only matches clips embedded by the same model. A new model means enrolling everyone again.
  - Shorter clips are repeated to fill the 6 s window, longer ones center-cropped (the export's own advice).
- **robot-client**: `IDENTIFY_MODE=voice`. It plays sound `ask_name` (a chime until `robot-client/sounds/ask_name.wav` holds the recorded prompt) and prints the prompt, waits until the speaker is quiet, drops what the mic heard so far, records `IDENTIFY_CLIP_S` (5) seconds from the raw mic, downsamples to 16 kHz and posts the WAV once. Nothing is kept. The returned grant is used as is: an unknown voice already gets an anonymous grant, so there is no second request.
- **token-server**: `POST /session/identify?identity=robot-01[&after_reminder=<meeting id>]`, body WAV, header `x-robot-key`. The response is the `/token` grant plus `"identified"`. The dispatch metadata is the same as `/token`'s (`voice_clip_ref` comes with enrollment). Anything that goes wrong is an anonymous session, logged: no model, no database, clip under 1 s, the model failing or taking over `VOICEID_TIMEOUT_S` (10). A non-WAV body is 400, over 2 MB 413.
- **Thresholds**: `VOICEID_ACCEPT` and `VOICEID_MARGIN` empty → the temporary 0.5 and 0.1 (`voiceid.TEMP_*`), with a warning at startup. Every decision is logged on one line, e.g. `voiceid decision=guest-1 best=guest-1:0.712 second=0.214 profiles=3 clip=5.0s took=1400ms`. Collect these lines from the manual tests to choose the real values.
- **Table**: `agent/migrations/003_voice_profile.sql`, as in the data model above. Token-server reads it through `MEMORY_PG_DSN`, like the meetings.
- **Enrollment**: `token-server/enroll.py`, team only. The `--user` id must be the user id of the person's memory (the one their ID code maps to). It averages 6 s pieces of all the files, refuses under `VOICEID_ENROLL_MIN_S` (10) s, and prints how similar each file is to the profile and to the other enrolled people. `--list` and `--delete <user>` too. Record with the robot's mic: `robot-client/record_voice.py <out.wav> [--seconds 8]` (stop client.py first). Keep the files in `token-server/enroll_data/` (git-ignored).
- **forget_guest** also deletes the voice profile (`agent/voice_profile.py`), so a forgotten guest is no longer recognized.
- Not built (later milestones): VAD and the too-short replay, in-session enrollment and `voice_clip_ref`, profile update, the ID code fallback, the eval.

### Manual test (Milestone 1)

```bash
cd agent && python -m memory_pg.migrate                       # applies 003_voice_profile
# 2-3 team members, each with a memory user id (e.g. guest-1 from their ID code):
cd robot-client && python record_voice.py ../token-server/enroll_data/guest-1/a.wav
cd robot-client && python record_voice.py ../token-server/enroll_data/guest-1/b.wav
cd token-server && python enroll.py --user guest-1 enroll_data/guest-1/a.wav enroll_data/guest-1/b.wav
# .env: VOICEID_MODEL=models/ReDimNet2B6.onnx, and IDENTIFY_MODE=voice for the client; restart token-server
```

1. Each enrolled member: "hey jarvis", answer the prompt → the token-server log shows `decision=<their id>`, and the robot greets them with their memory.
2. Someone not enrolled → `decision=unknown`, anonymous session.
3. Keep every `voiceid decision=` line: they are the first data for the thresholds.

