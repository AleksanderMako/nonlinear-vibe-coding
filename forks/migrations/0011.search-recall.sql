-- Migration 0011: search recall (docs/features/search-recall.md).
-- 1. search_fts is rebuilt with the porter stemmer, so "learning" finds "learned" and "papers" finds "paper".
--    An FTS5 virtual table cannot change its tokenizer in place: drop, recreate, 'rebuild' from search_doc.
--    The search_doc triggers (search_doc_ai/ad/au) reference the table by name and keep working.
-- 2. search_event: what was searched and which hit was chosen, so the search can be judged from data.
--    A new table only: no ALTER TABLE on existing STRICT tables (see 0007 for why).
-- depends: 0010.outcome-labels

DROP TABLE search_fts;
CREATE VIRTUAL TABLE search_fts USING fts5 (
    body,
    content = 'search_doc',
    content_rowid = 'block_id',
    tokenize = "porter unicode61 remove_diacritics 2 tokenchars '_'",
    prefix = '2 3'
);
INSERT INTO search_fts (search_fts) VALUES ('rebuild');

CREATE TABLE search_event (
    search_id    INTEGER PRIMARY KEY,
    query        TEXT    NOT NULL,
    family       TEXT,                                  -- soft ref session(session_id); NULL = every session
    sort         TEXT    NOT NULL CHECK (sort IN ('rank', 'oldest', 'newest')),
    kinds        TEXT    NOT NULL,                      -- comma-separated search_doc kinds asked for
    hit_count    INTEGER NOT NULL CHECK (hit_count >= 0),
    searched_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    instance_id  TEXT    REFERENCES app_instance (instance_id) ON DELETE SET NULL,
    picked_session_id TEXT,                             -- the hit the user opened, if any
    picked_native_id  TEXT,
    picked_rank  INTEGER CHECK (picked_rank IS NULL OR picked_rank >= 1),
    picked_at    TEXT,
    CHECK ((picked_session_id IS NULL) = (picked_at IS NULL))
) STRICT;
CREATE INDEX search_event_time ON search_event (searched_at);

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event'),
       ('commit'), ('commit_file'), ('session_commit'), ('edit_outcome'), ('commit_queue'),
       ('session_label_event'), ('search_event');

PRAGMA user_version = 11;
