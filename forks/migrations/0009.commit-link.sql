-- Migration 0009: commit link (docs/features/commit-link.md).
-- The commits of every repository the app has seen, which sessions produced them, and per Edit / Write call
-- whether its text is in a linked commit. Three acquisition methods feed "commit": the agent's own `git commit`
-- output (bash_output), the post-commit hook (hook) and a periodic `git log` scan (scan). New tables only, plus
-- one nullable column on git_repo (ADD COLUMN works on STRICT tables; nothing existing is rewritten).
-- "commit" is an SQL keyword: the table name has to be quoted ("commit") in every statement.
-- depends: 0008.merge-back

ALTER TABLE git_repo ADD COLUMN commit_scanned_at TEXT;   -- last `git log` scan (NULL = never scanned)

CREATE TABLE "commit" (
    commit_id       INTEGER PRIMARY KEY,
    git_repo_id     INTEGER NOT NULL REFERENCES git_repo (git_repo_id) ON DELETE CASCADE,
    sha             TEXT    NOT NULL CHECK (length(sha) BETWEEN 7 AND 40 AND sha NOT GLOB '*[^0-9a-f]*'),
    branch          TEXT,                      -- branch at acquisition (NULL if unknown)
    subject         TEXT,
    body            TEXT,
    author_name     TEXT,
    author_email    TEXT,
    authored_at     TEXT,                      -- ISO 8601 UTC
    committed_at    TEXT,                      -- ISO 8601 UTC
    parents_json    TEXT CHECK (parents_json IS NULL OR json_type(parents_json) = 'array'),
    discovered_via  TEXT    NOT NULL CHECK (discovered_via IN ('bash_output', 'hook', 'scan')),
    discovered_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    enriched        INTEGER NOT NULL DEFAULT 0 CHECK (enriched IN (0, 1)),   -- details filled from `git show`
    UNIQUE (git_repo_id, sha)
) STRICT;
CREATE INDEX commit_time ON "commit" (committed_at);

CREATE TABLE commit_file (
    commit_id   INTEGER NOT NULL REFERENCES "commit" (commit_id) ON DELETE CASCADE,
    path        TEXT    NOT NULL,              -- repo-relative, forward slashes
    change      TEXT    NOT NULL CHECK (change IN ('added', 'modified', 'deleted', 'renamed', 'other')),
    old_path    TEXT,
    additions   INTEGER,
    deletions   INTEGER,
    UNIQUE (commit_id, path)
) STRICT;

CREATE TABLE session_commit (
    session_id     TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    commit_id      INTEGER NOT NULL REFERENCES "commit" (commit_id) ON DELETE CASCADE,
    method         TEXT    NOT NULL CHECK (method IN ('agent_commit', 'content', 'files')),
    tool_call_id   INTEGER REFERENCES tool_call (tool_call_id) ON DELETE SET NULL,   -- the Bash call (agent_commit)
    matched_files  INTEGER NOT NULL DEFAULT 0,
    matched_edits  INTEGER NOT NULL DEFAULT 0,
    linked_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (session_id, commit_id)
) STRICT;
CREATE INDEX session_commit_commit ON session_commit (commit_id);

CREATE TABLE edit_outcome (
    tool_call_id  INTEGER PRIMARY KEY REFERENCES tool_call (tool_call_id) ON DELETE CASCADE,
    commit_id     INTEGER REFERENCES "commit" (commit_id) ON DELETE SET NULL,   -- NULL: no linked commit touches the file
    survived      INTEGER CHECK (survived IN (0, 1)),
    checked_at    TEXT    NOT NULL,
    CHECK ((commit_id IS NULL) = (survived IS NULL))
) STRICT;
CREATE INDEX edit_outcome_commit ON edit_outcome (commit_id);

CREATE TABLE commit_queue (
    queue_id      INTEGER PRIMARY KEY,
    received_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    payload_json  TEXT    NOT NULL CHECK (json_valid(payload_json)),
    status        TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    error         TEXT
) STRICT;
CREATE INDEX commit_queue_status ON commit_queue (status);

CREATE VIEW v_commit AS
SELECT c.*, substr(c.sha, 1, 7) AS short_sha, r.github_slug AS slug, r.common_dir, r.machine_id,
       (SELECT count(*) FROM commit_file f WHERE f.commit_id = c.commit_id)       AS file_count,
       (SELECT count(*) FROM session_commit s WHERE s.commit_id = c.commit_id)    AS session_count
FROM "commit" c
JOIN git_repo r ON r.git_repo_id = c.git_repo_id;

CREATE VIEW v_session_commit AS
SELECT sc.session_id, t.title, sc.commit_id, c.sha, substr(c.sha, 1, 7) AS short_sha, c.branch, c.subject,
       c.committed_at, c.discovered_via, c.git_repo_id, sc.method, sc.tool_call_id, sc.matched_files,
       sc.matched_edits, sc.linked_at
FROM session_commit sc
JOIN "commit" c ON c.commit_id = sc.commit_id
LEFT JOIN v_session_title t ON t.session_id = sc.session_id;

DROP VIEW v_app_tables;
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price'), ('view_event'),
       ('commit'), ('commit_file'), ('session_commit'), ('edit_outcome'), ('commit_queue');

PRAGMA user_version = 9;
