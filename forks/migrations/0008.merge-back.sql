-- Migration 0008: merge back (docs/features/merge-back.md).
-- A merge carries a thread's result into its parent: one row per merge, holding the block of text (the thread's
-- last own reply verbatim, or a summary made through the lean-fork summariser registry) that the parent's next
-- app prompt sends ahead of what the user types. 'pending' until that prompt is inserted (then 'used', with the
-- app_prompt it went into), or 'dismissed' by the user or by a newer merge of the same thread. A summary row
-- exists before the call ('summarising') so the scanner can skip the headless session the call writes, and stays
-- when the call fails ('failed') so the cost is on record. A new table: no ALTER TABLE on existing STRICT tables
-- (see 0007 for why).
-- depends: 0007.lean-fork

CREATE TABLE merge (
    merge_id            INTEGER PRIMARY KEY,
    thread_session_id   TEXT    NOT NULL,          -- the thread (soft ref session(session_id))
    parent_session_id   TEXT    NOT NULL,          -- its parent at merge time (soft ref session(session_id))
    mode                TEXT    NOT NULL CHECK (mode IN ('verbatim', 'summary')),
    status              TEXT    NOT NULL CHECK (status IN ('summarising', 'pending', 'used', 'dismissed', 'failed')),
    text                TEXT,                      -- the block's text (NULL while summarising / when failed)
    words               INTEGER,                   -- word count of text
    summarizer          TEXT,                      -- summary mode only: registry key (forks/summarize.py)
    model               TEXT,
    native_session_id   TEXT    UNIQUE,            -- the headless session the summariser used (its transcript is removed)
    cost_usd            REAL,
    duration_ms         INTEGER,
    error               TEXT,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    used_at             TEXT,
    dismissed_at        TEXT,
    used_prompt_id      INTEGER,                   -- soft ref app_prompt(prompt_id)
    CHECK (status <> 'pending' OR text IS NOT NULL),
    CHECK (status <> 'used' OR used_prompt_id IS NOT NULL)
) STRICT;
CREATE INDEX merge_parent_status ON merge (parent_session_id, status);

PRAGMA user_version = 8;
