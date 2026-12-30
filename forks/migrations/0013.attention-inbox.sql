-- Migration 0013: attention inbox (docs/features/attention-inbox.md).
-- inbox_dismissal: the user's last dismissal of a session's item of one kind; it hides items not newer than it.
-- Everything else in the inbox is computed on read. A new table only (see 0007 for why).
-- depends: 0012.permission-approval

CREATE TABLE inbox_dismissal (
    session_id    TEXT    NOT NULL,                -- soft ref session(session_id)
    kind          TEXT    NOT NULL CHECK (kind IN ('failed', 'denied', 'finished', 'unshipped')),
    dismissed_at  TEXT    NOT NULL,
    PRIMARY KEY (session_id, kind)
) STRICT;

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event'),
       ('commit'), ('commit_file'), ('session_commit'), ('edit_outcome'), ('commit_queue'),
       ('session_label_event'), ('search_event'), ('permission_request'), ('permission_rule'),
       ('inbox_dismissal');

PRAGMA user_version = 13;
