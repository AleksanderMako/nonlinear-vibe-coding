-- Migration 0010: outcome labels (docs/features/outcome-labels.md).
-- A session's outcome label (open / adopted / dead_end) as an append-only history: one row per change, the
-- current label is the latest row (v_session_label); 'open' as the latest row means no label. Events made through
-- the API are set_by 'user'; the merge hook writes set_by 'auto' with reason 'merge_used' and the merge's id.
-- A new table only: no ALTER TABLE on existing STRICT tables (see 0007 for why).
-- depends: 0009.commit-link

CREATE TABLE session_label_event (
    event_id    INTEGER PRIMARY KEY,
    session_id  TEXT    NOT NULL,                  -- soft ref session(session_id), like merge
    label       TEXT    NOT NULL CHECK (label IN ('open', 'adopted', 'dead_end')),
    note        TEXT    CHECK (note IS NULL OR length(note) <= 500),
    set_by      TEXT    NOT NULL CHECK (set_by IN ('user', 'auto')),
    reason      TEXT,                              -- auto only: 'merge_used'
    merge_id    INTEGER,                           -- auto only: soft ref merge(merge_id)
    set_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (label <> 'open' OR note IS NULL),
    CHECK ((set_by = 'auto') = (reason IS NOT NULL))
) STRICT;
CREATE INDEX session_label_event_session ON session_label_event (session_id, event_id);

CREATE VIEW v_session_label AS
SELECT e.event_id, e.session_id, e.label, e.note, e.set_by, e.reason, e.merge_id, e.set_at
FROM session_label_event e
WHERE e.event_id = (SELECT max(x.event_id) FROM session_label_event x WHERE x.session_id = e.session_id);

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event'),
       ('commit'), ('commit_file'), ('session_commit'), ('edit_outcome'), ('commit_queue'),
       ('session_label_event');

PRAGMA user_version = 10;
