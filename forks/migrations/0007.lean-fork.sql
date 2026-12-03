-- Migration 0007: lean forks (docs/features/lean-fork.md).
-- A lean fork starts from a summary of its parent's history instead of a copy of it. lean_summary is the
-- record of the summarising call that produced the summary (a fork is lean when its 'done' row exists): who made it
-- (the summariser registered under that key in forks/summarize.py, swappable without touching the fork
-- flow), with which model, what it cost, and the summary text itself. The row exists before the call runs
-- (status 'running') so the scanner can skip the headless session the call writes, and it stays when the
-- call fails (status 'failed', session_id NULL) so the cost is on record.
-- depends: 0006.context-usage

CREATE TABLE lean_summary (
    lean_id             INTEGER PRIMARY KEY,
    native_session_id   TEXT    NOT NULL UNIQUE,   -- the headless session the summariser used (its transcript is removed)
    parent_session_id   TEXT    NOT NULL,          -- soft ref session(session_id)
    cut_seq             INTEGER NOT NULL CHECK (cut_seq >= 0),
    session_id          TEXT,                      -- the lean fork, once created (soft ref session(session_id))
    summarizer          TEXT    NOT NULL,          -- registry key (forks/summarize.py)
    model               TEXT,
    focus               TEXT,
    status              TEXT    NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    pre_tokens          INTEGER,                   -- context at the cut (what a full fork would inherit)
    predicted_tokens    INTEGER,                   -- what the lean fork was expected to start at
    rendered_chars      INTEGER,                   -- size of the text given to the summariser
    summary             TEXT,
    error               TEXT,
    cost_usd            REAL,
    duration_ms         INTEGER,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at            TEXT,
    CHECK (status <> 'done' OR (summary IS NOT NULL AND session_id IS NOT NULL)),
    CHECK (status <> 'failed' OR session_id IS NULL)
) STRICT;
CREATE UNIQUE INDEX lean_summary_session ON lean_summary (session_id) WHERE session_id IS NOT NULL;

PRAGMA user_version = 7;
