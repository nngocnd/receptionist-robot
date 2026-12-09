# Step 9: Meeting setup + scheduled wake-up
 
Status: implemented in code (2026-12-05), unit tests pass; manual test not done yet. Numbers marked *(proposed)* are starting values, not decisions. See "Implementation notes" at the end for where the code differs from this design.
 
Depends on step 6 (Postgres) and step 8 (client state machine, metadata JSON).
 
## Goal
 
A guest books a meeting by voice. 60 minutes before it starts, the robot wakes itself and reminds the guest, without anyone saying the wake word.
 
## Decisions already made
 
- The scheduler runs on **robot-client** (the laptop).
- Reminder fires **60 minutes** before the meeting. A meeting booked less than 60 minutes ahead is reminded **15 minutes** before it starts.
- A meeting is reminded **once** (`pending` → `reminded`).
- A guest books **only for themselves**. Only the guest is reminded, never the host side.
- The reminder is spoken to whoever is near and says: **guest name, time, topic, and with whom**.
- If a session is running when a reminder comes due, the reminder **waits until that session ends**. It never interrupts.
- **Whoever answers the reminder is identified first.** The person near the robot may not be the guest, so the announcement runs with no memory loaded. If someone wants to talk, the robot goes straight to identification (no wake word needed, it is already awake), and a normal session starts for whoever they turn out to be.
- **Out of scope:** making sure the reminder reaches the guest. If nobody is near the robot, the reminder is missed. No retry, no delivery confirmation.
 
## Flow
 
```
Booking (in a normal session)
  guest asks → agent proposes (reads back date, time, with whom) → guest says yes
  → agent confirms → row in `meeting` (status pending)
 
Reminder
  robot-client fetches GET /schedule/upcoming (next 24 h) and sets a timer for each remind_at
  → the timer fires and the client is IDLE
  → POST /session/reminder {meeting_id} → token-server marks it reminded, returns a token
  → announcement session (user_id null, memory off):
       agent speaks first, announces the meeting, invites a reply, ends the room
  → client goes straight to IDENTIFYING (no wake word), waits up to 30 s for someone to speak
       → nobody speaks          → COOLDOWN → IDLE
       → someone speaks         → identify() → normal session for that person
                                   (the guest, another guest, or anonymous)
```
 
Why two sessions instead of identifying inside the reminder session: `user_id` stays fixed for the whole session and comes from metadata at its start, exactly as steps 6, 8 and 10 assume. No memory is swapped mid-session, and nothing a bystander says is ever written into the guest's memory.
 
## Where the tools live
 
The meeting tools go on `Receptionist` in **agent.py**, not in mcp-guest. They need the guest's `user_id`, and CLAUDE.md's rule is that tools needing an id the model must not choose live on `Receptionist`: the id comes from job metadata, never from the model. (This replaces the earlier note in CLAUDE.md that put them in mcp-guest.)
 
| Tool | What it does |
|---|---|
| `propose_meeting(starts_at, title, with_whom, location?)` | Validates only. Returns the details as one spoken sentence for the robot to read back. Writes nothing. |
| `confirm_meeting()` | After the guest's yes: inserts the last proposed meeting. |
| `list_my_meetings()` | Upcoming `pending` meetings of this guest. |
| `cancel_meeting(meeting_id)` | Cancels one of this guest's meetings. |
 
Same two-step pattern as persona changes: propose, read back, then confirm only after a clear yes. A misheard "10 giờ" vs "2 giờ" must be caught before it is stored.
 
Rules:
- **Identified guests only.** In an anonymous session the tools return a sentence saying the robot needs to know who they are to book a meeting.
- **For the guest themselves only.** The tools have no parameter for another person; the meeting always belongs to the `user_id` in metadata. If the guest asks to book for someone else ("đặt lịch cho sếp tôi"), the robot explains that person has to book it themselves.
- `title` is required: it is the topic the reminder announces ("về vấn đề gì"). If the guest gives none, the robot asks before proposing.
- The agent's instructions include the current date and time in Asia/Ho_Chi_Minh, so the model can turn "chiều mai lúc 3 giờ" into an exact time. The model passes `starts_at` as ISO 8601 with offset.
- Validation in the tool: in the future, at most 90 days *(proposed)* ahead, `title` and `with_whom` not empty. On failure, return a spoken sentence explaining what to fix.
- Every tool returns text (a tool returning None makes the robot go silent).
 
## Data model (Postgres, same database as step 6)
 
```sql
CREATE TABLE meeting (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            TEXT        NOT NULL,          -- guest who booked; the one reminded
    robot_id           TEXT        NOT NULL,          -- robot that booked it; the one that reminds
    title              TEXT        NOT NULL,          -- topic, announced in the reminder
    with_whom          TEXT        NOT NULL,          -- person or company
    location           TEXT,                          -- stored, not announced
    starts_at          TIMESTAMPTZ NOT NULL,
    remind_at          TIMESTAMPTZ,                   -- rule below; NULL = no reminder
    status             TEXT        NOT NULL DEFAULT 'pending'
                                   CHECK (status IN ('pending', 'reminded', 'missed', 'cancelled')),
    reminded_at        TIMESTAMPTZ,
    source_session_id  TEXT        NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
 
CREATE INDEX meeting_due_idx ON meeting (robot_id, status, remind_at);
```
 
- `robot_id` comes from the robot's key on token-server, not from the model.
- `remind_at` is stored, not computed at query time, so the offset can change later without touching old rows.
- `remind_at` is set at booking time from the time left until the meeting:
 
| Time left when booked | `remind_at` | `status` at insert |
|---|---|---|
| ≥ 60 min | `starts_at` − 60 min | pending |
| 15–60 min | `starts_at` − 15 min | pending |
| < 15 min | NULL (no reminder) | reminded |
 
  The last row is an assumption (a meeting booked minutes before it starts needs no reminder); confirm it.
 
Status meanings:
 
| Status | Meaning |
|---|---|
| pending | waiting for its reminder |
| reminded | the reminder session started |
| missed | the reminder could not start before the meeting began (robot busy or offline) |
| cancelled | the guest cancelled it |
 
## token-server endpoints
 
Both authenticated with `x-robot-key`. The client never reads the database.
 
```
GET /schedule/upcoming
→ [{"meeting_id": "...", "remind_at": "...", "starts_at": "..."}]
   meetings of this robot with status pending, remind_at <= now + 24 h, starts_at > now
   (already due ones included), ordered by remind_at. No guest names or details: the client
   does not need them.
 
POST /session/reminder   {"meeting_id": "..."}
→ 200 {"token": "...", "room": "..."}
   409 if the meeting is no longer pending
```
 
`POST /session/reminder` marks the meeting `reminded` in one statement (`UPDATE … WHERE id = $1 AND status = 'pending' RETURNING …`), creates the room and dispatches the agent with:
 
```json
{"user_id": null, "trigger": "schedule", "meeting_id": "..."}
```
 
`user_id` is **null** on purpose: the announcement session must not load the guest's memory, because nobody has been identified yet.
 
Marking happens when the reminder actually starts, not when it is fetched, so a reminder that waits behind a session is still `pending`.
 
Every `GET /schedule/upcoming` marks `pending` meetings whose `starts_at` has passed as `missed`.
 
## Client (robot-client)
 
Uses the step 8 state machine.
 
- Timers, not polling (changed 2026-12-09; it polled `GET /schedule/due` every 30 s before). A background task fetches `GET /schedule/upcoming` and sleeps until the earliest `remind_at`. It fetches the list again at startup, each time the robot gets back to IDLE (a meeting is only booked or cancelled in a session, and a reminder that was due during the session runs then), and every `SCHEDULE_REFRESH_S` (15 min) as a safety net, e.g. for a meeting booked from console mode. A failed fetch is retried after 60 s. Each fetch replaces the local list, so a cancelled meeting drops out; one cancelled since the last fetch gets a 409.
- Due is decided by the robot's clock against `remind_at`, so the robot's clock must be right (NTP).
- When the client is **IDLE** and a reminder is due: take the earliest, go to CONNECTING, call `POST /session/reminder`, join as an announcement session.
- When the announcement room closes, go **straight to IDENTIFYING** (no COOLDOWN, no wake word) with a listen window of 30 s *(proposed)*:
  - no speech in the window → COOLDOWN → IDLE;
  - speech → run `identify()` as after a wake word (ID code in step 8, voice in step 10) → CONNECTING → normal session.
- In any other state, the reminder waits. After the session ends and COOLDOWN finishes, the robot is IDLE again and the next due meeting starts.
- 409 or a meeting whose `starts_at` has passed → drop it from the list.
- Several due meetings → one reminder session each, in order.
- The screen shows "Nhắc lịch họp / Meeting reminder" while connecting.
 
## Agent (announcement session)
 
- `trigger == "schedule"`: load **only the meeting row** by `meeting_id`. No memory load, no memory writes, no meeting or persona tools.
- The agent **speaks first** (`generate_reply` as soon as it joins): guest name, time, topic and with whom, then an invitation to reply, e.g. *"Nhắc anh Minh: lúc 10 giờ anh có cuộc họp về hợp đồng bảo trì với VNG. Nếu cần mình hỗ trợ, hãy nói với mình nhé."* Location is not announced.
- Then it ends the room itself (`end_conversation`), without waiting for an answer. Anything after this belongs to the identified session.
- If the agent cannot load the meeting row, it announces a generic "a guest has a meeting soon" and still ends the room.
 
## After identification
 
The normal session that follows is a regular wake-word session: memory of the identified person, all tools. Two extras:
- If the identified person is the meeting's guest, the agent knows which meeting was just announced (`"after_reminder": "<meeting_id>"` in metadata), so the guest can say "hủy cuộc họp đó" or ask where it is.
- If it is someone else or anonymous, the meeting is not mentioned again, and only its owner can cancel it.
 
## Privacy
 
The reminder is spoken aloud to whoever is near the robot, who may not be the guest. Decision: it announces the guest's name, the time, the topic and with whom. The location is not announced. Since the topic is spoken aloud, the robot tells the guest when booking that the reminder will be announced near the front desk.
 
`forget_guest` cancels and deletes the guest's `pending` meetings.
 
## Configuration
 
```
SCHEDULE_REFRESH_S=900
REMINDER_OFFSET_MIN=60
REMINDER_SHORT_OFFSET_MIN=15
REMINDER_LISTEN_WINDOW_S=30
MEETING_MAX_DAYS_AHEAD=90
ROBOT_TIMEZONE=Asia/Ho_Chi_Minh
```
 
## Failure handling
 
| Failure | Behavior |
|---|---|
| token-server unreachable when fetching | log, keep the current list, try again after 60 s |
| Postgres down when booking | the tool says the meeting could not be saved; nothing half-written |
| Robot off or busy until the meeting starts | meeting becomes `missed` (out of scope to retry) |
| `POST /session/reminder` returns 409 | drop it, no session |
| Agent cannot load the meeting row | generic announcement, room ends, logged |
| Announcement room does not close (agent stuck) | client closes it after 60 s *(proposed)*, then IDENTIFYING as usual |
 
## Done criteria
 
Unit tests:
- `propose_meeting` validation: past time, > 90 days, missing `title` or `with_whom`, anonymous session.
- `confirm_meeting` without a proposal → refuses; after a proposal → one row owned by the metadata `user_id`.
- `remind_at` for each row of the table: ≥ 60 min, 15–60 min, < 15 min.
- `/schedule/upcoming` returns only this robot's pending, future meetings with a reminder in the next 24 h.
- `/session/reminder` twice for the same meeting → second is 409.
- Client: reminder starts only from IDLE; waits behind a session; drops expired ones; after the announcement goes to IDENTIFYING without a wake word; no speech in the window → IDLE.
- Announcement session: dispatched with `user_id` null; never loads or writes memory; no meeting or persona tools.
- `forget_guest` deletes pending meetings.
 
Manual test on the laptop (set `REMINDER_OFFSET_MIN=2` for the test):
1. Guest A books a meeting 5 minutes ahead; the robot reads it back; A says yes.
2. Robot idle: about 2 minutes before the meeting it wakes itself, announces, then asks who is speaking. Guest A identifies → normal session with A's memory; A can cancel "that meeting".
2b. Same, but guest B answers: B's session, B's memory, nothing about A's meeting beyond the announcement, B cannot cancel it.
2c. Same, but nobody answers: back to idle after 30 s.
3. Repeat, but keep a session running when the reminder is due: it waits, then fires after the session ends.
4. Book, then cancel by voice: no reminder.
5. Anonymous session asks to book: the robot explains it needs to know who they are.
6. Keep a session running past the meeting time: the meeting becomes `missed`, no reminder.
7. Book a meeting 30 minutes ahead (with the normal offsets): reminder 15 minutes before it starts.
8. Ask to book for someone else: the robot explains they must book it themselves.
9. The reminder sentence contains name, time, topic and with whom, and no location.
 
## Open questions
 
- Booked less than 15 minutes ahead: no reminder (assumed, and implemented that way). Confirm.

## Implementation notes

Where the code fills a gap in this design or departs from it:

- **`guest_name` column.** The reminder says the guest's name, but the table had no name and the announcement session loads no memory. `propose_meeting` therefore takes `guest_name` (from the notes or the conversation; the robot asks if unknown), and it is stored with the meeting.
- **`robot_id` reaches the agent in the metadata.** Token-server adds `"robot_id"` (the identity its key authenticated) to every dispatch, and `"after_reminder"` to `/token`. Console mode uses `CONSOLE_ROBOT_ID`.
- **`after_reminder` is checked by token-server.** The client sends the announced meeting id with the ID code. Token-server passes it on only if that meeting is this robot's, `reminded`, and belongs to the guest the code identifies. Anyone else's session gets `null` and hears nothing about it. The agent checks the owner again when it loads the row.
- **Endpoints take `identity`**, like `/token`: `GET /schedule/upcoming?identity=robot-01` and `POST /session/reminder {"identity", "meeting_id"}`. The `x-robot-key` header proves it.
- **The announcement session hears nothing** (`audio_input=False`), so a bystander cannot interrupt it and nothing they say reaches the model. The agent deletes the room after the playout itself, rather than relying on the model to call `end_conversation`. It gives up after 45 s; the client leaves after `REMINDER_MAX_S` (60 s).
- **"Someone speaks" is an energy gate** (`robot-client/presence.py`): 300 ms of loud 10 ms blocks within 600 ms, above `REMINDER_SPEECH_DBFS` (default −35 dBFS). It listens only after the speaker is quiet. Enter also counts, for the key-press setup. Then `identify()` runs as after a wake word, ID code included. Tune the threshold on the robot: a noisy lobby may trigger it.
- **Missed meetings** are marked on every `GET /schedule/upcoming` from any robot.
- **`forget_guest` deletes all of the guest's meetings**, not only pending ones: reminded and missed rows still hold the topic and the guest's name.
- **Upcoming meetings** (`list_my_meetings`, `cancel_meeting`) include `reminded` ones that have not started yet, so the guest can cancel "that meeting" right after its reminder.
- **Announcement language:** Vietnamese, with the default persona. No per-guest language is stored with the meeting.
- **Configuration**, in addition to the list above: `REMINDER_MAX_S=60`, `REMINDER_SPEECH_DBFS=-35`, `CONSOLE_ROBOT_ID=robot-01`. `SCHEDULE_REFRESH_S=0` turns reminders off on the client. Token-server reads `MEMORY_PG_DSN`; without it, reminders are off and `/token` works as before.
- **Before the manual test:** apply the migration (`cd agent && python -m memory_pg.migrate`, or `docker compose up` runs `agent-migrate`), and `pip install -r token-server/requirements.txt` (adds asyncpg).
 