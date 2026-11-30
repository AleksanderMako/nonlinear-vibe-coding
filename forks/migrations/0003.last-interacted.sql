-- Migration 0003: "last interacted" ordering (docs/features/last-interacted-ordering.md).
-- Adds view_event (the app records when the user opens a session on the main screen or
-- as a thread), the views v_session_interaction (own last_interacted_at and its three
-- sources) and v_session_effective (max over the session and all its fork descendants),
-- and adds view_event to the app tables that are exported and restored.
-- PRAGMA user_version = number of the latest migration.
-- depends: 0002.command-titles

-- One "the user opened this session" event. kind: 'main' = opened on the main screen,
-- 'thread' = opened as a thread (chip, nested chip, breadcrumb, BACK). Append-only;
-- the newest row per session is what ordering uses. App data: exported and restored.
CREATE TABLE view_event (
    view_id      INTEGER PRIMARY KEY,
    session_id   TEXT    NOT NULL,
    kind         TEXT    NOT NULL CHECK (kind IN ('main', 'thread')),
    viewed_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    instance_id  TEXT    REFERENCES app_instance (instance_id) ON DELETE SET NULL,
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX view_event_session ON view_event (session_id, viewed_at);

-- A session's own last interaction = the latest of
--   last_message_at: its last main-thread message (a fork's copied prefix excluded:
--                    seq >= fork.inherited_until_seq);
--   last_run_at:     start or end of the app's last run on it (any status);
--   last_view_at:    the last view_event.
-- All are ISO-8601 UTC strings of the same shape, so max() over the text is max() in time.
-- The message lookup walks entry_session_time backwards and stops at the first match.
CREATE VIEW v_session_interaction AS
SELECT session_id, last_message_at, last_run_at, last_view_at,
       (SELECT max(t) FROM (SELECT last_message_at AS t UNION ALL SELECT last_run_at
                            UNION ALL SELECT last_view_at)) AS last_interacted_at
FROM (
    SELECT s.session_id,
           (SELECT e.timestamp FROM entry e
             WHERE e.session_id = s.session_id AND e.thread_key = ''
               AND e.role IN ('human', 'assistant', 'tool_result', 'command', 'task_notification', 'compact_summary')
               AND e.seq >= coalesce(f.inherited_until_seq, 0)
             ORDER BY e.timestamp DESC LIMIT 1)                                         AS last_message_at,
           (SELECT max(coalesce(r.ended_at, r.started_at)) FROM run r
             WHERE r.session_id = s.session_id)                                         AS last_run_at,
           (SELECT max(v.viewed_at) FROM view_event v WHERE v.session_id = s.session_id) AS last_view_at
    FROM session s
    LEFT JOIN fork f ON f.session_id = s.session_id
);

-- effective_last_interacted_at = max(own, every descendant's own) along the fork lineage,
-- to any depth. UNION (not UNION ALL) makes the recursion stop even on a malformed cycle.
CREATE VIEW v_session_effective AS
WITH RECURSIVE
    own AS MATERIALIZED (SELECT session_id, last_interacted_at FROM v_session_interaction),
    below (session_id, descendant_id) AS (
        SELECT session_id, session_id FROM session
        UNION
        SELECT f.parent_session_id, b.descendant_id
        FROM below b JOIN fork f ON f.session_id = b.session_id
    )
SELECT b.session_id,
       (SELECT o.last_interacted_at FROM own o WHERE o.session_id = b.session_id) AS last_interacted_at,
       max(o.last_interacted_at)                                                    AS effective_last_interacted_at
FROM below b
JOIN own o ON o.session_id = b.descendant_id
GROUP BY b.session_id;

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event');

PRAGMA user_version = 3;
