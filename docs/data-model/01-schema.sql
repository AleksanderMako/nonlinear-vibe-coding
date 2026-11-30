-- =============================================================================
-- Claude Session Forks: relational model (SQLite >= 3.37, tested on 3.43 CLI
-- and the 3.53 library bundled with the repo's Python 3.14).
--
-- Apply:   sqlite3 forks.db < docs/data-model/01-schema.sql
-- In the app this file is migration 0001 (yoyo-migrations, see 01-design.md);
-- the PRAGMAs below that are per-connection must be repeated on every connect.
--
-- Conventions
--   * Two families of tables:
--       MIRROR tables  - rebuildable from Claude Code's files (~/.claude, project
--                        dirs, /private/tmp/claude-<uid>). Never hand-edited.
--       APP tables     - authoritative, the only copy of the app's own data
--                        (forks, anchors, prompts, runs, presets, preferences).
--     APP tables reference MIRROR rows only through natural keys (session UUID,
--     entry UUID) with DEFERRABLE foreign keys, so a mirror file can be deleted
--     and re-ingested inside one transaction without losing app data.
--   * Timestamps are TEXT, ISO-8601 UTC with milliseconds
--     ('2026-11-30T16:07:16.967Z'), exactly as Claude Code writes them.
--   * Booleans are INTEGER 0/1 with CHECK constraints.
--   * JSON is TEXT with CHECK (json_valid(...)), used only for open-ended
--     payloads (tool input, usage, attachment payloads, unknown keys).
--   * Surrogate INTEGER keys everywhere except `session`, whose key is the
--     Claude Code session UUID (globally unique, minted before the file exists).
-- =============================================================================

PRAGMA foreign_keys = ON;        -- per connection
PRAGMA journal_mode = WAL;       -- persistent: readers never block the ingester
PRAGMA synchronous = NORMAL;     -- per connection; safe with WAL
PRAGMA busy_timeout = 5000;      -- per connection
PRAGMA trusted_schema = ON;      -- per connection; FTS5 triggers are refused when OFF
                                 -- (Apple's sqlite3 CLI defaults to OFF, Python's build to ON)

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Machine and filesystem bookkeeping (MIRROR)
-- -----------------------------------------------------------------------------

-- The computer + OS account whose ~/.claude is mirrored. Usually one row.
CREATE TABLE machine (
    machine_id   INTEGER PRIMARY KEY,
    hostname     TEXT    NOT NULL,
    os_user      TEXT    NOT NULL,
    uid          INTEGER,                         -- 502 -> /private/tmp/claude-502
    home_dir     TEXT    NOT NULL,
    claude_dir   TEXT    NOT NULL,                -- usually <home>/.claude
    tmp_root     TEXT,                            -- /private/tmp/claude-<uid>
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (hostname, os_user)
) STRICT;

-- Every file the ingester reads, with what it needs for incremental, idempotent
-- re-scans: stat fingerprint, how far it has consumed, and content hashes that
-- detect rewrites (a file that changed somewhere before the consumed offset).
CREATE TABLE source_file (
    file_id           INTEGER PRIMARY KEY,
    machine_id        INTEGER NOT NULL REFERENCES machine (machine_id),
    path              TEXT    NOT NULL,
    kind              TEXT    NOT NULL CHECK (kind IN (
                          'transcript',          -- projects/<enc>/<session>.jsonl
                          'subagent_transcript', -- projects/<enc>/<session>/subagents/agent-<id>.jsonl
                          'subagent_meta',       -- .../agent-<id>.meta.json
                          'sessions_index',      -- projects/<enc>/sessions-index.json
                          'history',             -- ~/.claude/history.jsonl
                          'settings',            -- settings.json / settings.local.json
                          'instructions',        -- CLAUDE.md, memory/*.md
                          'process_lock',        -- ~/.claude/sessions/<pid>.json
                          'paste',               -- ~/.claude/paste-cache/<hash>.txt
                          'image',               -- scratchpad images/<n>.png
                          'app_registry',        -- legacy forks.json
                          'app_prompt')),        -- legacy prompts/<id>.txt
    size_bytes        INTEGER CHECK (size_bytes >= 0),
    mtime_ns          INTEGER,
    inode             INTEGER,
    device            INTEGER,
    head_sha256       TEXT,     -- sha256 of the first min(size, 4096) bytes
    tail_sha256       TEXT,     -- sha256 of the <= 4096 bytes ending at ingested_offset
    content_sha256    TEXT,     -- whole-file hash, for small whole-file kinds
    ingested_offset   INTEGER NOT NULL DEFAULT 0 CHECK (ingested_offset >= 0),  -- bytes consumed (always just after a '\n')
    ingested_lines    INTEGER NOT NULL DEFAULT 0 CHECK (ingested_lines >= 0),
    status            TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN (
                          'pending', 'ok', 'missing', 'error', 'conflict')),
    error             TEXT,
    first_seen_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_scanned_at   TEXT,
    last_ingested_at  TEXT,
    CHECK (size_bytes IS NULL OR ingested_offset <= size_bytes OR status IN ('missing', 'conflict')),
    UNIQUE (machine_id, path)
) STRICT;
CREATE INDEX source_file_kind ON source_file (kind, status);

-- Registry of transcript line `type`s seen, and how each is handled. Unknown
-- types are inserted with handling = 'raw' the first time they appear.
CREATE TABLE line_type (
    line_type     TEXT PRIMARY KEY,
    handling      TEXT NOT NULL CHECK (handling IN (
                      'entry',          -- node of the parentUuid tree -> table entry
                      'modeled',        -- parsed into a dedicated table
                      'raw',            -- raw JSON kept in transcript_line.raw
                      'reference_only')),-- bulky; re-read from the file by byte offset
    description   TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

-- Bulky, re-derivable data the ingester deliberately does not copy into the
-- database (it stays readable through transcript_line.byte_offset/byte_length).
-- Measured on the reference machine: these keys were ~85 MB of a 355 MB copy.
CREATE TABLE ingest_omission (
    scope   TEXT NOT NULL CHECK (scope IN ('entry_key', 'attachment_type')),
    name    TEXT NOT NULL,
    reason  TEXT NOT NULL,
    PRIMARY KEY (scope, name)
) STRICT;

-- One row per physical line of a transcript file (main or subagent). line_no is
-- 0-based and counts every physical line, matching the app's legacy `line`.
CREATE TABLE transcript_line (
    line_id      INTEGER PRIMARY KEY,
    file_id      INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    line_no      INTEGER NOT NULL CHECK (line_no >= 0),
    byte_offset  INTEGER NOT NULL CHECK (byte_offset >= 0),
    byte_length  INTEGER NOT NULL CHECK (byte_length >= 0),   -- without the '\n'
    line_type    TEXT    REFERENCES line_type (line_type),    -- NULL: not parseable / no type
    parse_error  TEXT,
    raw          TEXT,     -- verbatim line, only for handling = 'raw' or parse errors
    CHECK (raw IS NULL OR parse_error IS NOT NULL OR json_valid(raw)),
    UNIQUE (file_id, line_no),
    UNIQUE (file_id, byte_offset)
) STRICT;
CREATE INDEX transcript_line_type ON transcript_line (line_type);

-- -----------------------------------------------------------------------------
-- 2. Places: directories, git repositories, Claude Code projects (MIRROR)
-- -----------------------------------------------------------------------------

-- A git repository, identified by its common dir so all worktrees share a row.
CREATE TABLE git_repo (
    git_repo_id  INTEGER PRIMARY KEY,
    machine_id   INTEGER NOT NULL REFERENCES machine (machine_id),
    common_dir   TEXT    NOT NULL,     -- realpath of `git rev-parse --git-common-dir`
    origin_url   TEXT,
    github_slug  TEXT,                 -- 'owner/name', joins pr_link.repository
    checked_at   TEXT,
    UNIQUE (machine_id, common_dir)
) STRICT;
CREATE INDEX git_repo_slug ON git_repo (github_slug);

-- Any real working directory seen (line `cwd`, history `project`, app input).
CREATE TABLE directory (
    directory_id    INTEGER PRIMARY KEY,
    machine_id      INTEGER NOT NULL REFERENCES machine (machine_id),
    path            TEXT    NOT NULL,           -- absolute path as Claude Code recorded it
    claude_encoded  TEXT    NOT NULL,           -- path with every non-alphanumeric char -> '-'
    git_repo_id     INTEGER REFERENCES git_repo (git_repo_id) ON DELETE SET NULL,
    git_toplevel    TEXT,                       -- `git rev-parse --show-toplevel` (worktree root)
    is_worktree     INTEGER CHECK (is_worktree IN (0, 1)),
    exists_on_disk  INTEGER CHECK (exists_on_disk IN (0, 1)),
    checked_at      TEXT,
    UNIQUE (machine_id, path)
) STRICT;
CREATE INDEX directory_encoded ON directory (machine_id, claude_encoded);
CREATE INDEX directory_repo ON directory (git_repo_id);

-- A folder under ~/.claude/projects. Its name is a lossy encoding of the launch
-- directory, so the real directory is resolved separately and the method kept.
CREATE TABLE project (
    project_id    INTEGER PRIMARY KEY,
    machine_id    INTEGER NOT NULL REFERENCES machine (machine_id),
    encoded_name  TEXT    NOT NULL,             -- '-Users-me-Desktop-jw-app'
    dir_path      TEXT    NOT NULL,             -- ~/.claude/projects/<encoded_name>
    directory_id  INTEGER REFERENCES directory (directory_id) ON DELETE SET NULL,
    resolution    TEXT    NOT NULL DEFAULT 'unresolved' CHECK (resolution IN (
                      'sessions_index',   -- sessions-index.json originalPath
                      'transcript_cwd',   -- first cwd whose encoding equals encoded_name
                      'app',              -- the app created it for a new session
                      'ambiguous',        -- several candidate cwds encode to the same name
                      'unresolved')),
    UNIQUE (machine_id, encoded_name)
) STRICT;

-- -----------------------------------------------------------------------------
-- 3. Sessions (MIRROR; the app may insert a placeholder row before the file exists)
-- -----------------------------------------------------------------------------

CREATE TABLE account (
    account_uuid       TEXT PRIMARY KEY,
    organization_uuid  TEXT
) STRICT;

-- A Claude Code session = one main transcript file named <session_id>.jsonl.
CREATE TABLE session (
    session_id           TEXT    PRIMARY KEY CHECK (length(session_id) = 36),
    project_id           INTEGER NOT NULL REFERENCES project (project_id),
    file_id              INTEGER UNIQUE REFERENCES source_file (file_id) ON DELETE SET NULL,  -- NULL until the file exists
    launch_directory_id  INTEGER REFERENCES directory (directory_id),  -- cwd of the first entry (or the app's choice)
    account_uuid         TEXT    REFERENCES account (account_uuid),    -- latest session-owner line
    discovered_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;
CREATE INDEX session_project ON session (project_id);

-- A subagent (Task/Agent tool) transcript. Its lines carry the parent session's
-- sessionId and isSidechain = true; it is keyed by (session, agentId).
CREATE TABLE subagent (
    subagent_id        INTEGER PRIMARY KEY,
    session_id         TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    agent_id           TEXT    NOT NULL,          -- 'a30fff2b0f8b73838' from agent-<id>.jsonl
    file_id            INTEGER UNIQUE REFERENCES source_file (file_id) ON DELETE SET NULL,
    meta_file_id       INTEGER UNIQUE REFERENCES source_file (file_id) ON DELETE SET NULL,
    agent_type         TEXT,                      -- 'Explore', 'web-fetch', ...
    description        TEXT,
    spawn_tool_use_id  TEXT,                      -- toolUseId of the Agent tool_use in the parent
    spawn_depth        INTEGER,
    request_shape      TEXT,                      -- 'foreground' | 'background'
    non_interactive    INTEGER CHECK (non_interactive IN (0, 1)),
    is_builtin         INTEGER CHECK (is_builtin IN (0, 1)),
    picked_model       TEXT,
    finished           INTEGER CHECK (finished IN (0, 1)),
    meta_json          TEXT CHECK (meta_json IS NULL OR json_valid(meta_json)),
    UNIQUE (session_id, agent_id)
) STRICT;
CREATE INDEX subagent_spawn ON subagent (session_id, spawn_tool_use_id);

-- -----------------------------------------------------------------------------
-- 4. Models, responses (one API call), usage and prices (MIRROR + reference data)
-- -----------------------------------------------------------------------------

CREATE TABLE model (
    model_id       INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,         -- 'claude-opus-5-5', '<synthetic>'
    family         TEXT NOT NULL CHECK (family IN ('opus', 'sonnet', 'haiku', 'fable', 'synthetic', 'other')),
    first_seen_at  TEXT
) STRICT;

-- Optional, user-maintained list prices; lets per-response cost be computed.
CREATE TABLE model_price (
    model_id                    INTEGER NOT NULL REFERENCES model (model_id) ON DELETE CASCADE,
    effective_from              TEXT    NOT NULL,
    input_usd_per_mtok          REAL    NOT NULL CHECK (input_usd_per_mtok >= 0),
    output_usd_per_mtok         REAL    NOT NULL CHECK (output_usd_per_mtok >= 0),
    cache_write_5m_usd_per_mtok REAL CHECK (cache_write_5m_usd_per_mtok >= 0),
    cache_write_1h_usd_per_mtok REAL CHECK (cache_write_1h_usd_per_mtok >= 0),
    cache_read_usd_per_mtok     REAL CHECK (cache_read_usd_per_mtok >= 0),
    source                      TEXT,
    PRIMARY KEY (model_id, effective_from)
) STRICT;

-- One model response (API message `msg_...`). Claude Code writes each content
-- block of a response as its own transcript line, all repeating the same usage,
-- so usage lives here exactly once and entries point at it.
CREATE TABLE model_response (
    response_id                  INTEGER PRIMARY KEY,
    file_id                      INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    session_id                   TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    subagent_id                  INTEGER REFERENCES subagent (subagent_id) ON DELETE CASCADE,
    api_message_id               TEXT    NOT NULL,        -- message.id
    request_id                   TEXT,                    -- requestId 'req_...'
    model_id                     INTEGER NOT NULL REFERENCES model (model_id),
    requested_model              TEXT,
    effort                       TEXT,
    stop_reason                  TEXT,
    stop_sequence                TEXT,
    service_tier                 TEXT,
    speed                        TEXT,
    inference_geo                TEXT,
    input_tokens                 INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens                INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_creation_input_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (cache_creation_input_tokens >= 0),
    cache_read_input_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_input_tokens >= 0),
    cache_creation_5m_tokens     INTEGER,
    cache_creation_1h_tokens     INTEGER,
    thinking_tokens              INTEGER,
    web_search_requests          INTEGER,
    web_fetch_requests           INTEGER,
    usage_json                   TEXT CHECK (usage_json IS NULL OR json_valid(usage_json)),
    is_api_error                 INTEGER NOT NULL DEFAULT 0 CHECK (is_api_error IN (0, 1)),
    api_error                    TEXT,                    -- apiError, e.g. 'model_requires_usage_credits'
    api_error_status             INTEGER,                 -- apiErrorStatus, e.g. 429
    error_kind                   TEXT,                    -- error, e.g. 'rate_limit'
    error_details                TEXT,
    first_line_no                INTEGER NOT NULL,        -- first line of the response in its file
    first_timestamp              TEXT    NOT NULL,
    UNIQUE (file_id, api_message_id)
) STRICT;
CREATE INDEX model_response_session ON model_response (session_id, first_timestamp);
CREATE INDEX model_response_model ON model_response (model_id);

-- -----------------------------------------------------------------------------
-- 5. Entries (nodes of the parentUuid tree) and content blocks (MIRROR)
-- -----------------------------------------------------------------------------

-- One transcript line that has a uuid: user, assistant, system, attachment.
-- Shares its primary key with transcript_line (subtype pattern).
CREATE TABLE entry (
    line_id                     INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id                  TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    subagent_id                 INTEGER REFERENCES subagent (subagent_id) ON DELETE CASCADE,  -- NULL = main thread
    uuid                        TEXT    NOT NULL,
    parent_uuid                 TEXT,                 -- parentUuid (tree edge; soft, may dangle in subagent files)
    logical_parent_uuid         TEXT,                 -- logicalParentUuid (compaction boundary)
    entry_type                  TEXT    NOT NULL CHECK (entry_type IN ('user', 'assistant', 'system', 'attachment')),
    role                        TEXT    NOT NULL CHECK (role IN (
                                    'human',            -- a prompt typed or sent via -p
                                    'tool_result',      -- user line whose blocks are all tool_result
                                    'meta',             -- isMeta user line (caveats, image markers)
                                    'command',          -- slash/local command echo
                                    'task_notification',-- background task / peer notifications
                                    'compact_summary',  -- isCompactSummary
                                    'assistant', 'system', 'attachment')),
    subtype                     TEXT,                 -- system.subtype or attachment.type
    timestamp                   TEXT    NOT NULL,
    directory_id                INTEGER REFERENCES directory (directory_id),  -- cwd at this line
    git_branch                  TEXT,                 -- gitBranch at this line ('HEAD' when detached)
    cc_version                  TEXT,                 -- Claude Code version
    entrypoint                  TEXT,                 -- 'cli' | 'sdk-cli' (headless -p) | 'claude-desktop'
    user_type                   TEXT,
    is_sidechain                INTEGER NOT NULL DEFAULT 0 CHECK (is_sidechain IN (0, 1)),
    is_meta                     INTEGER NOT NULL DEFAULT 0 CHECK (is_meta IN (0, 1)),
    is_visible_in_transcript_only INTEGER NOT NULL DEFAULT 0 CHECK (is_visible_in_transcript_only IN (0, 1)),
    prompt_id                   TEXT,                 -- promptId: groups one human turn
    permission_mode             TEXT,
    prompt_source               TEXT,                 -- 'typed' | 'system' | 'sdk' | 'queued'
    turn_origin                 TEXT,                 -- 'human' | 'task_notification' | 'peer' | 'sdk'
    origin_kind                 TEXT,                 -- origin.kind
    response_id                 INTEGER REFERENCES model_response (response_id) ON DELETE CASCADE,
    api_block_index             INTEGER,              -- apiBlockIndex within the response
    thinking_duration_ms        INTEGER,
    duration_ms                 INTEGER,              -- system turn_duration / hooks
    level                       TEXT,                 -- system level
    system_content              TEXT,                 -- system `content` string
    origin_session_id           TEXT,                 -- the line's `session_id` field (process session; see design)
    agent_id                    TEXT,
    slug                        TEXT,
    source_tool_assistant_uuid  TEXT,
    payload_json                TEXT CHECK (payload_json IS NULL OR json_valid(payload_json)),  -- attachment object, compactMetadata, hookInfos, commandRun ...
    extra_json                  TEXT CHECK (extra_json IS NULL OR json_valid(extra_json)),      -- top-level keys not mapped to a column
    omitted                     INTEGER NOT NULL DEFAULT 0 CHECK (omitted IN (0, 1)),            -- some data skipped per ingest_omission
    CHECK ((entry_type = 'assistant') = (role = 'assistant')),
    CHECK (response_id IS NULL OR entry_type = 'assistant'),
    UNIQUE (session_id, uuid)
) STRICT;
CREATE INDEX entry_session_time ON entry (session_id, timestamp);
CREATE INDEX entry_children ON entry (session_id, parent_uuid);
CREATE INDEX entry_session_role ON entry (session_id, role);
CREATE INDEX entry_response ON entry (response_id);
CREATE INDEX entry_prompt ON entry (prompt_id) WHERE prompt_id IS NOT NULL;
CREATE INDEX entry_subagent ON entry (subagent_id) WHERE subagent_id IS NOT NULL;

-- Ordered content of an entry. Strings are normalised to one 'text' block.
-- tool_result blocks whose content is a list get child blocks (parent_block_id).
CREATE TABLE attachment (
    attachment_id  INTEGER PRIMARY KEY,
    sha256         TEXT    NOT NULL UNIQUE,          -- content address of the bytes
    kind           TEXT    NOT NULL CHECK (kind IN ('image', 'text', 'document', 'other')),
    media_type     TEXT    NOT NULL,
    byte_size      INTEGER NOT NULL CHECK (byte_size >= 0),
    width          INTEGER,
    height         INTEGER,
    content        BLOB,                             -- bytes, when stored (inline images, pastes)
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

-- Where copies of an attachment's bytes exist on disk.
CREATE TABLE attachment_location (
    attachment_id   INTEGER NOT NULL REFERENCES attachment (attachment_id) ON DELETE CASCADE,
    path            TEXT    NOT NULL,
    origin          TEXT    NOT NULL CHECK (origin IN ('scratchpad_image', 'paste_cache', 'user_file', 'tool_output')),
    exists_on_disk  INTEGER NOT NULL DEFAULT 1 CHECK (exists_on_disk IN (0, 1)),
    checked_at      TEXT,
    PRIMARY KEY (attachment_id, path)
) STRICT;
CREATE INDEX attachment_location_path ON attachment_location (path);

CREATE TABLE content_block (
    block_id         INTEGER PRIMARY KEY,
    line_id          INTEGER NOT NULL REFERENCES entry (line_id) ON DELETE CASCADE,
    parent_block_id  INTEGER REFERENCES content_block (block_id) ON DELETE CASCADE,
    position         INTEGER NOT NULL CHECK (position >= 0),     -- order within entry (or within parent block)
    block_type       TEXT    NOT NULL CHECK (block_type IN (
                         'text', 'thinking', 'redacted_thinking', 'tool_use', 'server_tool_use',
                         'tool_result', 'tool_reference', 'image', 'document', 'other')),
    text             TEXT,      -- text, thinking, or a tool_result whose content is a string
    signature        TEXT,      -- thinking signature
    tool_use_id      TEXT,      -- tool_use.id / tool_result.tool_use_id
    tool_name        TEXT,
    input_json       TEXT CHECK (input_json IS NULL OR json_valid(input_json)),
    is_error         INTEGER CHECK (is_error IN (0, 1)),
    attachment_id    INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,
    raw_json         TEXT CHECK (raw_json IS NULL OR json_valid(raw_json)),   -- unknown block types / extra keys
    search_text      TEXT GENERATED ALWAYS AS (
                         CASE WHEN block_type IN ('text', 'thinking', 'tool_result') THEN text END) VIRTUAL,
    CHECK (block_type NOT IN ('tool_use', 'tool_result') OR tool_use_id IS NOT NULL),
    CHECK (block_type <> 'image' OR attachment_id IS NOT NULL OR raw_json IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX content_block_order ON content_block (line_id, coalesce(parent_block_id, 0), position);
CREATE INDEX content_block_tool_use ON content_block (tool_use_id) WHERE tool_use_id IS NOT NULL;
CREATE INDEX content_block_attachment ON content_block (attachment_id) WHERE attachment_id IS NOT NULL;

-- '[Image #N: source: /private/tmp/claude-<uid>/.../images/N.png]' markers that
-- Claude Code writes after saving a pasted / stream-json image to disk.
CREATE TABLE image_marker (
    block_id       INTEGER NOT NULL REFERENCES content_block (block_id) ON DELETE CASCADE,
    ordinal        INTEGER NOT NULL CHECK (ordinal >= 0),   -- n-th marker inside the block
    paste_no       INTEGER,                                 -- '#N', matches imagePasteIds
    path           TEXT    NOT NULL,
    attachment_id  INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,  -- NULL while file unread / gone
    PRIMARY KEY (block_id, ordinal)
) STRICT;
CREATE INDEX image_marker_attachment ON image_marker (attachment_id);

-- -----------------------------------------------------------------------------
-- 6. Tools and tool calls (MIRROR)
-- -----------------------------------------------------------------------------

CREATE TABLE tool (
    tool_id     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,        -- 'Bash', 'mcp__slack__slack_read_thread'
    kind        TEXT NOT NULL CHECK (kind IN ('builtin', 'mcp', 'unknown')),
    mcp_server  TEXT,
    mcp_tool    TEXT,
    CHECK ((kind = 'mcp') = (mcp_server IS NOT NULL))
) STRICT;

-- A tool_use block paired with its tool_result block (when present).
CREATE TABLE tool_call (
    tool_call_id           INTEGER PRIMARY KEY,
    session_id             TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    tool_use_id            TEXT    NOT NULL,           -- 'toolu_...'
    tool_id                INTEGER NOT NULL REFERENCES tool (tool_id),
    use_block_id           INTEGER NOT NULL UNIQUE REFERENCES content_block (block_id) ON DELETE CASCADE,
    result_block_id        INTEGER UNIQUE REFERENCES content_block (block_id) ON DELETE SET NULL,
    is_error               INTEGER CHECK (is_error IN (0, 1)),
    interrupted            INTEGER CHECK (interrupted IN (0, 1)),   -- toolUseResult.interrupted
    persisted_output_path  TEXT,                       -- toolUseResult.persistedOutputPath (tool-results/*.txt)
    permission_decision    TEXT,                       -- permissionDecision.decision: 'accept' | 'reject'
    permission_reason      TEXT,                       -- permissionDecision.reasonType
    denial_kind            TEXT,                       -- toolDenialKind
    permission_json        TEXT CHECK (permission_json IS NULL OR json_valid(permission_json)),
    UNIQUE (session_id, tool_use_id)
) STRICT;
CREATE INDEX tool_call_tool ON tool_call (tool_id);

-- -----------------------------------------------------------------------------
-- 7. Session metadata lines (MIRROR). Each row is one transcript line.
-- -----------------------------------------------------------------------------

-- ai-title / custom-title lines (written repeatedly; the latest wins).
CREATE TABLE session_title (
    line_id     INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id  TEXT NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    source      TEXT NOT NULL CHECK (source IN ('ai', 'custom')),
    title       TEXT NOT NULL
) STRICT;
CREATE INDEX session_title_session ON session_title (session_id, source);

-- Latest-wins state lines: mode, permission-mode, last-prompt, tools-used,
-- session-owner, atis-latch. value_json is the line minus type/sessionId.
CREATE TABLE session_state (
    line_id     INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id  TEXT NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    key         TEXT NOT NULL CHECK (key IN ('mode', 'permission-mode', 'last-prompt', 'tools-used', 'session-owner', 'atis-latch')),
    value_json  TEXT NOT NULL CHECK (json_valid(value_json))
) STRICT;
CREATE INDEX session_state_key ON session_state (session_id, key);

-- cost-state lines: cumulative totals for the session, restored on resume and
-- copied into forks (so a fork's totals include its parent's spend up to the cut).
CREATE TABLE cost_snapshot (
    line_id                       INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id                    TEXT NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    total_cost_usd                REAL NOT NULL CHECK (total_cost_usd >= 0),
    total_api_duration_ms         INTEGER,
    total_api_duration_no_retry_ms INTEGER,
    total_tool_duration_ms        INTEGER,
    total_duration_ms             INTEGER,
    lines_added                   INTEGER,
    lines_removed                 INTEGER,
    process_started_at            TEXT,       -- startTime (epoch ms -> ISO)
    has_unknown_model_cost        INTEGER CHECK (has_unknown_model_cost IN (0, 1))
) STRICT;
CREATE INDEX cost_snapshot_session ON cost_snapshot (session_id);

CREATE TABLE cost_snapshot_model (
    line_id                      INTEGER NOT NULL REFERENCES cost_snapshot (line_id) ON DELETE CASCADE,
    model_id                     INTEGER NOT NULL REFERENCES model (model_id),
    input_tokens                 INTEGER,
    output_tokens                INTEGER,
    thinking_tokens              INTEGER,
    cache_read_input_tokens      INTEGER,
    cache_creation_input_tokens  INTEGER,
    web_search_requests          INTEGER,
    cost_usd                     REAL,
    PRIMARY KEY (line_id, model_id)
) STRICT;

CREATE TABLE pr_link (
    line_id     INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id  TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    repository  TEXT    NOT NULL,     -- 'owner/name'
    pr_number   INTEGER NOT NULL,
    url         TEXT    NOT NULL,
    linked_at   TEXT
) STRICT;
CREATE INDEX pr_link_session ON pr_link (session_id);
CREATE INDEX pr_link_pr ON pr_link (repository, pr_number);

-- frame-link lines: published artifacts (pages) produced by a session.
CREATE TABLE artifact_link (
    line_id         INTEGER PRIMARY KEY REFERENCES transcript_line (line_id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    local_path      TEXT,
    url             TEXT,
    title           TEXT,
    artifact_count  INTEGER,
    linked_at       TEXT
) STRICT;
CREATE INDEX artifact_link_session ON artifact_link (session_id);

-- system/compact_boundary entries: context compaction events.
CREATE TABLE compaction (
    line_id              INTEGER PRIMARY KEY REFERENCES entry (line_id) ON DELETE CASCADE,
    trigger              TEXT,          -- 'auto' | 'manual'
    pre_tokens           INTEGER,
    post_tokens          INTEGER,
    duration_ms          INTEGER,
    preserved_head_uuid  TEXT,
    preserved_tail_uuid  TEXT,
    preserved_anchor_uuid TEXT
) STRICT;

-- Mirror of projects/<enc>/sessions-index.json entries (not always present).
CREATE TABLE sessions_index_entry (
    file_id        INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    session_id     TEXT    NOT NULL,      -- soft: the index can list sessions whose file is gone
    full_path      TEXT,
    project_path   TEXT,
    first_prompt   TEXT,
    summary        TEXT,                  -- the AI title
    message_count  INTEGER,
    git_branch     TEXT,
    is_sidechain   INTEGER CHECK (is_sidechain IN (0, 1)),
    created_at     TEXT,
    modified_at    TEXT,
    file_mtime_ms  INTEGER,
    PRIMARY KEY (file_id, session_id)
) STRICT;
CREATE INDEX sessions_index_entry_session ON sessions_index_entry (session_id);

-- -----------------------------------------------------------------------------
-- 8. Other Claude Code files (MIRROR)
-- -----------------------------------------------------------------------------

-- ~/.claude/history.jsonl: every prompt typed in any session.
CREATE TABLE history_prompt (
    history_id    INTEGER PRIMARY KEY,
    file_id       INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    line_no       INTEGER NOT NULL CHECK (line_no >= 0),
    display       TEXT    NOT NULL,
    submitted_at  TEXT    NOT NULL,            -- timestamp (epoch ms -> ISO)
    directory_id  INTEGER REFERENCES directory (directory_id),
    session_id    TEXT,                        -- soft: absent in older lines, session may be gone
    UNIQUE (file_id, line_no)
) STRICT;
CREATE INDEX history_prompt_session ON history_prompt (session_id);
CREATE INDEX history_prompt_time ON history_prompt (submitted_at);

-- pastedContents of a history line: inline text or a paste-cache/<hash>.txt file.
CREATE TABLE history_paste (
    history_id     INTEGER NOT NULL REFERENCES history_prompt (history_id) ON DELETE CASCADE,
    paste_no       INTEGER NOT NULL,
    kind           TEXT    NOT NULL,           -- 'text' (observed), 'image'
    content        TEXT,                       -- inline content
    content_hash   TEXT,                       -- paste-cache key
    attachment_id  INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,
    PRIMARY KEY (history_id, paste_no),
    CHECK (content IS NOT NULL OR content_hash IS NOT NULL)
) STRICT;

-- settings.json at user / project scope (open-ended content kept as JSON).
CREATE TABLE settings_file (
    file_id                  INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    scope                    TEXT NOT NULL CHECK (scope IN ('user', 'user_local', 'project', 'project_local', 'managed', 'remote')),
    directory_id             INTEGER REFERENCES directory (directory_id),   -- project root for project scopes
    content_json             TEXT CHECK (content_json IS NULL OR json_valid(content_json)),
    default_model            TEXT,           -- top-level "model"
    default_permission_mode  TEXT,           -- permissions.defaultMode
    CHECK ((scope IN ('project', 'project_local')) = (directory_id IS NOT NULL))
) STRICT;

-- permissions.allow / deny / ask entries, normalised: 'Bash(find:*)' -> Bash + 'find:*'.
CREATE TABLE permission_rule (
    file_id    INTEGER NOT NULL REFERENCES settings_file (file_id) ON DELETE CASCADE,
    list       TEXT    NOT NULL CHECK (list IN ('allow', 'deny', 'ask')),
    position   INTEGER NOT NULL CHECK (position >= 0),
    rule       TEXT    NOT NULL,
    tool_name  TEXT    NOT NULL,
    specifier  TEXT,
    PRIMARY KEY (file_id, list, position)
) STRICT;
CREATE INDEX permission_rule_tool ON permission_rule (tool_name);

-- CLAUDE.md files and auto-memory files (YAML frontmatter split out).
CREATE TABLE instruction_file (
    file_id            INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    kind               TEXT NOT NULL CHECK (kind IN ('claude_md', 'claude_local_md', 'memory_index', 'memory')),
    project_id         INTEGER REFERENCES project (project_id),        -- memory dirs
    directory_id       INTEGER REFERENCES directory (directory_id),    -- CLAUDE.md location
    name               TEXT,
    description        TEXT,
    memory_type        TEXT,              -- metadata.type: user | feedback | project | reference
    origin_session_id  TEXT,              -- metadata.originSessionId (soft)
    frontmatter_json   TEXT CHECK (frontmatter_json IS NULL OR json_valid(frontmatter_json)),
    body               TEXT NOT NULL,
    CHECK (kind NOT IN ('memory', 'memory_index') OR project_id IS NOT NULL)
) STRICT;

-- Snapshot of ~/.claude/sessions/<pid>.json: Claude Code processes alive now.
-- Secrets in those files (peerToken, socket paths) are deliberately not copied.
CREATE TABLE cc_process (
    file_id            INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    pid                INTEGER NOT NULL,
    session_id         TEXT,              -- soft
    directory_id       INTEGER REFERENCES directory (directory_id),
    kind               TEXT,              -- 'interactive' | ...
    entrypoint         TEXT,
    name               TEXT,
    status             TEXT,              -- 'busy' | 'idle' | ...
    version            TEXT,
    started_at         TEXT,
    status_updated_at  TEXT,
    updated_at         TEXT
) STRICT;
CREATE INDEX cc_process_session ON cc_process (session_id);

-- -----------------------------------------------------------------------------
-- 9. App reference data (APP)
-- -----------------------------------------------------------------------------

CREATE TABLE launch_target (
    target_key       TEXT PRIMARY KEY,
    label            TEXT NOT NULL,
    interactive      INTEGER NOT NULL CHECK (interactive IN (0, 1)),
    supports_images  INTEGER NOT NULL CHECK (supports_images IN (0, 1)),
    position         INTEGER NOT NULL
) STRICT;

CREATE TABLE permission_preset (
    preset_key        TEXT PRIMARY KEY,
    label             TEXT    NOT NULL,
    permission_mode   TEXT CHECK (permission_mode IN ('default', 'auto', 'acceptEdits', 'plan', 'bypassPermissions')),
    skip_permissions  INTEGER NOT NULL DEFAULT 0 CHECK (skip_permissions IN (0, 1)),  -- --dangerously-skip-permissions
    description       TEXT,
    position          INTEGER NOT NULL,
    is_builtin        INTEGER NOT NULL DEFAULT 1 CHECK (is_builtin IN (0, 1)),
    CHECK (NOT (skip_permissions = 1 AND permission_mode IS NOT NULL))
) STRICT;

-- --allowedTools entries of a preset, in order (permission-rule syntax).
CREATE TABLE permission_preset_rule (
    preset_key  TEXT    NOT NULL REFERENCES permission_preset (preset_key) ON DELETE CASCADE,
    position    INTEGER NOT NULL CHECK (position >= 0),
    rule        TEXT    NOT NULL,
    PRIMARY KEY (preset_key, position),
    UNIQUE (preset_key, rule)
) STRICT;

CREATE TABLE app_setting (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL CHECK (json_valid(value_json)),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

-- -----------------------------------------------------------------------------
-- 10. App data: anchors, forks, prompts, runs, preferences (APP)
-- -----------------------------------------------------------------------------

-- A highlighted passage of one message. Offsets are in the message's rendered
-- text (render_version identifies the rendering algorithm they refer to).
CREATE TABLE anchor (
    anchor_id        INTEGER PRIMARY KEY,
    session_id       TEXT    NOT NULL,          -- session whose transcript shows the message
    entry_uuid       TEXT    NOT NULL,
    line_no          INTEGER CHECK (line_no >= 0),  -- physical line at anchoring time (legacy key)
    selection_text   TEXT    NOT NULL CHECK (length(selection_text) BETWEEN 1 AND 2000),
    char_offset      INTEGER CHECK (char_offset >= 0),   -- where the selection started, as reported by the UI
    resolved_start   INTEGER CHECK (resolved_start >= 0),
    resolved_end     INTEGER,
    resolution       TEXT    NOT NULL DEFAULT 'unresolved' CHECK (resolution IN ('unresolved', 'unique', 'nearest', 'not_found')),
    render_version   INTEGER NOT NULL DEFAULT 1,
    resolved_at      TEXT,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (resolved_end IS NULL OR resolved_end >= resolved_start),
    CHECK ((resolution IN ('unique', 'nearest')) = (resolved_start IS NOT NULL)),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (session_id, entry_uuid) REFERENCES entry (session_id, uuid) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX anchor_entry ON anchor (session_id, entry_uuid);

-- A session that continues another session from a cut point.
-- The fork transcript's first `prefix_line_count` lines are copies of the parent.
CREATE TABLE fork (
    session_id            TEXT    PRIMARY KEY,
    parent_session_id     TEXT    NOT NULL,
    cut_entry_uuid        TEXT,                 -- NULL only for legacy forks whose parent is gone
    cut_line_no           INTEGER NOT NULL CHECK (cut_line_no >= 0),   -- physical line in the parent file
    cut_role              TEXT CHECK (cut_role IN ('user', 'assistant')),
    prefix_line_count     INTEGER NOT NULL CHECK (prefix_line_count > 0),
    dropped_tool_use_ids  TEXT CHECK (dropped_tool_use_ids IS NULL OR json_type(dropped_tool_use_ids) = 'array'),
    anchor_id             INTEGER UNIQUE REFERENCES anchor (anchor_id) ON DELETE SET NULL,
    created_by            TEXT    NOT NULL CHECK (created_by IN ('app', 'claude_code', 'detected')),
    created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (parent_session_id <> session_id),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (parent_session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (parent_session_id, cut_entry_uuid) REFERENCES entry (session_id, uuid) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX fork_parent ON fork (parent_session_id, created_at);

-- A prompt the app composed and sent (or handed to a terminal).
CREATE TABLE app_prompt (
    prompt_id          INTEGER PRIMARY KEY,
    session_id         TEXT    NOT NULL,
    kind               TEXT    NOT NULL CHECK (kind IN ('fork_opening', 'new_session', 'thread_follow_up', 'continue')),
    template           TEXT    NOT NULL CHECK (template IN ('fork_quote_v1', 'verbatim')),
    anchor_id          INTEGER REFERENCES anchor (anchor_id) ON DELETE SET NULL,
    question           TEXT    NOT NULL,          -- what the user typed
    composed_text      TEXT    NOT NULL,          -- what Claude received
    prompt_file_path   TEXT,                      -- prompts/<id>.txt for terminal launches
    is_reconstructed   INTEGER NOT NULL DEFAULT 0 CHECK (is_reconstructed IN (0, 1)),  -- migrated, text rebuilt
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK ((kind = 'fork_opening') = (template = 'fork_quote_v1')),
    CHECK (kind <> 'fork_opening' OR anchor_id IS NOT NULL OR is_reconstructed = 1),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX app_prompt_session ON app_prompt (session_id, kind);
CREATE UNIQUE INDEX app_prompt_one_opening ON app_prompt (session_id) WHERE kind IN ('fork_opening', 'new_session');

-- Images (or other files) sent with a prompt, in order.
CREATE TABLE prompt_attachment (
    prompt_id      INTEGER NOT NULL REFERENCES app_prompt (prompt_id) ON DELETE CASCADE,
    position       INTEGER NOT NULL CHECK (position >= 0),
    attachment_id  INTEGER NOT NULL REFERENCES attachment (attachment_id),
    PRIMARY KEY (prompt_id, position)
) STRICT;

-- One invocation of the claude CLI by the app: headless (-p) or a terminal launch.
CREATE TABLE run (
    run_id                   INTEGER PRIMARY KEY,
    run_uuid                 TEXT    NOT NULL UNIQUE,     -- app-minted, stable across rebuilds
    session_id               TEXT    NOT NULL,
    prompt_id                INTEGER REFERENCES app_prompt (prompt_id) ON DELETE SET NULL,  -- NULL: plain resume in a terminal
    launch_target            TEXT    NOT NULL REFERENCES launch_target (target_key),
    session_flag             TEXT    NOT NULL CHECK (session_flag IN ('session-id', 'resume')),  -- --session-id (new) / --resume
    model_requested          TEXT,                        -- --model value; NULL = settings default
    permission_preset        TEXT    NOT NULL REFERENCES permission_preset (preset_key),
    executable               TEXT,
    argv_json                TEXT    NOT NULL CHECK (json_type(argv_json) = 'array'),
    shell_command            TEXT,                        -- terminal launches: the `cd ... && claude ...` line
    cwd_directory_id         INTEGER REFERENCES directory (directory_id),
    input_format             TEXT    NOT NULL DEFAULT 'text' CHECK (input_format IN ('text', 'stream-json')),
    output_format            TEXT    NOT NULL DEFAULT 'text' CHECK (output_format IN ('text', 'json', 'stream-json')),
    stdin_payload            TEXT,                        -- stream-json input, base64 image data replaced by {"$attachment": sha256}
    pid                      INTEGER,
    status                   TEXT    NOT NULL CHECK (status IN (
                                 'starting', 'running', 'succeeded', 'failed', 'killed',
                                 'lost',            -- app restarted while it ran; outcome unknown
                                 'launched',        -- handed to Warp/Terminal; not tracked further
                                 'launch_failed')),
    started_at               TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at                 TEXT,
    exit_code                INTEGER,
    signal                   INTEGER,
    stdout                   TEXT,
    stderr                   TEXT,
    transcript_start_offset  INTEGER CHECK (transcript_start_offset >= 0),  -- transcript size when the run started
    transcript_end_offset    INTEGER,                                       -- transcript size when it ended
    result_subtype           TEXT,     -- stream-json `result` event: 'success' | 'error_max_turns' | ...
    result_is_error          INTEGER CHECK (result_is_error IN (0, 1)),
    result_cost_usd          REAL,
    result_duration_ms       INTEGER,
    result_duration_api_ms   INTEGER,
    result_num_turns         INTEGER,
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK (transcript_end_offset IS NULL OR transcript_end_offset >= transcript_start_offset),
    CHECK (status NOT IN ('succeeded', 'failed', 'killed') OR ended_at IS NOT NULL),
    CHECK (status <> 'succeeded' OR exit_code = 0),
    CHECK (input_format = 'text' OR stdin_payload IS NOT NULL),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX run_session ON run (session_id, started_at);
-- "a run is already in progress for this session" becomes a constraint:
CREATE UNIQUE INDEX run_one_active_per_session ON run (session_id) WHERE status IN ('starting', 'running');

-- Per-session choices the UI remembers ("remembered per thread").
CREATE TABLE session_pref (
    session_id         TEXT PRIMARY KEY,
    model              TEXT,
    permission_preset  TEXT REFERENCES permission_preset (preset_key),
    launch_target      TEXT REFERENCES launch_target (target_key),
    updated_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;

-- -----------------------------------------------------------------------------
-- 11. Full-text search (FTS5, external content, trigger-maintained)
-- -----------------------------------------------------------------------------

CREATE VIRTUAL TABLE content_fts USING fts5 (
    search_text,
    content = 'content_block',
    content_rowid = 'block_id',
    tokenize = "unicode61 remove_diacritics 2 tokenchars '_'",
    prefix = '2 3'
);
CREATE TRIGGER content_block_fts_ai AFTER INSERT ON content_block
WHEN new.search_text IS NOT NULL BEGIN
    INSERT INTO content_fts (rowid, search_text) VALUES (new.block_id, new.search_text);
END;
CREATE TRIGGER content_block_fts_ad AFTER DELETE ON content_block
WHEN old.search_text IS NOT NULL BEGIN
    INSERT INTO content_fts (content_fts, rowid, search_text) VALUES ('delete', old.block_id, old.search_text);
END;
CREATE TRIGGER content_block_fts_au AFTER UPDATE OF block_type, text ON content_block BEGIN
    INSERT INTO content_fts (content_fts, rowid, search_text)
        SELECT 'delete', old.block_id, old.search_text WHERE old.search_text IS NOT NULL;
    INSERT INTO content_fts (rowid, search_text)
        SELECT new.block_id, new.search_text WHERE new.search_text IS NOT NULL;
END;

CREATE VIRTUAL TABLE history_fts USING fts5 (
    display,
    content = 'history_prompt',
    content_rowid = 'history_id',
    tokenize = "unicode61 remove_diacritics 2 tokenchars '_'"
);
CREATE TRIGGER history_prompt_fts_ai AFTER INSERT ON history_prompt BEGIN
    INSERT INTO history_fts (rowid, display) VALUES (new.history_id, new.display);
END;
CREATE TRIGGER history_prompt_fts_ad AFTER DELETE ON history_prompt BEGIN
    INSERT INTO history_fts (history_fts, rowid, display) VALUES ('delete', old.history_id, old.display);
END;
CREATE TRIGGER history_prompt_fts_au AFTER UPDATE OF display ON history_prompt BEGIN
    INSERT INTO history_fts (history_fts, rowid, display) VALUES ('delete', old.history_id, old.display);
    INSERT INTO history_fts (rowid, display) VALUES (new.history_id, new.display);
END;

-- -----------------------------------------------------------------------------
-- 12. Views: derived facts (nothing below is stored)
-- -----------------------------------------------------------------------------

-- Fork ancestry: depth (1 = direct fork of a root) and root session per fork.
CREATE VIEW v_fork_lineage AS
WITH RECURSIVE chain (session_id, ancestor_id, depth) AS (
    SELECT session_id, parent_session_id, 1 FROM fork
    UNION ALL
    SELECT c.session_id, f.parent_session_id, c.depth + 1
    FROM chain c JOIN fork f ON f.session_id = c.ancestor_id
    WHERE c.depth < 64                                   -- guard against corrupt cycles
)
SELECT session_id, ancestor_id AS root_session_id, max(depth) AS depth  -- SQLite bare-column rule: ancestor at max depth
FROM chain GROUP BY session_id;

-- Entries of a session's main transcript, with physical position and whether
-- the line is a copied (inherited) prefix line of a fork.
CREATE VIEW v_main_entry AS
SELECT e.*, l.line_no, l.byte_offset,
       CASE WHEN f.session_id IS NOT NULL AND l.line_no < f.prefix_line_count THEN 1 ELSE 0 END AS inherited
FROM entry e
JOIN transcript_line l ON l.line_id = e.line_id
JOIN session s ON s.session_id = e.session_id AND s.file_id = l.file_id
LEFT JOIN fork f ON f.session_id = e.session_id
WHERE e.subagent_id IS NULL AND e.is_sidechain = 0;

-- What the transcript and thread panels render: human / assistant / tool turns.
CREATE VIEW v_message AS
SELECT m.line_id, m.session_id, m.line_no, m.uuid, m.parent_uuid, m.prompt_id,
       CASE m.role WHEN 'human' THEN 'user' WHEN 'tool_result' THEN 'tool' ELSE m.role END AS ui_role,
       m.role, m.timestamp, m.entrypoint, m.is_meta, m.inherited,
       md.name AS model, r.request_id, r.is_api_error, r.api_error
FROM v_main_entry m
LEFT JOIN model_response r ON r.response_id = m.response_id
LEFT JOIN model md ON md.model_id = r.model_id
WHERE m.entry_type IN ('user', 'assistant');

-- Title candidates per session, and the effective title with its source.
-- Precedence: custom > fork question > latest AI title > sessions-index summary > first prompt.
-- Written as correlated subqueries so `WHERE session_id = ?` is pushed down.
CREATE VIEW v_session_title AS
SELECT session_id,
       coalesce(custom_title, fork_question, ai_title, index_summary, first_prompt) AS title,
       CASE WHEN custom_title  IS NOT NULL THEN 'custom'
            WHEN fork_question IS NOT NULL THEN 'fork_question'
            WHEN ai_title      IS NOT NULL THEN 'ai'
            WHEN index_summary IS NOT NULL THEN 'sessions_index'
            WHEN first_prompt  IS NOT NULL THEN 'first_prompt' END AS source,
       custom_title, fork_question, ai_title, index_summary, first_prompt
FROM (
    SELECT s.session_id,
           (SELECT st.title FROM session_title st JOIN transcript_line l USING (line_id)
             WHERE st.session_id = s.session_id AND st.source = 'custom' ORDER BY l.line_no DESC LIMIT 1) AS custom_title,
           (SELECT p.question FROM app_prompt p JOIN fork f ON f.session_id = p.session_id
             WHERE p.session_id = s.session_id AND p.kind = 'fork_opening' LIMIT 1)                     AS fork_question,
           (SELECT st.title FROM session_title st JOIN transcript_line l USING (line_id)
             WHERE st.session_id = s.session_id AND st.source = 'ai' ORDER BY l.line_no DESC LIMIT 1)     AS ai_title,
           (SELECT i.summary FROM sessions_index_entry i
             WHERE i.session_id = s.session_id AND i.summary <> '' LIMIT 1)                               AS index_summary,
           (SELECT b.text FROM entry e JOIN transcript_line l USING (line_id)
              JOIN content_block b ON b.line_id = e.line_id AND b.parent_block_id IS NULL
                                  AND b.position = 0 AND b.block_type = 'text'
             WHERE e.session_id = s.session_id AND e.role = 'human' AND e.subagent_id IS NULL
             ORDER BY l.line_no LIMIT 1)                                                                  AS first_prompt
    FROM session s
);

-- Leaf of the main thread (last entry in file order): Claude Code resumes from here.
CREATE VIEW v_session_leaf AS
SELECT session_id, line_id AS leaf_line_id, uuid AS leaf_uuid, max(line_no) AS leaf_line_no
FROM v_main_entry GROUP BY session_id;

-- Real branch points (rewind / interrupt-and-resubmit): a parent with more than
-- one human-prompt child. Parallel tool-use fan-out is deliberately excluded.
CREATE VIEW v_branch_point AS
SELECT e.session_id, e.parent_uuid AS branch_uuid, count(*) AS alternatives
FROM entry e
WHERE e.role = 'human' AND e.parent_uuid IS NOT NULL
GROUP BY e.session_id, e.parent_uuid HAVING count(*) > 1;

-- Is anything writing to the session right now?
CREATE VIEW v_session_activity AS
SELECT s.session_id,
       (SELECT r.run_id FROM run r WHERE r.session_id = s.session_id AND r.status IN ('starting', 'running')) AS active_run_id,
       EXISTS (SELECT 1 FROM cc_process p WHERE p.session_id = s.session_id) AS open_in_claude_code,
       (SELECT r.stderr FROM run r WHERE r.session_id = s.session_id ORDER BY r.started_at DESC LIMIT 1) AS last_run_stderr,
       (SELECT r.status FROM run r WHERE r.session_id = s.session_id ORDER BY r.started_at DESC LIMIT 1) AS last_run_status
FROM session s;

-- Session list (sidebar).
CREATE VIEW v_session_list AS
SELECT s.session_id,
       p.encoded_name                                   AS project_encoded,
       d.path                                           AS cwd,
       t.title, t.source                                AS title_source,
       (SELECT max(e.timestamp) FROM entry e WHERE e.session_id = s.session_id) AS last_activity_at,
       (SELECT count(*) FROM entry e WHERE e.session_id = s.session_id AND e.subagent_id IS NULL
                                       AND e.role IN ('human', 'assistant'))    AS message_count,
       f.parent_session_id,
       coalesce(fl.depth, 0)                            AS depth,
       coalesce(fl.root_session_id, s.session_id)       AS root_session_id,
       CASE WHEN f.session_id IS NOT NULL THEN 'fork'
            WHEN EXISTS (SELECT 1 FROM app_prompt ap WHERE ap.session_id = s.session_id AND ap.kind = 'new_session') THEN 'app_new'
            ELSE 'external' END                         AS origin,
       a.active_run_id IS NOT NULL                      AS running,
       a.open_in_claude_code
FROM session s
JOIN project p ON p.project_id = s.project_id
LEFT JOIN directory d ON d.directory_id = s.launch_directory_id
LEFT JOIN v_session_title t ON t.session_id = s.session_id
LEFT JOIN fork f ON f.session_id = s.session_id
LEFT JOIN v_fork_lineage fl ON fl.session_id = s.session_id
LEFT JOIN v_session_activity a ON a.session_id = s.session_id;

-- Tool calls with both halves.
CREATE VIEW v_tool_call AS
SELECT tc.tool_call_id, tc.session_id, tc.tool_use_id, t.name AS tool_name, t.kind AS tool_kind, t.mcp_server,
       ub.input_json, ue.timestamp AS called_at, ue.uuid AS call_entry_uuid,
       rb.text AS result_text, re.timestamp AS result_at, re.uuid AS result_entry_uuid,
       tc.is_error, tc.interrupted, tc.permission_decision, tc.denial_kind, tc.persisted_output_path,
       ue.subagent_id
FROM tool_call tc
JOIN tool t ON t.tool_id = tc.tool_id
JOIN content_block ub ON ub.block_id = tc.use_block_id
JOIN entry ue ON ue.line_id = ub.line_id
LEFT JOIN content_block rb ON rb.block_id = tc.result_block_id
LEFT JOIN entry re ON re.line_id = rb.line_id;

-- Per-response cost from list prices (NULL when no price is known).
CREATE VIEW v_response_cost AS
SELECT r.response_id, r.session_id, r.subagent_id, md.name AS model, r.first_timestamp,
       r.input_tokens, r.output_tokens, r.cache_creation_input_tokens, r.cache_read_input_tokens,
       CASE WHEN f.session_id IS NOT NULL AND r.first_line_no < f.prefix_line_count
                 AND r.file_id = s.file_id THEN 1 ELSE 0 END AS inherited,
       ( r.input_tokens * pr.input_usd_per_mtok
       + r.output_tokens * pr.output_usd_per_mtok
       + coalesce(r.cache_creation_5m_tokens, r.cache_creation_input_tokens - coalesce(r.cache_creation_1h_tokens, 0))
             * coalesce(pr.cache_write_5m_usd_per_mtok, pr.input_usd_per_mtok)
       + coalesce(r.cache_creation_1h_tokens, 0) * coalesce(pr.cache_write_1h_usd_per_mtok, pr.input_usd_per_mtok)
       + r.cache_read_input_tokens * coalesce(pr.cache_read_usd_per_mtok, 0)
       ) / 1e6 AS cost_usd
FROM model_response r
JOIN session s ON s.session_id = r.session_id
JOIN model md ON md.model_id = r.model_id
LEFT JOIN fork f ON f.session_id = r.session_id
LEFT JOIN model_price pr ON pr.model_id = r.model_id
     AND pr.effective_from = (SELECT max(p2.effective_from) FROM model_price p2
                              WHERE p2.model_id = r.model_id AND p2.effective_from <= r.first_timestamp);

-- Claude Code's own cumulative cost per session (latest cost-state line), and
-- the part a fork inherited from its parent (last cost-state inside the prefix).
CREATE VIEW v_session_cost AS
SELECT s.session_id,
       (SELECT c.total_cost_usd FROM cost_snapshot c JOIN transcript_line l USING (line_id)
         WHERE c.session_id = s.session_id ORDER BY l.line_no DESC LIMIT 1)            AS cumulative_cost_usd,
       coalesce((SELECT c.total_cost_usd FROM cost_snapshot c JOIN transcript_line l USING (line_id)
         JOIN fork f ON f.session_id = c.session_id
         WHERE c.session_id = s.session_id AND l.line_no < f.prefix_line_count
         ORDER BY l.line_no DESC LIMIT 1), 0)                                            AS inherited_cost_usd
FROM session s;

-- Chips: threads anchored to a message of a host session, numbered per host.
CREATE VIEW v_chip AS
SELECT a.session_id                     AS host_session_id,
       a.entry_uuid, a.line_no, a.anchor_id, a.selection_text, a.char_offset,
       a.resolved_start, a.resolved_end, a.resolution,
       f.session_id                     AS thread_session_id,
       p.question,
       f.created_at,
       row_number() OVER (PARTITION BY a.session_id ORDER BY f.created_at, f.session_id) AS chip_no,
       EXISTS (SELECT 1 FROM run r WHERE r.session_id = f.session_id AND r.status IN ('starting', 'running')) AS running
FROM fork f
JOIN anchor a ON a.anchor_id = f.anchor_id
LEFT JOIN app_prompt p ON p.session_id = f.session_id AND p.kind = 'fork_opening';

-- Entries produced by an app run (exact, from the transcript byte range it grew).
CREATE VIEW v_run_entry AS
SELECT r.run_id, e.line_id, e.uuid, e.role, e.timestamp
FROM run r
JOIN session s ON s.session_id = r.session_id
JOIN transcript_line l ON l.file_id = s.file_id
     AND l.byte_offset >= r.transcript_start_offset
     AND (r.transcript_end_offset IS NULL OR l.byte_offset < r.transcript_end_offset)
JOIN entry e ON e.line_id = l.line_id
WHERE r.transcript_start_offset IS NOT NULL;

-- Image-marker entries that duplicate an inline image of the same turn
-- (Claude Code records a pasted image twice); the UI hides these.
CREATE VIEW v_redundant_marker_entry AS
SELECT DISTINCT me.line_id
FROM image_marker im
JOIN content_block mb ON mb.block_id = im.block_id
JOIN entry me ON me.line_id = mb.line_id AND me.is_meta = 1
JOIN entry pe ON pe.session_id = me.session_id AND pe.prompt_id = me.prompt_id AND pe.line_id <> me.line_id
JOIN content_block pb ON pb.line_id = pe.line_id AND pb.block_type = 'image' AND pb.attachment_id = im.attachment_id;

-- Tables whose rows are the app's own, authoritative data (for export/backup).
CREATE VIEW v_app_tables (name) AS
VALUES ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_rule'),
       ('launch_target'), ('app_setting'), ('model_price');

-- -----------------------------------------------------------------------------
-- 13. Seed data
-- -----------------------------------------------------------------------------

INSERT INTO line_type (line_type, handling, description) VALUES
    ('user',                      'entry',          'user message, tool results, meta lines'),
    ('assistant',                 'entry',          'one content block of a model response'),
    ('system',                    'entry',          'turn_duration, stop_hook_summary, compact_boundary, local_command ...'),
    ('attachment',                'entry',          'context attachments (environment, reminders, file, ...)'),
    ('ai-title',                  'modeled',        '-> session_title'),
    ('custom-title',              'modeled',        '-> session_title'),
    ('mode',                      'modeled',        '-> session_state'),
    ('permission-mode',           'modeled',        '-> session_state'),
    ('last-prompt',               'modeled',        '-> session_state'),
    ('tools-used',                'modeled',        '-> session_state'),
    ('session-owner',             'modeled',        '-> session_state, account'),
    ('atis-latch',                'modeled',        '-> session_state'),
    ('cost-state',                'modeled',        '-> cost_snapshot, cost_snapshot_model'),
    ('pr-link',                   'modeled',        '-> pr_link'),
    ('frame-link',                'modeled',        '-> artifact_link'),
    ('queue-operation',           'raw',            'prompt queue enqueue/dequeue'),
    ('file-history-snapshot',     'raw',            'checkpoint snapshots for /rewind'),
    ('file-history-delta',        'raw',            'checkpoint file backups'),
    ('artifact-autoreact-ledger', 'raw',            'artifact comment bookkeeping'),
    ('artifact-comment-monitor',  'raw',            'artifact comment bookkeeping'),
    ('api-request',               'raw',            'request parameters per API call'),
    ('api-request-blob',          'reference_only', 'request bodies (bulky)'),
    ('api-request-shape',         'reference_only', 'request shapes (bulky)');

INSERT INTO ingest_omission (scope, name, reason) VALUES
    ('entry_key',       'toolUseResult',           'structured duplicate of the tool_result block; scalars extracted into tool_call'),
    ('entry_key',       'wireToolInputs',          'wire-format duplicate of tool_use inputs'),
    ('entry_key',       'serverClassifierContext', 'auto-mode classifier context; not shown'),
    ('entry_key',       'rendered',                'attachment text as rendered into the prompt; derivable'),
    ('attachment_type', 'prompt_snapshot',         'system prompt snapshot (large)'),
    ('attachment_type', 'skill_listing',           'skill catalogue (large, repeated)'),
    ('attachment_type', 'deferred_tools_delta',    'tool catalogue deltas (large, repeated)'),
    ('attachment_type', 'deferred_tools_record',   'tool catalogue (large, repeated)'),
    ('attachment_type', 'mcp_instructions_delta',  'MCP server instructions (large, repeated)');

INSERT INTO launch_target (target_key, label, interactive, supports_images, position) VALUES
    ('inline',   'Answer in the app', 0, 1, 0),
    ('warp',     'Warp',              1, 0, 1),
    ('terminal', 'Terminal.app',      1, 0, 2);

INSERT INTO permission_preset (preset_key, label, permission_mode, skip_permissions, description, position) VALUES
    ('settings', 'your settings',       NULL,          0, 'pass nothing; read-only questions',                    0),
    ('auto',     'auto',                'auto',        0, 'classifier-based approval as in interactive auto mode', 1),
    ('edits',    'accept file edits',   'acceptEdits', 0, 'edits are fine, shell still needs allow rules',       2),
    ('tools',    'shell + edits + web', 'acceptEdits', 0, 'the thread should actually do work',                  3),
    ('bypass',   'bypass all',          NULL,          1, 'throwaway or sandboxed directories only',             4);

INSERT INTO permission_preset_rule (preset_key, position, rule) VALUES
    ('tools', 0, 'Bash'), ('tools', 1, 'Edit'), ('tools', 2, 'Write'), ('tools', 3, 'MultiEdit'),
    ('tools', 4, 'NotebookEdit'), ('tools', 5, 'WebFetch'), ('tools', 6, 'WebSearch');

PRAGMA user_version = 1;

COMMIT;
