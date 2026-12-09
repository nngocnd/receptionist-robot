-- Roadmap step 10: Voice ID (docs/step10-voiceid.md). One voice print per guest, matched by
-- token-server (voiceid.py). Raw audio is never stored, only the embedding.
CREATE TABLE IF NOT EXISTS voice_profile (
    user_id      text        PRIMARY KEY,
    embedding    real[]      NOT NULL,                -- ReDimNet2 vector, L2-normalized
    model        text        NOT NULL,                -- encoder name; a new model means re-enrollment
    n_samples    int         NOT NULL,
    status       text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
