-- =============================================================================
-- Claude Session Forks: final relational model (stage 3).
-- SQLite >= 3.37 (STRICT). Verified with the macOS sqlite3 CLI 3.43.2 and the
-- 3.53.4 library bundled with the repo's Python 3.14 (see 03-design-final.md §10).
--
-- Apply by hand:   sqlite3 forks.db < docs/data-model/03-schema.sql
-- In the app this is migration 0001 (yoyo-migrations). For yoyo, drop the PRAGMA
-- lines and BEGIN/COMMIT: yoyo wraps each migration in a transaction, and the
-- app's connect() sets the per-connection PRAGMAs (design §11.3).
--
-- Table families
--   CORE       provider-neutral: what any agent tool's transcripts map onto
--              (session, entry, model_response, content_block, tool_call,
--              attachment, titles, costs, ...). No Claude-only names or checks.
--   CC_*       Claude Code extension tables: everything only Claude Code has
--              (encoded project folders, sessions-index, cost-state details,
--              per-line CLI metadata, settings files, live process locks...).
--              They make the archive lossless for this machine.
--   APP        the app's own data: forks, anchors, prompts, runs, presets,
--              preferences, instances.
--
-- Retention: Claude Code deletes transcripts after ~30 days. Rows of deleted
-- files are KEPT (source_file.status = 'missing'), so this database is the
-- archive of those conversations, not a disposable cache. It must be backed up.
--
-- Lifetime rule: every row ingested from a file carries file_id with
-- ON DELETE CASCADE. Re-ingesting a rewritten file = DELETE its source_file row
-- (everything derived from it goes) and ingest again, in one transaction.
-- APP rows reference sessions by key (FK, sessions are never deleted) and
-- entries SOFTLY by native id (no FK), so ingestion can never be blocked by app
-- data; broken references appear in v_orphan_anchor / v_orphan_fork.
--
-- Conventions: timestamps TEXT ISO-8601 UTC with ms ('2026-11-30T16:07:16.967Z');
-- booleans INTEGER 0/1 with CHECK; JSON TEXT with CHECK (json_valid(...)) only
-- for open-ended payloads; INTEGER surrogate keys except session (see below).
-- =============================================================================

PRAGMA auto_vacuum = INCREMENTAL; -- only effective on an empty database
PRAGMA foreign_keys = ON;         -- per connection, outside any transaction
PRAGMA journal_mode = WAL;        -- persistent
PRAGMA synchronous = NORMAL;      -- per connection
PRAGMA busy_timeout = 5000;       -- per connection
PRAGMA trusted_schema = ON;       -- per connection; FTS5 writes from triggers are refused when OFF
                                  -- (macOS sqlite3 CLI defaults OFF, Python's build defaults ON)

BEGIN;

-- =============================================================================
-- CORE 1. Providers, machine, files
-- =============================================================================

-- An agent tool whose sessions the app can read (ingester) and drive (runner).
CREATE TABLE provider (
    provider_key     TEXT PRIMARY KEY CHECK (provider_key GLOB '[a-z]*' AND provider_key NOT GLOB '*[^a-z0-9_]*'),
    label            TEXT NOT NULL,
    vendor           TEXT,                   -- 'anthropic', 'openai', 'google', ...
    data_location    TEXT,                   -- where its files live, for humans
    storage_format   TEXT NOT NULL CHECK (storage_format IN ('jsonl', 'json', 'sqlite', 'markdown', 'other')),
    has_ingester     INTEGER NOT NULL DEFAULT 0 CHECK (has_ingester IN (0, 1)),
    has_runner       INTEGER NOT NULL DEFAULT 0 CHECK (has_runner IN (0, 1)),
    adapter_module   TEXT                    -- python module implementing the adapter
) STRICT;

CREATE TABLE machine (
    machine_id   INTEGER PRIMARY KEY,
    hostname     TEXT    NOT NULL,
    os_user      TEXT    NOT NULL,
    uid          INTEGER,
    home_dir     TEXT    NOT NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (hostname, os_user)
) STRICT;

-- Kinds of files the ingesters read. provider NULL = the app's own files.
CREATE TABLE file_kind (
    kind          TEXT PRIMARY KEY,
    provider      TEXT REFERENCES provider (provider_key),
    incremental   INTEGER NOT NULL CHECK (incremental IN (0, 1)),   -- 1: append-only, read by offset; 0: whole file
    description   TEXT NOT NULL
) STRICT;

-- Every file an ingester reads, with what incremental re-scans need.
-- Deleting a row deletes everything ingested from that file (ON DELETE CASCADE).
CREATE TABLE source_file (
    file_id           INTEGER PRIMARY KEY,
    machine_id        INTEGER NOT NULL REFERENCES machine (machine_id),
    provider          TEXT    REFERENCES provider (provider_key),    -- NULL for the app's own files
    kind              TEXT    NOT NULL REFERENCES file_kind (kind),
    path              TEXT    NOT NULL,
    size_bytes        INTEGER CHECK (size_bytes >= 0),
    mtime_ns          INTEGER,
    inode             INTEGER,
    device            INTEGER,
    head_sha256       TEXT,     -- sha256 of the first min(size, 4096) bytes
    tail_sha256       TEXT,     -- sha256 of the <= 4096 bytes ending at ingested_offset
    content_sha256    TEXT,     -- whole-file hash (non-incremental kinds)
    ingested_offset   INTEGER NOT NULL DEFAULT 0 CHECK (ingested_offset >= 0),  -- always just after a '\n'
    ingested_lines    INTEGER NOT NULL DEFAULT 0 CHECK (ingested_lines >= 0),
    rewrite_count     INTEGER NOT NULL DEFAULT 0 CHECK (rewrite_count >= 0),
    status            TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN (
                          'pending',   -- known, not yet ingested
                          'ok',        -- ingested up to ingested_offset
                          'missing',   -- gone from disk (e.g. Claude Code cleanup); rows kept as archive
                          'error')),   -- last attempt failed (see error); retried next scan
    error             TEXT,
    first_seen_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_scanned_at   TEXT,
    last_ingested_at  TEXT,
    missing_since     TEXT,
    CHECK ((status = 'missing') = (missing_since IS NOT NULL)),
    UNIQUE (machine_id, path)
) STRICT;
CREATE INDEX source_file_kind ON source_file (kind, status);

-- Physical lines of line-oriented (JSONL) files. line_no is 0-based and counts
-- '\n'-terminated lines only. Lets any row be traced back to exact bytes.
CREATE TABLE transcript_line (
    line_id      INTEGER PRIMARY KEY,
    file_id      INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    line_no      INTEGER NOT NULL CHECK (line_no >= 0),
    byte_offset  INTEGER NOT NULL CHECK (byte_offset >= 0),
    byte_length  INTEGER NOT NULL CHECK (byte_length >= 0),   -- without the '\n'
    line_type    TEXT,                                         -- native `type`; see line_type
    parse_error  TEXT,                                         -- also 'duplicate id' etc.
    raw          TEXT,                                         -- verbatim, only for 'raw' types and parse errors
    CHECK (raw IS NULL OR parse_error IS NOT NULL OR json_valid(raw)),
    UNIQUE (file_id, line_no),
    UNIQUE (file_id, byte_offset)
) STRICT;

-- Per provider: native line types and how the ingester handles lines WITHOUT an
-- id (lines with an id always become entries). Unknown types register as 'raw'.
CREATE TABLE line_type (
    provider      TEXT NOT NULL REFERENCES provider (provider_key),
    line_type     TEXT NOT NULL,
    handling      TEXT NOT NULL CHECK (handling IN ('entry', 'modeled', 'raw', 'reference_only')),
    description   TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (provider, line_type)
) STRICT;

-- Bulky, re-derivable data an ingester deliberately does not copy.
CREATE TABLE ingest_omission (
    provider  TEXT NOT NULL REFERENCES provider (provider_key),
    scope     TEXT NOT NULL CHECK (scope IN ('entry_key', 'attachment_type', 'block_key')),
    name      TEXT NOT NULL,
    reason    TEXT NOT NULL,
    PRIMARY KEY (provider, scope, name)
) STRICT;

-- =============================================================================
-- CORE 2. Places
-- =============================================================================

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

CREATE TABLE directory (
    directory_id    INTEGER PRIMARY KEY,
    machine_id      INTEGER NOT NULL REFERENCES machine (machine_id),
    path            TEXT    NOT NULL,
    git_repo_id     INTEGER REFERENCES git_repo (git_repo_id) ON DELETE SET NULL,
    git_toplevel    TEXT,
    is_worktree     INTEGER CHECK (is_worktree IN (0, 1)),
    exists_on_disk  INTEGER CHECK (exists_on_disk IN (0, 1)),
    checked_at      TEXT,
    UNIQUE (machine_id, path)
) STRICT;
CREATE INDEX directory_repo ON directory (git_repo_id);

-- =============================================================================
-- CORE 3. Sessions, threads, models, responses
-- =============================================================================

-- A conversation of one provider. session_id is the app-wide key:
--   * claude_code: the native session UUID itself (stable in file names, CLI
--     flags, forks.json, URLs);
--   * any other provider: uuid5(APP_NAMESPACE, provider || ':' || native_session_id),
--     deterministic, so ids of different tools can never collide and an export
--     restores to the same keys.
-- Rows are never deleted (not even when the transcript is), which is what lets
-- app tables keep hard foreign keys to this table.
CREATE TABLE session (
    session_id           TEXT    PRIMARY KEY CHECK (length(session_id) = 36),
    provider             TEXT    NOT NULL REFERENCES provider (provider_key),
    native_session_id    TEXT    NOT NULL,
    file_id              INTEGER UNIQUE REFERENCES source_file (file_id) ON DELETE SET NULL,  -- main transcript; NULL until it exists / while re-ingesting
    launch_directory_id  INTEGER REFERENCES directory (directory_id),
    discovered_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (provider <> 'claude_code' OR session_id = native_session_id),
    UNIQUE (provider, native_session_id)
) STRICT;

-- A side thread inside a session run by a sub-agent (Claude Code: Task/Agent
-- subagents in their own files). Provider-specific metadata in meta_json.
CREATE TABLE subagent (
    subagent_id      INTEGER PRIMARY KEY,
    session_id       TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    native_agent_id  TEXT    NOT NULL CHECK (native_agent_id <> ''),
    file_id          INTEGER UNIQUE REFERENCES source_file (file_id) ON DELETE SET NULL,
    agent_type       TEXT,
    description      TEXT,
    spawn_call_id    TEXT,          -- native id of the tool call that started it
    meta_json        TEXT CHECK (meta_json IS NULL OR json_valid(meta_json)),
    UNIQUE (session_id, native_agent_id)
) STRICT;
CREATE INDEX subagent_spawn ON subagent (session_id, spawn_call_id);

CREATE TABLE model (
    model_id       INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,   -- as reported: 'claude-opus-5-5', '<synthetic>', 'gpt-5'
    vendor         TEXT,
    family         TEXT,                   -- 'opus', 'sonnet', 'haiku', 'fable', 'synthetic', ... (free)
    first_seen_at  TEXT
) STRICT;

CREATE TABLE model_price (
    model_id                 INTEGER NOT NULL REFERENCES model (model_id) ON DELETE CASCADE,
    effective_from           TEXT    NOT NULL,
    input_usd_per_mtok       REAL    NOT NULL CHECK (input_usd_per_mtok >= 0),
    output_usd_per_mtok      REAL    NOT NULL CHECK (output_usd_per_mtok >= 0),
    cache_write_usd_per_mtok REAL CHECK (cache_write_usd_per_mtok >= 0),
    cache_read_usd_per_mtok  REAL CHECK (cache_read_usd_per_mtok >= 0),
    source                   TEXT,
    PRIMARY KEY (model_id, effective_from)
) STRICT;

-- One model call (a "generation"). Claude Code writes one line per content
-- block and repeats usage on each; early lines carry STREAMING PARTIALS
-- (output_tokens 7, 7, 7, 827; stop_reason NULL). Upsert: identity and first_*
-- from the first part, usage/stop/error fields overwritten by every later part
-- (last part wins).
CREATE TABLE model_response (
    response_id         INTEGER PRIMARY KEY,
    file_id             INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    session_id          TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    subagent_id         INTEGER REFERENCES subagent (subagent_id) ON DELETE CASCADE,
    native_message_id   TEXT    NOT NULL,     -- claude: message.id 'msg_...'
    request_id          TEXT,
    model_id            INTEGER NOT NULL REFERENCES model (model_id),
    requested_model     TEXT,
    stop_reason         TEXT,
    input_tokens        INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens       INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    reasoning_tokens    INTEGER,
    usage_json          TEXT CHECK (usage_json IS NULL OR json_valid(usage_json)),   -- provider's full usage object
    is_error            INTEGER NOT NULL DEFAULT 0 CHECK (is_error IN (0, 1)),
    error_kind          TEXT,
    error_status        INTEGER,               -- HTTP-like status, e.g. 429
    error_message       TEXT,
    first_seq           INTEGER NOT NULL,
    last_seq            INTEGER NOT NULL,
    part_count          INTEGER NOT NULL DEFAULT 1 CHECK (part_count >= 1),
    first_timestamp     TEXT    NOT NULL,
    CHECK (last_seq >= first_seq),
    UNIQUE (file_id, native_message_id)
) STRICT;
CREATE INDEX model_response_session ON model_response (session_id, first_timestamp);
CREATE INDEX model_response_model ON model_response (model_id);

-- =============================================================================
-- CORE 4. Entries, content, attachments, tools
-- =============================================================================

-- One node of a session's message tree (Claude Code: a transcript line with a
-- uuid). thread_key = '' for the main thread, the subagent's native id
-- otherwise. seq orders entries within their file (claude: physical line_no).
CREATE TABLE entry (
    entry_id                  INTEGER PRIMARY KEY,
    file_id                   INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq                       INTEGER NOT NULL CHECK (seq >= 0),
    session_id                TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    subagent_id               INTEGER REFERENCES subagent (subagent_id) ON DELETE CASCADE,
    thread_key                TEXT    NOT NULL DEFAULT '',
    native_id                 TEXT    NOT NULL,
    parent_native_id          TEXT,          -- tree edge (soft; may point outside a subagent file)
    logical_parent_native_id  TEXT,          -- continuation across a context compaction
    native_type               TEXT    NOT NULL,   -- provider's own type ('user', 'assistant', 'system', ...)
    native_subtype            TEXT,
    role                      TEXT    NOT NULL CHECK (role IN (
                                  'human',             -- a prompt from the user (typed or via the app)
                                  'subagent_prompt',   -- the prompt a sub-agent was started with
                                  'assistant',         -- model output
                                  'tool_result',       -- results of tool calls fed back to the model
                                  'meta',              -- hidden/auxiliary user-side lines
                                  'command',           -- slash / local command echo
                                  'task_notification', -- background task / peer notifications
                                  'compact_summary',   -- summary produced by context compaction
                                  'system',            -- tool-emitted events
                                  'context',           -- context the tool injected (claude: attachment lines)
                                  'other')),           -- unknown type with an id
    timestamp                 TEXT    NOT NULL,
    directory_id              INTEGER REFERENCES directory (directory_id),   -- working dir at this entry
    git_branch                TEXT,
    turn_id                   TEXT,          -- groups one user turn (claude: promptId)
    response_id               INTEGER REFERENCES model_response (response_id) ON DELETE CASCADE,
    payload_json              TEXT CHECK (payload_json IS NULL OR json_valid(payload_json)),  -- type-specific open payload
    extra_json                TEXT CHECK (extra_json IS NULL OR json_valid(extra_json)),      -- unmapped native keys
    omitted                   INTEGER NOT NULL DEFAULT 0 CHECK (omitted IN (0, 1)),            -- data skipped per ingest_omission
    CHECK (response_id IS NULL OR role = 'assistant'),
    CHECK ((subagent_id IS NULL) = (thread_key = '')),
    UNIQUE (file_id, seq),
    UNIQUE (session_id, thread_key, native_id)
) STRICT;
CREATE INDEX entry_session_time ON entry (session_id, thread_key, timestamp);
CREATE INDEX entry_children ON entry (session_id, thread_key, parent_native_id);
CREATE INDEX entry_session_role ON entry (session_id, role);
CREATE INDEX entry_response ON entry (response_id);
CREATE INDEX entry_turn ON entry (turn_id) WHERE turn_id IS NOT NULL;
CREATE INDEX entry_subagent ON entry (subagent_id) WHERE subagent_id IS NOT NULL;

CREATE TABLE attachment (
    attachment_id  INTEGER PRIMARY KEY,
    sha256         TEXT    NOT NULL UNIQUE,
    kind           TEXT    NOT NULL CHECK (kind IN ('image', 'text', 'document', 'other')),
    media_type     TEXT    NOT NULL,
    byte_size      INTEGER NOT NULL CHECK (byte_size >= 0),
    width          INTEGER,
    height         INTEGER,
    content        BLOB,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (content IS NULL OR length(content) = byte_size)
) STRICT;

CREATE TABLE attachment_location (
    attachment_id   INTEGER NOT NULL REFERENCES attachment (attachment_id) ON DELETE CASCADE,
    path            TEXT    NOT NULL,
    origin          TEXT    NOT NULL CHECK (origin IN ('scratch_image', 'paste_cache', 'user_file', 'tool_output')),
    exists_on_disk  INTEGER NOT NULL DEFAULT 1 CHECK (exists_on_disk IN (0, 1)),
    checked_at      TEXT,
    PRIMARY KEY (attachment_id, path)
) STRICT;
CREATE INDEX attachment_location_path ON attachment_location (path);

-- Ordered content of an entry. A string content becomes one 'text' block.
-- tool_result blocks with list content have child blocks; their own text is
-- NULL (v_block folds children back in).
CREATE TABLE content_block (
    block_id         INTEGER PRIMARY KEY,
    entry_id         INTEGER NOT NULL REFERENCES entry (entry_id) ON DELETE CASCADE,
    parent_block_id  INTEGER REFERENCES content_block (block_id) ON DELETE CASCADE,
    position         INTEGER NOT NULL CHECK (position >= 0),
    block_type       TEXT    NOT NULL CHECK (block_type IN (
                         'text', 'thinking', 'redacted_thinking',
                         'tool_call',          -- model asks for a tool (claude: tool_use)
                         'server_tool_call',   -- tool executed by the provider (claude: server_tool_use)
                         'tool_result', 'tool_reference', 'image', 'document', 'other')),
    text             TEXT,
    call_id          TEXT,      -- native tool-call id on tool_call / tool_result blocks
    tool_name        TEXT,
    input_json       TEXT CHECK (input_json IS NULL OR json_valid(input_json)),
    is_error         INTEGER CHECK (is_error IN (0, 1)),
    attachment_id    INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,
    raw_json         TEXT CHECK (raw_json IS NULL OR json_valid(raw_json)),
    CHECK (block_type NOT IN ('tool_call', 'tool_result') OR call_id IS NOT NULL),
    CHECK (block_type <> 'image' OR attachment_id IS NOT NULL OR raw_json IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX content_block_order ON content_block (entry_id, coalesce(parent_block_id, 0), position);
CREATE INDEX content_block_parent ON content_block (parent_block_id) WHERE parent_block_id IS NOT NULL;
CREATE INDEX content_block_call ON content_block (call_id) WHERE call_id IS NOT NULL;
CREATE INDEX content_block_attachment ON content_block (attachment_id) WHERE attachment_id IS NOT NULL;

-- Searchable text, one row per searchable block, cleaned at ingest (provider
-- boilerplate such as <system-reminder> stripped). 'prompt', 'reply' and
-- 'thinking' always; 'tool_output' only when app_setting index_tool_output.
CREATE TABLE search_doc (
    block_id  INTEGER PRIMARY KEY REFERENCES content_block (block_id) ON DELETE CASCADE,
    kind      TEXT NOT NULL CHECK (kind IN ('prompt', 'reply', 'thinking', 'tool_output')),
    body      TEXT NOT NULL CHECK (body <> '')
) STRICT;

CREATE TABLE tool (
    tool_id     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,      -- 'Bash', 'mcp__slack__slack_read_thread'
    kind        TEXT NOT NULL CHECK (kind IN ('builtin', 'mcp', 'unknown')),
    mcp_server  TEXT,
    mcp_tool    TEXT,
    CHECK ((kind = 'mcp') = (mcp_server IS NOT NULL))
) STRICT;

-- A tool_call block paired with its tool_result block (when present).
CREATE TABLE tool_call (
    tool_call_id         INTEGER PRIMARY KEY,
    session_id           TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    thread_key           TEXT    NOT NULL DEFAULT '',
    call_id              TEXT    NOT NULL,
    tool_id              INTEGER NOT NULL REFERENCES tool (tool_id),
    call_block_id        INTEGER NOT NULL UNIQUE REFERENCES content_block (block_id) ON DELETE CASCADE,
    result_block_id      INTEGER UNIQUE REFERENCES content_block (block_id) ON DELETE SET NULL,
    is_error             INTEGER CHECK (is_error IN (0, 1)),
    interrupted          INTEGER CHECK (interrupted IN (0, 1)),
    output_path          TEXT,          -- large output persisted to a file by the tool
    approval             TEXT CHECK (approval IN ('accepted', 'rejected')),
    approval_reason      TEXT,          -- why (claude: permissionDecision.reasonType / toolDenialKind)
    approval_json        TEXT CHECK (approval_json IS NULL OR json_valid(approval_json)),
    UNIQUE (session_id, thread_key, call_id)
) STRICT;
CREATE INDEX tool_call_tool ON tool_call (tool_id);

-- =============================================================================
-- CORE 5. Session-level facts reported by the tool (one row per report)
-- =============================================================================

CREATE TABLE session_title (
    title_id    INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    session_id  TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    source      TEXT    NOT NULL CHECK (source IN ('ai', 'custom', 'provider_summary')),
    title       TEXT    NOT NULL,
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX session_title_session ON session_title (session_id, source, seq);

-- Provider-reported cumulative cost of a session (claude: cost-state lines;
-- restored on resume and copied into forks, so a fork's figure includes its
-- parent's spend up to the cut).
CREATE TABLE cost_snapshot (
    snapshot_id          INTEGER PRIMARY KEY,
    file_id              INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq                  INTEGER NOT NULL,
    session_id           TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    total_cost_usd       REAL    NOT NULL CHECK (total_cost_usd >= 0),
    api_duration_ms      INTEGER,
    tool_duration_ms     INTEGER,
    wall_duration_ms     INTEGER,
    lines_added          INTEGER,
    lines_removed        INTEGER,
    process_started_at   TEXT,
    extra_json           TEXT CHECK (extra_json IS NULL OR json_valid(extra_json)),
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX cost_snapshot_session ON cost_snapshot (session_id, seq);

CREATE TABLE cost_snapshot_model (
    snapshot_id         INTEGER NOT NULL REFERENCES cost_snapshot (snapshot_id) ON DELETE CASCADE,
    model_id            INTEGER NOT NULL REFERENCES model (model_id),
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    reasoning_tokens    INTEGER,
    cache_read_tokens   INTEGER,
    cache_write_tokens  INTEGER,
    cost_usd            REAL,
    PRIMARY KEY (snapshot_id, model_id)
) STRICT;

CREATE TABLE pr_link (
    pr_link_id  INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    session_id  TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    repository  TEXT    NOT NULL,
    pr_number   INTEGER NOT NULL,
    url         TEXT    NOT NULL,
    linked_at   TEXT,
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX pr_link_session ON pr_link (session_id);
CREATE INDEX pr_link_pr ON pr_link (repository, pr_number);

-- A context-compaction event (an entry with role 'system').
CREATE TABLE compaction (
    entry_id                  INTEGER PRIMARY KEY REFERENCES entry (entry_id) ON DELETE CASCADE,
    trigger                   TEXT,
    pre_tokens                INTEGER,
    post_tokens               INTEGER,
    duration_ms               INTEGER,
    preserved_head_native_id  TEXT,
    preserved_tail_native_id  TEXT
) STRICT;

-- Prompt history across sessions (claude: ~/.claude/history.jsonl).
CREATE TABLE history_prompt (
    history_id    INTEGER PRIMARY KEY,
    file_id       INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL CHECK (seq >= 0),
    provider      TEXT    NOT NULL REFERENCES provider (provider_key),
    display       TEXT    NOT NULL,
    submitted_at  TEXT    NOT NULL,
    directory_id  INTEGER REFERENCES directory (directory_id),
    native_session_id TEXT,           -- soft: often refers to sessions whose files are gone
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX history_prompt_session ON history_prompt (provider, native_session_id);
CREATE INDEX history_prompt_time ON history_prompt (submitted_at);

CREATE TABLE history_paste (
    history_id     INTEGER NOT NULL REFERENCES history_prompt (history_id) ON DELETE CASCADE,
    paste_no       INTEGER NOT NULL,
    kind           TEXT    NOT NULL,
    content        TEXT,
    content_hash   TEXT,
    attachment_id  INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,
    PRIMARY KEY (history_id, paste_no),
    CHECK (content IS NOT NULL OR content_hash IS NOT NULL)
) STRICT;

-- Instruction and memory files (CLAUDE.md, AGENTS.md, GEMINI.md, auto-memory).
-- Frontmatter parsed leniently (YAML, then `key: value` fallback, then none).
CREATE TABLE instruction_file (
    file_id             INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    provider            TEXT NOT NULL REFERENCES provider (provider_key),
    kind                TEXT NOT NULL CHECK (kind IN ('user_instructions', 'project_instructions',
                                                    'local_instructions', 'memory_index', 'memory')),
    directory_id        INTEGER REFERENCES directory (directory_id),
    name                TEXT,
    description         TEXT,
    memory_type         TEXT,
    origin_native_session_id TEXT,    -- soft
    frontmatter_json    TEXT CHECK (frontmatter_json IS NULL OR json_valid(frontmatter_json)),
    frontmatter_parser  TEXT NOT NULL CHECK (frontmatter_parser IN ('yaml', 'lenient', 'none')),
    body                TEXT NOT NULL
) STRICT;

-- =============================================================================
-- CC. Claude Code extension tables (provider-specific; lossless archive)
-- =============================================================================

-- A folder under ~/.claude/projects (lossy encoding of the launch directory).
CREATE TABLE cc_project (
    cc_project_id  INTEGER PRIMARY KEY,
    machine_id     INTEGER NOT NULL REFERENCES machine (machine_id),
    encoded_name   TEXT    NOT NULL,
    dir_path       TEXT    NOT NULL,
    directory_id   INTEGER REFERENCES directory (directory_id) ON DELETE SET NULL,
    resolution     TEXT    NOT NULL DEFAULT 'unresolved' CHECK (resolution IN (
                       'sessions_index', 'transcript_cwd', 'app', 'ambiguous', 'unresolved')),
    UNIQUE (machine_id, encoded_name)
) STRICT;

CREATE TABLE cc_account (
    account_uuid       TEXT PRIMARY KEY,
    organization_uuid  TEXT
) STRICT;

CREATE TABLE cc_session (
    session_id     TEXT PRIMARY KEY REFERENCES session (session_id) ON DELETE CASCADE,
    cc_project_id  INTEGER NOT NULL REFERENCES cc_project (cc_project_id),
    account_uuid   TEXT REFERENCES cc_account (account_uuid)
) STRICT;
CREATE INDEX cc_session_project ON cc_session (cc_project_id);

-- Per-line Claude Code metadata of an entry.
CREATE TABLE cc_entry (
    entry_id                       INTEGER PRIMARY KEY REFERENCES entry (entry_id) ON DELETE CASCADE,
    cc_version                     TEXT,
    entrypoint                     TEXT,     -- 'cli' | 'sdk-cli' (headless -p) | 'claude-desktop'
    user_type                      TEXT,
    is_sidechain                   INTEGER NOT NULL DEFAULT 0 CHECK (is_sidechain IN (0, 1)),
    is_meta                        INTEGER NOT NULL DEFAULT 0 CHECK (is_meta IN (0, 1)),
    is_visible_in_transcript_only  INTEGER NOT NULL DEFAULT 0 CHECK (is_visible_in_transcript_only IN (0, 1)),
    permission_mode                TEXT,
    prompt_source                  TEXT,
    turn_origin                    TEXT,
    origin_kind                    TEXT,
    api_block_index                INTEGER,
    thinking_duration_ms           INTEGER,
    duration_ms                    INTEGER,
    level                          TEXT,
    system_content                 TEXT,
    origin_session_id              TEXT,     -- snake_case `session_id` on the line (uninterpreted)
    agent_id                       TEXT,
    slug                           TEXT,
    source_tool_assistant_uuid     TEXT
) STRICT;

-- Anthropic-specific usage details of a response.
CREATE TABLE cc_response (
    response_id              INTEGER PRIMARY KEY REFERENCES model_response (response_id) ON DELETE CASCADE,
    effort                   TEXT,
    service_tier             TEXT,
    speed                    TEXT,
    inference_geo            TEXT,
    stop_sequence            TEXT,
    cache_write_5m_tokens    INTEGER,
    cache_write_1h_tokens    INTEGER,
    web_search_requests      INTEGER,
    web_fetch_requests       INTEGER,
    api_error                TEXT      -- apiError, e.g. 'model_requires_usage_credits'
) STRICT;

-- Latest-wins state lines: mode, permission-mode, last-prompt, tools-used,
-- session-owner, atis-latch.
CREATE TABLE cc_session_state (
    state_id    INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    session_id  TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    key         TEXT    NOT NULL,
    value_json  TEXT    NOT NULL CHECK (json_valid(value_json)),
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX cc_session_state_key ON cc_session_state (session_id, key, seq);

-- frame-link lines: published artifacts.
CREATE TABLE cc_artifact_link (
    artifact_link_id  INTEGER PRIMARY KEY,
    file_id           INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    seq               INTEGER NOT NULL,
    session_id        TEXT    NOT NULL REFERENCES session (session_id) ON DELETE CASCADE,
    local_path        TEXT,
    url               TEXT,
    title             TEXT,
    artifact_count    INTEGER,
    linked_at         TEXT,
    UNIQUE (file_id, seq)
) STRICT;
CREATE INDEX cc_artifact_link_session ON cc_artifact_link (session_id);

CREATE TABLE cc_sessions_index_entry (
    file_id            INTEGER NOT NULL REFERENCES source_file (file_id) ON DELETE CASCADE,
    native_session_id  TEXT    NOT NULL,      -- soft
    full_path          TEXT,
    project_path       TEXT,
    first_prompt       TEXT,
    summary            TEXT,
    message_count      INTEGER,
    git_branch         TEXT,
    is_sidechain       INTEGER CHECK (is_sidechain IN (0, 1)),
    created_at         TEXT,
    modified_at        TEXT,
    file_mtime_ms      INTEGER,
    PRIMARY KEY (file_id, native_session_id)
) STRICT;
CREATE INDEX cc_sessions_index_entry_session ON cc_sessions_index_entry (native_session_id);

-- '[Image #N: source: /private/tmp/claude-<uid>/.../images/N.png]' markers.
CREATE TABLE cc_image_marker (
    block_id       INTEGER NOT NULL REFERENCES content_block (block_id) ON DELETE CASCADE,
    ordinal        INTEGER NOT NULL CHECK (ordinal >= 0),
    paste_no       INTEGER,
    path           TEXT    NOT NULL,
    attachment_id  INTEGER REFERENCES attachment (attachment_id) ON DELETE SET NULL,
    PRIMARY KEY (block_id, ordinal)
) STRICT;
CREATE INDEX cc_image_marker_attachment ON cc_image_marker (attachment_id);

CREATE TABLE cc_settings_file (
    file_id                  INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    scope                    TEXT NOT NULL CHECK (scope IN ('user', 'user_local', 'project', 'project_local', 'managed', 'remote')),
    directory_id             INTEGER REFERENCES directory (directory_id),
    content_json             TEXT CHECK (content_json IS NULL OR json_valid(content_json)),
    default_model            TEXT,
    default_permission_mode  TEXT,
    cleanup_period_days      INTEGER,
    CHECK ((scope IN ('project', 'project_local')) = (directory_id IS NOT NULL))
) STRICT;

CREATE TABLE cc_permission_rule (
    file_id    INTEGER NOT NULL REFERENCES cc_settings_file (file_id) ON DELETE CASCADE,
    list       TEXT    NOT NULL CHECK (list IN ('allow', 'deny', 'ask')),
    position   INTEGER NOT NULL CHECK (position >= 0),
    rule       TEXT    NOT NULL,
    tool_name  TEXT    NOT NULL,
    specifier  TEXT,
    PRIMARY KEY (file_id, list, position)
) STRICT;
CREATE INDEX cc_permission_rule_tool ON cc_permission_rule (tool_name);

-- Snapshot of ~/.claude/sessions/<pid>.json (secrets not copied).
CREATE TABLE cc_process (
    file_id            INTEGER PRIMARY KEY REFERENCES source_file (file_id) ON DELETE CASCADE,
    pid                INTEGER NOT NULL,
    proc_start         TEXT,
    pid_domain         TEXT,
    session_id         TEXT,              -- soft
    directory_id       INTEGER REFERENCES directory (directory_id),
    kind               TEXT,
    entrypoint         TEXT,
    name               TEXT,
    name_source        TEXT,
    status             TEXT,
    version            TEXT,
    started_at         TEXT,
    status_updated_at  TEXT,
    updated_at         TEXT
) STRICT;
CREATE INDEX cc_process_session ON cc_process (session_id);

-- =============================================================================
-- APP 1. Instances, reference data
-- =============================================================================

-- One running copy of the app (window, --browser, or server.py); heartbeats.
CREATE TABLE app_instance (
    instance_id      TEXT    PRIMARY KEY CHECK (length(instance_id) = 36),
    machine_id       INTEGER NOT NULL REFERENCES machine (machine_id),
    pid              INTEGER NOT NULL,
    proc_started_at  TEXT    NOT NULL,
    entrypoint       TEXT    NOT NULL,
    port             INTEGER,
    started_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    heartbeat_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    stopped_at       TEXT
) STRICT;

CREATE TABLE launch_target (
    target_key       TEXT PRIMARY KEY,
    label            TEXT NOT NULL,
    interactive      INTEGER NOT NULL CHECK (interactive IN (0, 1)),
    supports_images  INTEGER NOT NULL CHECK (supports_images IN (0, 1)),
    position         INTEGER NOT NULL
) STRICT;

-- Provider-neutral permission presets; each provider's runner maps them to flags.
CREATE TABLE permission_preset (
    preset_key   TEXT PRIMARY KEY,
    label        TEXT    NOT NULL,
    description  TEXT,
    risk         TEXT    NOT NULL CHECK (risk IN ('read_only', 'edits', 'shell', 'unrestricted')),
    position     INTEGER NOT NULL,
    is_builtin   INTEGER NOT NULL DEFAULT 1 CHECK (is_builtin IN (0, 1))
) STRICT;

-- The CLI arguments a preset means for one provider (NULL row = unsupported).
CREATE TABLE permission_preset_args (
    preset_key  TEXT NOT NULL REFERENCES permission_preset (preset_key) ON DELETE CASCADE,
    provider    TEXT NOT NULL REFERENCES provider (provider_key),
    argv_json   TEXT NOT NULL CHECK (json_type(argv_json) = 'array'),
    PRIMARY KEY (preset_key, provider)
) STRICT;

CREATE TABLE app_setting (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL CHECK (json_valid(value_json)),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

-- =============================================================================
-- APP 2. Anchors, forks, prompts, runs, preferences
-- =============================================================================

-- A highlighted passage of one main-thread entry. (session_id, entry_native_id)
-- is a SOFT reference to entry(session_id, '', native_id). char_offset is in the
-- browser's rendered text (DOM textContent); only the browser can resolve it.
CREATE TABLE anchor (
    anchor_id        INTEGER PRIMARY KEY,
    session_id       TEXT    NOT NULL,
    entry_native_id  TEXT    NOT NULL,
    seq              INTEGER CHECK (seq >= 0),       -- entry position when anchored (claude: line_no)
    selection_text   TEXT    NOT NULL CHECK (length(selection_text) BETWEEN 1 AND 2000),
    char_offset      INTEGER CHECK (char_offset >= 0),
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX anchor_entry ON anchor (session_id, entry_native_id);

-- A session continuing another from a cut. Entries of the fork with
-- seq < inherited_until_seq are copies of the parent's history (claude: the
-- number of non-empty parent lines 0..cut_seq, copied verbatim).
CREATE TABLE fork (
    session_id            TEXT    PRIMARY KEY,
    parent_session_id     TEXT    NOT NULL,
    cut_native_id         TEXT,                 -- soft ref to entry(parent, '', native_id); NULL if unresolvable
    cut_seq               INTEGER NOT NULL CHECK (cut_seq >= 0),
    cut_role              TEXT CHECK (cut_role IN ('user', 'assistant')),
    inherited_until_seq   INTEGER NOT NULL CHECK (inherited_until_seq > 0),   -- exclusive
    dropped_call_ids      TEXT CHECK (dropped_call_ids IS NULL OR json_type(dropped_call_ids) = 'array'),
    anchor_id             INTEGER UNIQUE REFERENCES anchor (anchor_id) ON DELETE SET NULL,
    created_by            TEXT    NOT NULL CHECK (created_by IN ('app', 'provider', 'detected')),
    created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (parent_session_id <> session_id),
    CHECK (inherited_until_seq <= cut_seq + 1),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (parent_session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX fork_parent ON fork (parent_session_id, cut_native_id, created_at);

CREATE TABLE app_prompt (
    prompt_id          INTEGER PRIMARY KEY,
    session_id         TEXT    NOT NULL,
    kind               TEXT    NOT NULL CHECK (kind IN ('fork_opening', 'new_session', 'thread_follow_up', 'continue')),
    template           TEXT    NOT NULL CHECK (template IN ('fork_quote_v1', 'verbatim')),
    anchor_id          INTEGER REFERENCES anchor (anchor_id) ON DELETE SET NULL,
    question           TEXT    NOT NULL,
    composed_text      TEXT    NOT NULL,
    prompt_file_path   TEXT,
    is_reconstructed   INTEGER NOT NULL DEFAULT 0 CHECK (is_reconstructed IN (0, 1)),
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK ((kind = 'fork_opening') = (template = 'fork_quote_v1')),
    CHECK (kind <> 'fork_opening' OR anchor_id IS NOT NULL OR is_reconstructed = 1),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX app_prompt_session ON app_prompt (session_id, kind);
CREATE UNIQUE INDEX app_prompt_one_opening ON app_prompt (session_id) WHERE kind IN ('fork_opening', 'new_session');

CREATE TABLE prompt_attachment (
    prompt_id      INTEGER NOT NULL REFERENCES app_prompt (prompt_id) ON DELETE CASCADE,
    position       INTEGER NOT NULL CHECK (position >= 0),
    attachment_id  INTEGER NOT NULL REFERENCES attachment (attachment_id),
    PRIMARY KEY (prompt_id, position)
) STRICT;

-- One invocation of a provider's CLI by the app. The child writes stdout/stderr
-- to files under <app data>/runs/ (not pipes), so output survives an app crash
-- and the child never dies of SIGPIPE when its owner exits.
CREATE TABLE run (
    run_id                   INTEGER PRIMARY KEY,
    run_uuid                 TEXT    NOT NULL UNIQUE,
    provider                 TEXT    NOT NULL REFERENCES provider (provider_key),
    session_id               TEXT    NOT NULL,
    prompt_id                INTEGER REFERENCES app_prompt (prompt_id) ON DELETE SET NULL,
    launch_target            TEXT    NOT NULL REFERENCES launch_target (target_key),
    mode                     TEXT    NOT NULL CHECK (mode IN ('new', 'resume')),
    model_requested          TEXT,
    permission_preset        TEXT    NOT NULL REFERENCES permission_preset (preset_key),
    executable               TEXT,
    argv_json                TEXT    NOT NULL CHECK (json_type(argv_json) = 'array'),
    shell_command            TEXT,
    cwd_directory_id         INTEGER REFERENCES directory (directory_id),
    stdin_format             TEXT,     -- provider-defined; NULL = no stdin (claude: 'stream-json')
    stdin_payload            TEXT,     -- base64 image data replaced by {"$attachment": sha256}
    output_format            TEXT,     -- provider-defined (claude: 'stream-json')
    owner_instance_id        TEXT    REFERENCES app_instance (instance_id),
    pid                      INTEGER,
    proc_started_at          TEXT,
    status                   TEXT    NOT NULL CHECK (status IN (
                                 'starting', 'running',
                                 'orphaned',       -- owner instance died, child still alive; adopted
                                 'succeeded', 'failed', 'killed',
                                 'lost',           -- ended unobserved; exit code unknown
                                 'launched',       -- handed to an interactive terminal
                                 'launch_failed')),
    started_at               TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at                 TEXT,
    exit_code                INTEGER,
    signal                   INTEGER,
    stdout_path              TEXT,
    stderr_path              TEXT,
    stdout                   TEXT,     -- tail (<= 1 MB) copied from stdout_path at the end
    stderr                   TEXT,
    transcript_start_offset  INTEGER CHECK (transcript_start_offset >= 0),
    transcript_end_offset    INTEGER,
    reported_native_session_id TEXT,   -- session the CLI says it wrote to (claude: system/init event)
    reported_cli_version     TEXT,
    reported_model           TEXT,
    result_status            TEXT,     -- claude: result.subtype ('success', 'error_max_turns', ...)
    result_is_error          INTEGER CHECK (result_is_error IN (0, 1)),
    result_cost_usd          REAL,
    result_duration_ms       INTEGER,
    result_duration_api_ms   INTEGER,
    result_num_turns         INTEGER,
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK (transcript_end_offset IS NULL OR transcript_end_offset >= transcript_start_offset),
    CHECK (status NOT IN ('succeeded', 'failed', 'killed', 'lost', 'launch_failed') OR ended_at IS NOT NULL),
    CHECK (status <> 'succeeded' OR exit_code = 0),
    CHECK (stdin_format IS NULL OR stdin_payload IS NOT NULL),
    CHECK (status NOT IN ('starting', 'running') OR owner_instance_id IS NOT NULL),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX run_session ON run (session_id, started_at);
CREATE INDEX run_active ON run (status) WHERE status IN ('starting', 'running', 'orphaned');
-- "a run is already in progress for this session" as a constraint:
CREATE UNIQUE INDEX run_one_active_per_session ON run (session_id) WHERE status IN ('starting', 'running', 'orphaned');

CREATE TABLE session_pref (
    session_id         TEXT PRIMARY KEY,
    model              TEXT,
    permission_preset  TEXT REFERENCES permission_preset (preset_key),
    launch_target      TEXT REFERENCES launch_target (target_key),
    updated_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (session_id) REFERENCES session (session_id) DEFERRABLE INITIALLY DEFERRED
) STRICT;

-- =============================================================================
-- Full-text search: FTS5 external content with exactly the documented trigger
-- trio (no WHEN clauses), so 'rebuild' and the triggers agree and
-- 'integrity-check' passes.
-- =============================================================================

CREATE VIRTUAL TABLE search_fts USING fts5 (
    body,
    content = 'search_doc',
    content_rowid = 'block_id',
    tokenize = "unicode61 remove_diacritics 2 tokenchars '_'",
    prefix = '2 3'
);
CREATE TRIGGER search_doc_ai AFTER INSERT ON search_doc BEGIN
    INSERT INTO search_fts (rowid, body) VALUES (new.block_id, new.body);
END;
CREATE TRIGGER search_doc_ad AFTER DELETE ON search_doc BEGIN
    INSERT INTO search_fts (search_fts, rowid, body) VALUES ('delete', old.block_id, old.body);
END;
CREATE TRIGGER search_doc_au AFTER UPDATE ON search_doc BEGIN
    INSERT INTO search_fts (search_fts, rowid, body) VALUES ('delete', old.block_id, old.body);
    INSERT INTO search_fts (rowid, body) VALUES (new.block_id, new.body);
END;

CREATE VIRTUAL TABLE history_fts USING fts5 (
    display,
    content = 'history_prompt',
    content_rowid = 'history_id',
    tokenize = "unicode61 remove_diacritics 2 tokenchars '_'"
);
CREATE TRIGGER history_prompt_ai AFTER INSERT ON history_prompt BEGIN
    INSERT INTO history_fts (rowid, display) VALUES (new.history_id, new.display);
END;
CREATE TRIGGER history_prompt_ad AFTER DELETE ON history_prompt BEGIN
    INSERT INTO history_fts (history_fts, rowid, display) VALUES ('delete', old.history_id, old.display);
END;
CREATE TRIGGER history_prompt_au AFTER UPDATE ON history_prompt BEGIN
    INSERT INTO history_fts (history_fts, rowid, display) VALUES ('delete', old.history_id, old.display);
    INSERT INTO history_fts (rowid, display) VALUES (new.history_id, new.display);
END;

-- =============================================================================
-- Views (derived; nothing below is stored). No syntax newer than SQLite 3.37.
-- =============================================================================

CREATE VIEW v_fork_lineage AS
WITH RECURSIVE chain (session_id, ancestor_id, depth) AS (
    SELECT session_id, parent_session_id, 1 FROM fork
    UNION ALL
    SELECT c.session_id, f.parent_session_id, c.depth + 1
    FROM chain c JOIN fork f ON f.session_id = c.ancestor_id
    WHERE c.depth < 64
)
SELECT session_id, ancestor_id AS root_session_id, max(depth) AS depth   -- bare column from the max row
FROM chain GROUP BY session_id;

-- Main-thread entries of a session's own transcript; inherited = copied fork prefix.
CREATE VIEW v_main_entry AS
SELECT e.*,
       CASE WHEN f.session_id IS NOT NULL AND e.seq < f.inherited_until_seq THEN 1 ELSE 0 END AS inherited
FROM entry e
JOIN session s ON s.session_id = e.session_id AND s.file_id = e.file_id
LEFT JOIN fork f ON f.session_id = e.session_id
WHERE e.thread_key = '';

-- What the transcript / thread panels render.
CREATE VIEW v_message AS
SELECT m.entry_id, m.session_id, m.seq, m.native_id, m.parent_native_id, m.turn_id, m.response_id,
       CASE m.role WHEN 'human' THEN 'user' WHEN 'tool_result' THEN 'tool' ELSE m.role END AS ui_role,
       m.role, m.timestamp, m.inherited,
       md.name AS model, r.request_id, r.is_error, r.error_kind, r.error_message
FROM v_main_entry m
LEFT JOIN model_response r ON r.response_id = m.response_id
LEFT JOIN model md ON md.model_id = r.model_id
WHERE m.role IN ('human', 'assistant', 'tool_result', 'meta', 'command', 'task_notification', 'compact_summary');

-- Top-level blocks with tool_result list content folded back in. (group_concat
-- follows the ordered subquery in practice; Python assembly is the guaranteed path.)
CREATE VIEW v_block AS
SELECT b.block_id, b.entry_id, b.position, b.block_type, b.call_id, b.tool_name,
       b.input_json, b.is_error, b.attachment_id,
       CASE WHEN b.block_type = 'tool_result' AND b.text IS NULL
            THEN (SELECT group_concat(t, char(10)) FROM (
                      SELECT c.text AS t FROM content_block c
                      WHERE c.parent_block_id = b.block_id AND c.block_type = 'text'
                      ORDER BY c.position))
            ELSE b.text END AS text,
       (SELECT group_concat(a, ',') FROM (
            SELECT c.attachment_id AS a FROM content_block c
            WHERE c.parent_block_id = b.block_id AND c.attachment_id IS NOT NULL
            ORDER BY c.position)) AS child_attachment_ids
FROM content_block b
WHERE b.parent_block_id IS NULL;

-- Title candidates and the effective title.
-- Precedence: custom > fork question > latest AI title > provider summary > first prompt.
CREATE VIEW v_session_title AS
SELECT session_id,
       coalesce(custom_title, fork_question, ai_title, provider_summary, first_prompt) AS title,
       CASE WHEN custom_title     IS NOT NULL THEN 'custom'
            WHEN fork_question    IS NOT NULL THEN 'fork_question'
            WHEN ai_title         IS NOT NULL THEN 'ai'
            WHEN provider_summary IS NOT NULL THEN 'provider_summary'
            WHEN first_prompt     IS NOT NULL THEN 'first_prompt' END AS source,
       custom_title, fork_question, ai_title, provider_summary, first_prompt
FROM (
    SELECT s.session_id,
           (SELECT st.title FROM session_title st
             WHERE st.session_id = s.session_id AND st.source = 'custom' ORDER BY st.seq DESC LIMIT 1)    AS custom_title,
           (SELECT p.question FROM app_prompt p JOIN fork f ON f.session_id = p.session_id
             WHERE p.session_id = s.session_id AND p.kind = 'fork_opening' LIMIT 1)                      AS fork_question,
           (SELECT st.title FROM session_title st
             WHERE st.session_id = s.session_id AND st.source = 'ai' ORDER BY st.seq DESC LIMIT 1)        AS ai_title,
           coalesce(
             (SELECT st.title FROM session_title st
               WHERE st.session_id = s.session_id AND st.source = 'provider_summary' ORDER BY st.seq DESC LIMIT 1),
             (SELECT i.summary FROM cc_sessions_index_entry i
               WHERE s.provider = 'claude_code' AND i.native_session_id = s.native_session_id
                 AND i.summary <> '' LIMIT 1))                                                            AS provider_summary,
           (SELECT d.body FROM entry e
              JOIN content_block b ON b.entry_id = e.entry_id
              JOIN search_doc d ON d.block_id = b.block_id AND d.kind = 'prompt'
             WHERE e.session_id = s.session_id AND e.thread_key = '' AND e.role = 'human'
             ORDER BY e.seq, b.position LIMIT 1)                                                          AS first_prompt
    FROM session s
);

CREATE VIEW v_session_leaf AS
SELECT session_id, entry_id AS leaf_entry_id, native_id AS leaf_native_id, max(seq) AS leaf_seq
FROM v_main_entry GROUP BY session_id;

-- Real branch points (rewinds): a parent with more than one human-prompt child.
CREATE VIEW v_branch_point AS
SELECT e.session_id, e.parent_native_id AS branch_native_id, count(*) AS alternatives
FROM entry e
WHERE e.role = 'human' AND e.thread_key = '' AND e.parent_native_id IS NOT NULL
GROUP BY e.session_id, e.parent_native_id HAVING count(*) > 1;

-- Health: main-thread entries whose parent is not in the session (expect empty).
CREATE VIEW v_dangling_parent AS
SELECT e.session_id, e.entry_id, e.native_id, e.native_type,
       coalesce(e.parent_native_id, e.logical_parent_native_id) AS missing_parent_native_id
FROM entry e
WHERE e.thread_key = ''
  AND coalesce(e.parent_native_id, e.logical_parent_native_id) IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM entry p
                  WHERE p.session_id = e.session_id AND p.thread_key = ''
                    AND p.native_id = coalesce(e.parent_native_id, e.logical_parent_native_id));

CREATE VIEW v_session_activity AS
SELECT s.session_id,
       (SELECT r.run_id FROM run r WHERE r.session_id = s.session_id
           AND r.status IN ('starting', 'running', 'orphaned'))                                       AS active_run_id,
       EXISTS (SELECT 1 FROM cc_process p WHERE p.session_id = s.session_id)                          AS open_in_cli,
       (SELECT r.status FROM run r WHERE r.session_id = s.session_id ORDER BY r.started_at DESC LIMIT 1) AS last_run_status,
       (SELECT r.stderr FROM run r WHERE r.session_id = s.session_id ORDER BY r.started_at DESC LIMIT 1) AS last_run_stderr
FROM session s;

-- Sidebar. Assistant responses count once; own_message_count excludes a fork's prefix.
CREATE VIEW v_session_list AS
SELECT s.session_id, s.provider,
       d.path                                           AS cwd,
       t.title, t.source                                AS title_source,
       (SELECT max(e.timestamp) FROM entry e
         WHERE e.session_id = s.session_id AND e.thread_key = '')                       AS last_activity_at,
       (SELECT count(DISTINCT coalesce(m.response_id, -m.entry_id)) FROM v_main_entry m
         WHERE m.session_id = s.session_id AND m.role IN ('human', 'assistant'))        AS message_count,
       (SELECT count(DISTINCT coalesce(m.response_id, -m.entry_id)) FROM v_main_entry m
         WHERE m.session_id = s.session_id AND m.role IN ('human', 'assistant')
           AND m.inherited = 0)                                                         AS own_message_count,
       f.parent_session_id,
       coalesce(fl.depth, 0)                            AS depth,
       coalesce(fl.root_session_id, s.session_id)       AS root_session_id,
       CASE WHEN f.session_id IS NOT NULL THEN 'fork'
            WHEN EXISTS (SELECT 1 FROM app_prompt ap WHERE ap.session_id = s.session_id
                         AND ap.kind = 'new_session') THEN 'app_new'
            ELSE 'external' END                         AS origin,
       coalesce(sf.status, 'pending')                   AS transcript_status,  -- 'missing': kept only here
       a.active_run_id IS NOT NULL                      AS running,
       a.open_in_cli
FROM session s
LEFT JOIN source_file sf ON sf.file_id = s.file_id
LEFT JOIN directory d ON d.directory_id = s.launch_directory_id
LEFT JOIN v_session_title t ON t.session_id = s.session_id
LEFT JOIN fork f ON f.session_id = s.session_id
LEFT JOIN v_fork_lineage fl ON fl.session_id = s.session_id
LEFT JOIN v_session_activity a ON a.session_id = s.session_id;

CREATE VIEW v_tool_call AS
SELECT tc.tool_call_id, tc.session_id, tc.thread_key, tc.call_id, t.name AS tool_name,
       t.kind AS tool_kind, t.mcp_server,
       cb.input_json, ce.timestamp AS called_at, ce.native_id AS call_entry_native_id,
       rb.text AS result_text, re.timestamp AS result_at, re.native_id AS result_entry_native_id,
       tc.is_error, tc.interrupted, tc.approval, tc.approval_reason, tc.output_path
FROM tool_call tc
JOIN tool t ON t.tool_id = tc.tool_id
JOIN content_block cb ON cb.block_id = tc.call_block_id
JOIN entry ce ON ce.entry_id = cb.entry_id
LEFT JOIN v_block rb ON rb.block_id = tc.result_block_id
LEFT JOIN entry re ON re.entry_id = rb.entry_id;

CREATE VIEW v_response_cost AS
SELECT r.response_id, r.session_id, r.subagent_id, md.name AS model, r.first_timestamp,
       r.input_tokens, r.output_tokens, r.cache_write_tokens, r.cache_read_tokens,
       CASE WHEN f.session_id IS NOT NULL AND r.file_id = s.file_id
                 AND r.first_seq < f.inherited_until_seq THEN 1 ELSE 0 END AS inherited,
       ( r.input_tokens       * pr.input_usd_per_mtok
       + r.output_tokens      * pr.output_usd_per_mtok
       + r.cache_write_tokens * coalesce(pr.cache_write_usd_per_mtok, pr.input_usd_per_mtok)
       + r.cache_read_tokens  * coalesce(pr.cache_read_usd_per_mtok, 0)
       ) / 1e6 AS cost_usd
FROM model_response r
JOIN session s ON s.session_id = r.session_id
JOIN model md ON md.model_id = r.model_id
LEFT JOIN fork f ON f.session_id = r.session_id
LEFT JOIN model_price pr ON pr.model_id = r.model_id
     AND pr.effective_from = (SELECT max(p2.effective_from) FROM model_price p2
                              WHERE p2.model_id = r.model_id AND p2.effective_from <= r.first_timestamp);

CREATE VIEW v_session_cost AS
SELECT s.session_id,
       (SELECT c.total_cost_usd FROM cost_snapshot c
         WHERE c.session_id = s.session_id AND c.file_id = s.file_id ORDER BY c.seq DESC LIMIT 1)  AS cumulative_cost_usd,
       coalesce((SELECT c.total_cost_usd FROM cost_snapshot c JOIN fork f ON f.session_id = c.session_id
         WHERE c.session_id = s.session_id AND c.file_id = s.file_id AND c.seq < f.inherited_until_seq
         ORDER BY c.seq DESC LIMIT 1), 0)                                                        AS inherited_cost_usd
FROM session s;

-- Chips, numbered per anchored message (as the UI does), oldest first.
CREATE VIEW v_chip AS
SELECT a.session_id                     AS host_session_id,
       a.entry_native_id, a.seq, a.anchor_id, a.selection_text, a.char_offset,
       f.session_id                     AS thread_session_id,
       p.question,
       f.created_at,
       row_number() OVER (PARTITION BY a.session_id, a.entry_native_id
                          ORDER BY f.created_at, f.session_id) AS chip_no,
       EXISTS (SELECT 1 FROM run r WHERE r.session_id = f.session_id
                 AND r.status IN ('starting', 'running', 'orphaned'))  AS running
FROM fork f
JOIN anchor a ON a.anchor_id = f.anchor_id
LEFT JOIN app_prompt p ON p.session_id = f.session_id AND p.kind = 'fork_opening';

CREATE VIEW v_orphan_anchor AS
SELECT a.* FROM anchor a
WHERE NOT EXISTS (SELECT 1 FROM entry e
                  WHERE e.session_id = a.session_id AND e.thread_key = '' AND e.native_id = a.entry_native_id);

CREATE VIEW v_orphan_fork AS
SELECT f.* FROM fork f
WHERE f.cut_native_id IS NULL
   OR NOT EXISTS (SELECT 1 FROM entry e
                  WHERE e.session_id = f.parent_session_id AND e.thread_key = '' AND e.native_id = f.cut_native_id);

-- Entries a run produced: lines in the transcript byte range it grew.
CREATE VIEW v_run_entry AS
SELECT r.run_id, e.entry_id, e.native_id, e.role, e.timestamp
FROM run r
JOIN session s ON s.session_id = r.session_id
JOIN transcript_line l ON l.file_id = s.file_id
     AND l.byte_offset >= r.transcript_start_offset
     AND (r.transcript_end_offset IS NULL OR l.byte_offset < r.transcript_end_offset)
JOIN entry e ON e.file_id = l.file_id AND e.seq = l.line_no
WHERE r.transcript_start_offset IS NOT NULL;

-- Claude Code: image-marker meta lines duplicating an inline image of the same turn.
CREATE VIEW v_redundant_marker_entry AS
SELECT DISTINCT me.entry_id
FROM cc_image_marker im
JOIN content_block mb ON mb.block_id = im.block_id
JOIN entry me ON me.entry_id = mb.entry_id AND me.role = 'meta'
JOIN entry pe ON pe.session_id = me.session_id AND pe.turn_id = me.turn_id AND pe.entry_id <> me.entry_id
JOIN content_block pb ON pb.entry_id = pe.entry_id AND pb.block_type = 'image' AND pb.attachment_id = im.attachment_id;

-- App-owned tables (for the JSON export / restore).
CREATE VIEW v_app_tables (name) AS
VALUES ('app_instance'), ('anchor'), ('fork'), ('app_prompt'), ('prompt_attachment'), ('run'),
       ('session_pref'), ('permission_preset'), ('permission_preset_args'),
       ('launch_target'), ('app_setting'), ('model_price');

-- =============================================================================
-- Seed data
-- =============================================================================

INSERT INTO provider (provider_key, label, vendor, data_location, storage_format, has_ingester, has_runner, adapter_module) VALUES
    ('claude_code', 'Claude Code', 'anthropic', '~/.claude (projects/, history.jsonl, settings.json, sessions/), /private/tmp/claude-<uid>',
     'jsonl', 1, 1, 'forks.providers.claude_code');

INSERT INTO file_kind (kind, provider, incremental, description) VALUES
    ('cc_transcript',          'claude_code', 1, 'projects/<enc>/<session>.jsonl'),
    ('cc_subagent_transcript', 'claude_code', 1, 'projects/<enc>/<session>/subagents/agent-<id>.jsonl'),
    ('cc_subagent_meta',       'claude_code', 0, 'projects/<enc>/<session>/subagents/agent-<id>.meta.json'),
    ('cc_sessions_index',      'claude_code', 0, 'projects/<enc>/sessions-index.json'),
    ('cc_history',             'claude_code', 1, '~/.claude/history.jsonl'),
    ('cc_settings',            'claude_code', 0, 'settings.json / settings.local.json (user and project)'),
    ('cc_instructions',        'claude_code', 0, 'CLAUDE.md files and projects/<enc>/memory/*.md'),
    ('cc_process_lock',        'claude_code', 0, '~/.claude/sessions/<pid>.json'),
    ('cc_paste',               'claude_code', 0, '~/.claude/paste-cache/<hash>.txt'),
    ('cc_image',               'claude_code', 0, '/private/tmp/claude-<uid>/<enc>/<session>/images/<n>.png'),
    ('app_registry',           NULL,          0, 'legacy forks.json'),
    ('app_prompt_file',        NULL,          0, 'legacy prompts/<id>.txt');

INSERT INTO line_type (provider, line_type, handling, description) VALUES
    ('claude_code', 'user',                      'entry',          'user message, tool results, meta lines'),
    ('claude_code', 'assistant',                 'entry',          'one content block of a model response'),
    ('claude_code', 'system',                    'entry',          'turn_duration, stop_hook_summary, compact_boundary, local_command ...'),
    ('claude_code', 'attachment',                'entry',          'context attachments (role context)'),
    ('claude_code', 'ai-title',                  'modeled',        '-> session_title (ai)'),
    ('claude_code', 'custom-title',              'modeled',        '-> session_title (custom)'),
    ('claude_code', 'mode',                      'modeled',        '-> cc_session_state'),
    ('claude_code', 'permission-mode',           'modeled',        '-> cc_session_state'),
    ('claude_code', 'last-prompt',               'modeled',        '-> cc_session_state'),
    ('claude_code', 'tools-used',                'modeled',        '-> cc_session_state'),
    ('claude_code', 'session-owner',             'modeled',        '-> cc_session_state, cc_account'),
    ('claude_code', 'atis-latch',                'modeled',        '-> cc_session_state'),
    ('claude_code', 'cost-state',                'modeled',        '-> cost_snapshot, cost_snapshot_model'),
    ('claude_code', 'pr-link',                   'modeled',        '-> pr_link'),
    ('claude_code', 'frame-link',                'modeled',        '-> cc_artifact_link'),
    ('claude_code', 'queue-operation',           'raw',            'prompt queue enqueue/dequeue'),
    ('claude_code', 'file-history-snapshot',     'raw',            'checkpoint snapshots for /rewind'),
    ('claude_code', 'file-history-delta',        'raw',            'checkpoint file backups'),
    ('claude_code', 'artifact-autoreact-ledger', 'raw',            'artifact comment bookkeeping'),
    ('claude_code', 'artifact-comment-monitor',  'raw',            'artifact comment bookkeeping'),
    ('claude_code', 'api-request',               'reference_only', 'request parameters per API call (6 MB, unused)'),
    ('claude_code', 'api-request-blob',          'reference_only', 'request bodies (bulky)'),
    ('claude_code', 'api-request-shape',         'reference_only', 'request shapes (bulky)');

INSERT INTO ingest_omission (provider, scope, name, reason) VALUES
    ('claude_code', 'entry_key',       'toolUseResult',           'structured duplicate of the tool_result block; scalars extracted into tool_call'),
    ('claude_code', 'entry_key',       'wireToolInputs',          'wire-format duplicate of tool_use inputs'),
    ('claude_code', 'entry_key',       'serverClassifierContext', 'auto-mode classifier context; not shown'),
    ('claude_code', 'entry_key',       'rendered',                'attachment text as rendered into the prompt; derivable'),
    ('claude_code', 'attachment_type', 'prompt_snapshot',         'system prompt snapshot (large)'),
    ('claude_code', 'attachment_type', 'skill_listing',           'skill catalogue (large, repeated)'),
    ('claude_code', 'attachment_type', 'deferred_tools_delta',    'tool catalogue deltas (large, repeated)'),
    ('claude_code', 'attachment_type', 'deferred_tools_record',   'tool catalogue (large, repeated)'),
    ('claude_code', 'attachment_type', 'mcp_instructions_delta',  'MCP server instructions (large, repeated)'),
    ('claude_code', 'block_key',       'signature',               'thinking signature: opaque, only needed to replay a request (21 MB)');

INSERT INTO launch_target (target_key, label, interactive, supports_images, position) VALUES
    ('inline',   'Answer in the app', 0, 1, 0),
    ('warp',     'Warp',              1, 0, 1),
    ('terminal', 'Terminal.app',      1, 0, 2);

INSERT INTO permission_preset (preset_key, label, description, risk, position) VALUES
    ('settings', 'your settings',       'pass nothing; the tool''s own settings decide; read-only questions', 'read_only',    0),
    ('auto',     'auto',                'tool''s classifier-based automatic approval',                         'edits',        1),
    ('edits',    'accept file edits',   'edits are fine, shell still needs allow rules',                      'edits',        2),
    ('tools',    'shell + edits + web', 'the thread should actually do work',                                 'shell',        3),
    ('bypass',   'bypass all',          'throwaway or sandboxed directories only',                            'unrestricted', 4);

INSERT INTO permission_preset_args (preset_key, provider, argv_json) VALUES
    ('settings', 'claude_code', '[]'),
    ('auto',     'claude_code', '["--permission-mode", "auto"]'),
    ('edits',    'claude_code', '["--permission-mode", "acceptEdits"]'),
    ('tools',    'claude_code', '["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"]'),
    ('bypass',   'claude_code', '["--dangerously-skip-permissions"]');

INSERT INTO app_setting (key, value_json) VALUES
    ('index_tool_output', 'false'),
    ('default_provider',  '"claude_code"'),
    ('default_model',     'null'),
    ('default_preset',    '"settings"');

PRAGMA user_version = 1;

COMMIT;
