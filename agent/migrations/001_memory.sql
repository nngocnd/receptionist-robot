-- Long-term guest memory (docs/step6-memory.md). Applied by `python -m memory_pg.migrate`.
-- user_id is owned by token-server (step 5): no guests table, no foreign key to one.

-- Stable facts about a guest, one active value per key. A replaced value is kept as
-- 'superseded' for history and debugging, and never shown to the model.
CREATE TABLE personal_memory (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            text        NOT NULL,
    key                text        NOT NULL,         -- from PERSONAL_KEYS in memory_pg/extract.py
    content            text        NOT NULL,         -- one short sentence, written for the prompt
    source_session_id  text,                         -- LiveKit room name
    status             text        NOT NULL DEFAULT 'active'
                                   CHECK (status IN ('active', 'superseded')),
    -- Deferred: the old row points at its replacement, inserted in the same transaction.
    superseded_by      uuid REFERENCES personal_memory(id) ON DELETE SET NULL
                                   DEFERRABLE INITIALLY DEFERRED,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

-- At most one active value per key and guest; also serves load().
CREATE UNIQUE INDEX personal_memory_active_key_idx
    ON personal_memory (user_id, key)
    WHERE status = 'active';

-- Things that happened. Append-only; rows older than the retention period are deleted.
CREATE TABLE episodic_memory (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            text        NOT NULL,
    content            text        NOT NULL,
    occurred_at        timestamptz NOT NULL,         -- when it happened in the conversation
    source_session_id  text        NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now()
);

-- Newest events of a guest.
CREATE INDEX episodic_memory_load_idx ON episodic_memory (user_id, occurred_at DESC);
-- Retention: DELETE ... WHERE occurred_at < now() - interval, across all guests.
CREATE INDEX episodic_memory_age_idx ON episodic_memory (occurred_at);

-- Whether the guest agreed to be remembered. No row = not asked yet (or forgotten).
-- Nothing is written to the two tables above unless the status is 'granted'.
CREATE TABLE memory_consent (
    user_id            text PRIMARY KEY,
    status             text        NOT NULL CHECK (status IN ('granted', 'refused')),
    source_session_id  text,
    decided_at         timestamptz NOT NULL DEFAULT now()
);
