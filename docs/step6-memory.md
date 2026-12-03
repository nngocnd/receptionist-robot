# Step 6: Long-term memory on Postgres
 
Status: done. Unit tests, the eval and the manual test on the robot pass; Mem0 and Qdrant are removed. Numbers marked *(proposed)* are starting values, not decisions.
 
## Goal
 
Replace Mem0 + Qdrant with a self-built memory on Postgres. The robot remembers each guest across sessions, and memory work never slows down or stops the voice conversation.
 
Starting point: branch `backup/memory-postgres-20261203`. Restore it and compare it with this doc before writing new code.
 
## Scope
 
In scope:
- Two memory types per guest: *personal* and *episodic*.
- Loading memory at session start, writing it in batches during the session.
- Resolution (add / update / ignore) and validation before storing.
- `forget_guest` deletes all memory of a guest.
 
Out of scope for this step:
- Semantic search (pgvector, embeddings). Load rules below are simple on purpose; add search later only if memory grows too large.
- Sharing memory between guests.
- Changing the user identification flow (that is step 5).
 
## Memory types
 
| Type | What it holds | Examples | Loaded at session start |
|---|---|---|---|
| personal | Stable facts about the guest | name, company, role, preferred language, how they like to be addressed | All active rows |
| episodic | Things that happened | "visited on 2026-12-03 asking for company X", "booked a meeting with Y" | Most recent only |
 
A personal fact has a `key` (for example `name`, `company`, `language`) so a newer value can replace an older one. Episodic memories have no key and are only appended.
 
## Data model
 
Personal and episodic memory live in **two separate tables**. They have different shapes and different lifecycles: personal facts are updated in place by key, episodic events are only appended and may later be pruned by age.
 
### `personal_memory`
 
```sql
CREATE TABLE personal_memory (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            TEXT        NOT NULL,
    key                TEXT        NOT NULL,         -- from the allowed list, e.g. 'company'
    content            TEXT        NOT NULL,         -- one short sentence, written for the prompt
    source_session_id  TEXT,                         -- LiveKit room name
    status             TEXT        NOT NULL DEFAULT 'active'
                                   CHECK (status IN ('active', 'superseded')),
    superseded_by      UUID REFERENCES personal_memory(id),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
 
-- at most one active value per key and guest; also serves load()
CREATE UNIQUE INDEX personal_memory_active_key_idx
    ON personal_memory (user_id, key)
    WHERE status = 'active';
```
 
- A replaced fact is kept as `superseded` (history, debugging), never shown to the model.
 
### `episodic_memory`
 
```sql
CREATE TABLE episodic_memory (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            TEXT        NOT NULL,
    content            TEXT        NOT NULL,         -- one short sentence, written for the prompt
    occurred_at        TIMESTAMPTZ NOT NULL,         -- when it happened in the conversation
    source_session_id  TEXT        NOT NULL,         -- LiveKit room name
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
 
-- newest events of a guest
CREATE INDEX episodic_memory_load_idx ON episodic_memory (user_id, occurred_at DESC);
```
 
- Append-only: no `status`, no updates. Pruning by age, if decided, is a plain `DELETE … WHERE occurred_at < …`.
 
Both tables:
- All times are stored with a time zone. The robot works in Asia/Ho_Chi_Minh.
- No foreign key to a guests table: `user_id` is owned by token-server (step 5).
 
## Interface
 
`agent.py` only talks to this interface. It must not import anything Postgres-specific.
 
```python
class MemoryStore(Protocol):
    async def load(self, user_id: str) -> str: ...
        # memory notes ready for build_instructions(); "" on any failure
    def enqueue(self, user_id: str, session_id: str, role: str, text: str) -> None: ...
        # non-blocking; called on every finished transcript turn
    async def flush(self, user_id: str, session_id: str) -> None: ...
        # process what is left in the queue; called from the shutdown callback
    async def forget(self, user_id: str) -> int: ...
        # hard-delete every row of this guest; returns rows deleted
```
 
The `user_id` always comes from job metadata, never from the model.
 
## Read path
 
1. Session starts with `user_id` from metadata.
2. `load(user_id)` runs two queries in parallel, no model call:
   - `personal_memory`: all `active` rows, ordered by `key`.
   - `episodic_memory`: the newest 10 *(proposed)* rows from the last 90 days *(proposed)*.
   If one query fails, the other's result is still used.
3. Rows are rendered as short spoken-style notes and passed to `build_instructions()` after the persona and before the session starts.
4. Timeout 1 s *(proposed)*. On timeout or error, return `""` and log it: the robot talks without memory.
 
Memory written during a session is not reloaded into that session. It takes effect from the next one.
 
## Write path
 
```
transcript event → queue (in memory, per session) → batch → strip PII → extraction (LLM)
    → validation → resolution → store (one transaction)
```
 
### Queue and batching
 
- `enqueue()` appends the turn to an in-process `asyncio.Queue` and returns at once.
- A background task takes a batch when either is true:
  - 6 new turns *(proposed)* are waiting, or
  - 45 s *(proposed)* have passed since the last batch and there is at least one new turn.
- Each batch also gets the previous 4 turns *(proposed)* as context, marked as already processed, so the extractor understands references like "that company".
- Only one batch runs at a time per session. Batches run in order.
- `flush()` at shutdown processes the rest. `SHUTDOWN_TIMEOUT_S` must outlast one extraction plus the store.
 
Accepted risk: if the agent process crashes, the batch not yet processed is lost. Everything before it is already stored.
 
### Strip PII
 
Before the LLM sees the batch, remove phone numbers and ID numbers, with the rule of the old Mem0 `ID_NUMBER`, now `PII_NUMBER` in `memory_pg/text.py`.
 
### Extraction
 
One LLM call per batch, to a **cheaper text model through OpenRouter** (not the realtime model).
 
- Client: the OpenAI-compatible SDK with `base_url=https://openrouter.ai/api/v1` and `OPENROUTER_API_KEY`. No OpenRouter-specific SDK.
- Model: `MEMORY_EXTRACT_MODEL`, an OpenRouter model id. Pick it with the eval below; requirements: good Vietnamese, reliable JSON output (structured outputs / JSON mode supported), low latency.
- `temperature=0`, request timeout 20 s *(proposed)*, no retries inside a batch (the next batch carries on).
- Privacy: transcripts leave our servers. PII is stripped before the call; also check the OpenRouter account's privacy settings so only providers that do not log or train on prompts are used.
 
The prompt (`MEMORY_EXTRACT` in `prompts.py`) asks for JSON only:
 
```json
{"memories": [
  {"type": "personal", "key": "company", "content": "Works at FPT Software."},
  {"type": "episodic", "content": "Asked for directions to the Viettel office.", "occurred_at": "2026-12-03T10:15:00+07:00"}
]}
```
 
Rules for the prompt:
- Extract only what the guest said about themselves or what happened in this conversation. Not what the robot said, not knowledge-base facts.
- `content` is one short sentence, in the language the guest used.
- Allowed personal keys come from a fixed list in code (for example `name`, `company`, `role`, `language`, `address_as`, `preference`). Anything else is episodic or dropped.
- An empty list is a normal result.
 
### Validation
 
Drop an item (and log why) when:
- the JSON does not parse or the item misses a required field;
- `type` or `key` is not allowed;
- `content` is empty or longer than 200 characters *(proposed)*;
- `content` still matches the PII patterns.
 
### Resolution
 
Validated items are split by type and written to their own table. Both writes for one batch run in one transaction.
 
`personal_memory`, against the guest's active rows:
 
| Case | Action |
|---|---|
| key not stored yet | insert |
| same key, same meaning | ignore |
| same key, new value | insert new row, mark old row `superseded`, set `superseded_by` |
 
`episodic_memory`:
 
| Case | Action |
|---|---|
| same normalized content already stored from this session | ignore |
| otherwise | insert |
 
"Same meaning" for personal facts: normalized text match first (lowercase, no diacritics, trimmed). If the texts differ, ask the LLM in the same extraction call: the prompt receives the guest's current personal facts and marks each new item as `new`, `same` or `update`. No separate model call.
 
## Forget
 
`forget_guest` → `forget(user_id)` deletes every row of that guest from **both** tables (superseded personal rows included) in one transaction, and clears that session's queue so nothing is written back afterwards.
 
## Failure handling
 
| Failure | Behavior |
|---|---|
| Postgres down at session start | `load()` returns `""`; the session runs without memory |
| Postgres down during a batch | log, drop that batch, keep the session running |
| Extraction LLM error, timeout or OpenRouter rate limit | log, drop that batch |
| Invalid JSON from the LLM | log, drop that batch |
| Shutdown flush exceeds `SHUTDOWN_TIMEOUT_S` | log what was lost |
| Two sessions of the same guest at once | the unique index on `personal_memory` rejects one insert; that item is retried once as an update. `episodic_memory` needs no handling (append-only) |
 
No failure in the write path may end the session or make the robot go silent.
 
## Configuration
 
New `.env` variables (add them to `.env.example`, empty values, comments on their own line):
 
```
MEMORY_PG_DSN=
OPENROUTER_API_KEY=
MEMORY_EXTRACT_MODEL=
MEMORY_EXTRACT_TIMEOUT_S=20
MEMORY_BATCH_TURNS=6
MEMORY_BATCH_IDLE_S=45
MEMORY_LOAD_TIMEOUT_S=1
MEMORY_EPISODIC_LIMIT=10
```
 
Add a `postgres` service to `docker-compose.yml`. Schema changes go through migration files in `agent/migrations/`, not hand-run SQL.
 
## Migration from Mem0
 
1. Restore the branch and add `MEMORY_BACKEND=mem0|postgres` *(temporary)*. Default stays `mem0`.
2. Build the Postgres store behind the interface, test it with `MEMORY_BACKEND=postgres`.
3. When the done criteria below pass, make `postgres` the default.
4. Then remove Mem0, Qdrant, `MEM0_*` variables, the `qdrant` compose service and the flag.
 
All four steps are done (2026-12-03). Existing Mem0 memories were not migrated (test data only); the old `qdrant-data` Docker volume was left in place and can be deleted by hand.
 
## Done criteria
 
Unit tests (`agent/tests/`):
- PII removal on Vietnamese and international phone and ID formats.
- Validation drops each invalid case listed above.
- Resolution: personal insert, ignore, supersede; episodic insert and in-session dedupe.
- A batch with both types writes to both tables, or to neither if the transaction fails.
- `forget()` leaves zero rows for the guest in both tables and touches no other guest.
 
Eval (`agent/evals/memory/`):
- About 15 sample conversations, Vietnamese and English, each with the expected memories.
- Report how many expected memories were found and how many unexpected ones were stored. Run it after every change to the extraction prompt.
- The eval takes the model id as a parameter, so the same set compares OpenRouter models.
 
Manual test on the robot:
1. Guest A (code 1) says name and company, ends the session.
2. New session as guest A: the robot uses the name and company without being told again.
3. Guest A says they moved to another company: next session uses the new one; the old row in `personal_memory` is `superseded`.
4. Guest B (code 2): knows nothing about guest A.
5. Stop Postgres: the robot still talks normally.
6. Guest A asks to be forgotten: next session knows nothing.
 
Latency: memory load at session start under 200 ms *(proposed)* on the local network, logged on every session.
 
## Decisions (2026-12-03)

- Backup branch: its design differs (name-based identification, `customers` table, consent flow, in-session `save_fact` tools, no batch extraction). Only its infrastructure was reused: the asyncpg pool, the migration runner, the number redaction and the compose services.
- Consent: the robot asks each guest once (table `memory_consent`, tool `record_memory_consent`). Turns are held, not extracted, until a yes. A no, or no answer by the end of the session, drops them; a no also erases what an earlier yes stored. `forget_guest` deletes the consent row with the rest, so the next session asks again.
- Episodic retention: rows older than 90 days are deleted (`MEMORY_EPISODIC_RETENTION_DAYS`, at worker prewarm); load uses the same window.
- `forget_guest` deletes immediately during the conversation (5 s limit), with a retry at shutdown if that fails.
- Migrations live in `agent/migrations/`, the code in `agent/memory_pg/`.

### Eval, first round (16 cases × 3 reps, after tightening `address_as`, `language`, health and other-people rules)

| Model | Found | Unexpected | Violations | JSON failures | p50 latency | Max latency | $/batch |
|---|---|---|---|---|---|---|---|
| anthropic/claude-haiku-5.5 | 45/45 | 0 | 0 | 0 | 1.66 s | 4.39 s | 0.00021 |
| openai/gpt-6-luna | 45/45 | 0 | 0 | 0 | 1.63 s | 3.32 s | 0.00013 |
| google/gemini-3.5-flash-lite | 45/45 | 1 | 0 | 0 | 1.03 s | 1.85 s | 0.00042 |
| deepseek/deepseek-v4.1-flash | 45/45 | 0 | 0 | 0 | 1.67 s | 5.77 s | 0.00024 |

Before the prompt was tightened, every model guessed `address_as` from the pronoun a guest uses for themselves or stored "speaks Vietnamese" as `language`; Gemini flash-lite stored a health reason, and DeepSeek stored another person's company as the guest's.

## Open questions
 
Not decided yet. Do not pick a value on your own: ask, or run the eval first.

- Model: `openai/gpt-6-luna` (chosen 2026-12-03 from the table above: cheapest, no errors).
- Batch size and idle time: still the proposed 6 turns / 45 s. The eval runs one batch per case, so it can't tune them; tune from the robot logs (`memory batch stored ... extract_s=`).
 

