-- Migration 0012: permission approval in the app (docs/features/permission-approval.md).
-- permission_request: one row per tool call a headless run asked about, written by the provider's
-- adapter process (forks/permissions.py decide), answered by the app. permission_rule: what an "Always" answer allows from then on (AUTOINCREMENT:
-- requests keep the rule_id of a deleted rule, so an id must never be handed out again).
-- New tables only: no ALTER TABLE on existing STRICT tables (see 0007 for why).
-- depends: 0011.search-recall

CREATE TABLE permission_request (
    request_id   INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL,                 -- soft ref run(run_id)
    session_id   TEXT    NOT NULL,                 -- soft ref session(session_id)
    tool_name    TEXT    NOT NULL,
    tool_use_id  TEXT,
    input_json   TEXT    NOT NULL CHECK (json_type(input_json) = 'object'),
    status       TEXT    NOT NULL CHECK (status IN ('pending', 'allowed', 'denied', 'timed_out', 'cancelled')),
    decided_by   TEXT    CHECK (decided_by IN ('user', 'rule', 'timeout')),   -- NULL: pending, cancelled
    rule_id      INTEGER,                          -- soft ref permission_rule(rule_id): allowed it, or was created by its "always"
    message      TEXT,                             -- the user's deny message
    timeout_s    INTEGER NOT NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    expires_at   TEXT    NOT NULL,
    answered_at  TEXT                              -- NULL when nobody answered (pending, timed_out, cancelled)
) STRICT;
CREATE INDEX permission_request_session ON permission_request (session_id, request_id);
CREATE INDEX permission_request_pending ON permission_request (request_id) WHERE status = 'pending';

CREATE TABLE permission_rule (
    rule_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT    NOT NULL CHECK (scope IN ('session', 'project')),
    session_id   TEXT,                             -- scope 'session' (soft ref session(session_id))
    directory    TEXT,                             -- scope 'project': the cwd of the run that asked
    tool_name    TEXT    NOT NULL,
    prefix       TEXT,                             -- Bash only; NULL = every call of the tool
    created_from_request_id INTEGER,               -- soft ref permission_request(request_id)
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK ((scope = 'session') = (session_id IS NOT NULL)),
    CHECK ((scope = 'project') = (directory IS NOT NULL)),
    CHECK (prefix IS NULL OR tool_name = 'Bash')
) STRICT;

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event'),
       ('commit'), ('commit_file'), ('session_commit'), ('edit_outcome'), ('commit_queue'),
       ('session_label_event'), ('search_event'), ('permission_request'), ('permission_rule');

PRAGMA user_version = 12;
