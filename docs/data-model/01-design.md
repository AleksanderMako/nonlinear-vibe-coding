# 01 — Data model design: Claude Session Forks on SQLite

Stage 1 of the designer → critic → implementer → tester pipeline. Read
`00-brief.md` first. The DDL is in `01-schema.sql`: 45 tables, 15 views, 38 indexes and two
FTS5 indexes. It applies as-is with `sqlite3 x.db < 01-schema.sql` (CLI 3.43) and with
Python's `sqlite3` (library 3.53).

Contents

1. Summary
2. What the real data looks like (findings the brief did not cover)
3. What I borrowed from existing tools, and why
4. Entity model (one paragraph per table)
5. Design decisions and trade-offs
6. Ingestion design
7. App functionality as queries
8. Package recommendation
9. Validation performed
10. Open questions

---

## 1. Summary

The model has two families of tables:

- **Mirror tables** are a queryable copy of Claude Code's files: transcripts,
  subagent transcripts, sessions-index, history, settings, memory and process
  locks. They can always be rebuilt from disk, and nobody edits them by hand.
- **App tables** hold the app's own data and are the only copy of it: anchors,
  forks, composed prompts, runs, permission presets, launch targets and
  per-thread preferences.

App tables point at mirror rows only through **natural keys**: the session UUID
and the entry UUID. Those foreign keys are **DEFERRABLE INITIALLY DEFERRED**, so a
transcript can be deleted and re-ingested inside one transaction without
touching app data. If a re-ingest would lose a message that a thread is anchored
to, the transaction is refused at COMMIT. Both behaviours were tested; see §9.

Claude Code's transcripts have three layers, and the model gives each its own table:

```
session ──< entry (one transcript line with a uuid; tree via parent_uuid)
              ├──< content_block (ordered blocks; tool_result may nest blocks)
              └──> model_response (one API call: model, request id, usage, error)
tool_call = tool_use block ⟷ tool_result block
fork = session ──(cut at entry uuid, first N lines inherited)──> parent session
anchor = highlighted passage of one entry;  run = one CLI invocation by the app
```

Most of what the app derives today becomes a **view** over stored facts. That
covers titles, depth, breadcrumbs, the leaf, the linear path, branch points,
thread messages, chips, running state, costs and search. On real data (92
sessions, 61k entries) every query in §7 answers in ≤ 30 ms warm.

---

## 2. Data study: what the real data looks like

I read all 191 transcript files under `~/.claude/projects` (477 MB in total) with
read-only scripts. I also read `history.jsonl` (5,815 lines),
`sessions-index.json` (5 files), `settings.json`, a project's
`.claude/settings.local.json`, the memory dirs (15), `~/.claude/sessions/*.json`
(14) and `/private/tmp/claude-502/…`. Nothing under `~/.claude` was modified.

Findings that change the design, roughly in order of impact:

1. **One API response is split across several lines.** Every assistant line holds
   exactly one content block: 14,205 of 14,205 lines have `len(content) == 1`.
   A response (`message.id`) spans 1 to 8+ lines (for example 2,095 responses
   have 2 lines and 1,431 have 3). The **same `usage` object is repeated on every
   line** (8,287 repeats, 0 differences). Summing usage per line would therefore
   count tokens 2 to 8 times over. This is why the model has `model_response`,
   one row per `message.id`, and why `entry.api_block_index` (`apiBlockIndex`)
   exists.
2. **Half the transcripts are subagents in nested files** that the brief does not
   mention. 100 of the 191 `.jsonl` files are
   `projects/<enc>/<session>/subagents/agent-<id>.jsonl`, each with a
   sibling `agent-<id>.meta.json` holding
   `{agentType, description, toolUseId, spawnDepth, requestShape, pickedEffortModel, finished}`.
   Their lines carry the **parent's** `sessionId` and `isSidechain: true`. On this
   machine no main file contains `isSidechain: true` lines; older Claude Code
   versions wrote them inline. Hence the `subagent` table: it is keyed by
   (session, agentId), linked to the spawning `Agent` tool_use, and the model keeps
   `entry.is_sidechain` independently of it.
3. **`parentUuid` fan-out is mostly not branching.** I found 1,941 nodes with more
   than one child. All of them are an assistant `tool_use` line whose children
   are the next assistant line and the `tool_result` line (parallel tool use).
   There are only **14 real branches**: two *human prompts* under the same parent
   (`system/turn_duration`). In each, the first prompt's subtree is tiny (1 to 5
   nodes; interrupted) and the second carries the conversation, often with the
   same or an edited text. So "branch point" must be defined as "more than one
   human-prompt child" (`v_branch_point`). Attachments and system lines are also
   nodes of the chain.
4. **Entry UUIDs are not unique across files.** App forks copy the parent's lines
   verbatim, apart from `sessionId`. The cut message can even differ in content,
   because unanswered `tool_use` blocks are dropped. Entry identity is therefore
   **(session_id, uuid)**. Inside a single file I found no duplicate UUIDs.
5. **Roots and compaction.** 69 sessions start at a human prompt and 21 at a meta
   line. There are 19 `system/compact_boundary` lines with `parentUuid: null`
   and a `logicalParentUuid`, plus `compactMetadata{trigger, preTokens, postTokens, durationMs, preservedSegment{headUuid, anchorUuid, tailUuid}}`.
   A linear path must follow `coalesce(parentUuid, logicalParentUuid)`.
6. **`cwd` and `gitBranch` change inside a session.** 28 of 91 main sessions have
   more than one `cwd` (the shell `cd`s into subdirectories, or a worktree under
   `.claude/worktrees/agent-…`). 45 have more than one `gitBranch`. Both are
   per-entry facts. The *launch* directory, which is the project and the
   directory a resume must run in, is the first entry's `cwd`.
7. **The encoded project name is lossy and does not always match.** For example
   `~/.superset/worktrees/…` encodes to `-Users-aleksandermako--superset-worktrees-…`.
   For 7 of 91 sessions the most common `cwd` does not encode to the folder name.
   Only 5 of 35 project folders have `sessions-index.json`, which is the one
   place that states `originalPath`.
8. **A second session id field, `session_id` (snake case), appears on 12k lines**
   and differs from `sessionId`. In `7bf85953` (a session that begins with a `/clear`
   `local_command`) all 575 entry lines carry `session_id = 9bde9a46…`, an
   earlier session in the same project, but the two share no UUIDs. It looks like
   the id of the *process/launch session* that survives `/clear`. App fork copies
   also keep the root's `session_id`. The model stores it as
   `entry.origin_session_id`; its meaning is listed under open questions.
9. **`cost-state` is cumulative and is copied into forks.** Within a session
   `totalCostUSD` only grows (0.722 → 0.795 → …), `startTime` stays constant, and
   the value is restored on resume. A fork inherits the parent's last snapshot and
   keeps accumulating. For example fork `8c2944df` reports $2.153 in total, of
   which $2.097 was inherited from its ancestors. Cost views must separate
   inherited spend from own spend.
10. **`last-prompt.leafUuid` is not the leaf.** In 35 of 92 sessions it differs
    from the last entry, because it is written when the prompt is submitted. The
    leaf is the last main-thread entry in file order (`v_session_leaf`).
11. **Headless runs are recognisable.** `entrypoint` is `cli`, `sdk-cli` (`claude -p`,
    i.e. the app's runs) or `claude-desktop`. Human turns carry `promptId`, which
    groups the prompt with its tool results, and `promptSource`
    (`typed|system|sdk|queued`), `turnOrigin` (`human|task_notification|peer|sdk`),
    `origin.kind` and `turnPosition{promptIndex, turnIndex}`.
12. **Tool results carry permission decisions.** The fields are
    `permissionDecision{decision, source, reasonType, ruleSource…}` and
    `toolDenialKind` (`user-rejected`, `automode-blocked`, …), which
    `tool_call` stores. `toolUseResult` is a structured duplicate of the result
    (75 MB in total) holding `stdout/stderr/interrupted/persistedOutputPath/structuredPatch…`.
    Large outputs are persisted to `projects/<enc>/<session>/tool-results/<id>.txt`.
13. **Tool results nest content.** 1,292 `tool_result` blocks have list content
    with `text`, `image` (277 screenshots) and `tool_reference` children, so
    `content_block.parent_block_id` exists.
14. **API errors are synthetic assistant lines.** They have model `<synthetic>`,
    `isApiErrorMessage`, `error` (`authentication_failed`, `rate_limit`),
    `apiError` (`model_requires_usage_credits`), `apiErrorStatus` (429) and
    `errorDetails`.
15. **Bulky duplicate keys.** `wireToolInputs` (14.5 MB), attachment `rendered`
    (16 MB), `serverClassifierContext` (6.7 MB) and attachment types
    `prompt_snapshot` (23 MB), `skill_listing` and `deferred_tools_*` are
    re-derivable or never shown. Copying them grew the DB from 269 to 355 MB, so
    they are listed in `ingest_omission` and stay readable from the file by byte
    offset.
16. **Line types not in the brief**: `artifact-autoreact-ledger`,
    `artifact-comment-monitor`, and `frame-link`, which carries
    `{path, frameUrl, title, artifactCount}` for published artifacts
    (`artifact_link`). `pr-link` repeats (573 lines), so it is stored per line and
    deduplicated in a view.
17. **`history.jsonl` has `sessionId`** (5,619 of 5,815 lines; the brief omits it).
    `pastedContents` hold either inline `content` or a `contentHash` that names
    `~/.claude/paste-cache/<hash>.txt`.
18. **`~/.claude/sessions/<pid>.json`** are live-process files:
    `{pid, sessionId, cwd, kind, entrypoint, status: busy|idle, name, startedAt, updatedAt, version}`
    plus secrets (`peerToken`, `messagingSocketPath`). They tell the app that a
    session is open in a terminal, which the README warns about and today cannot
    detect. The model copies them into `cc_process`, without the secrets.
19. **Memory files** have YAML frontmatter
    `{name, description, metadata{node_type, type, originSessionId}}`, which links a
    memory to the session that wrote it.
20. **Scratchpad layout**: `/private/tmp/claude-<uid>/<enc>/<session>/{scratchpad, images/<n>.png, tasks/<id>.output}`.
    The `[Image: source: …/images/1.png]` meta line and the inline base64 image
    share the turn's `promptId`, which gives an exact rule for de-duplicating
    them (`v_redundant_marker_entry`).
21. **Existing app bug**: `server.py` reads `o.get("title")` on `ai-title` lines,
    but the key is `aiTitle`, so `meta.title` is always `None`. The legacy
    `forks.json` also has entries without `role`, `model` or `offset`, and one
    selection that is just `"-"`. The migration has to tolerate these.

---

## 3. Industry study: what was borrowed and why

| Source | What it does | What I borrowed / rejected |
|---|---|---|
| Simon Willison's `llm` logs.db — <https://llm.datasette.io/en/stable/logging.html> | Legacy: `conversations`, `responses` (with token counts), `attachments` (content-addressed id, `type`, `path`, `url`, `content` BLOB), junction `prompt_attachments(response_id, attachment_id, order)`, `tool_calls`/`tool_results` keyed by `tool_call_id`, `responses_fts` as FTS5 external content. Current: `threads` (pointer to `tip_message_hash`, `forked_from`), `turns` (one model call: model, tokens, `parent_message_hash`→`tip_message_hash`), `messages` content-addressed by hash(parent+message) so forks share prefixes, `parts(message_hash, position, type, tool_name, text, payload)`. | **Borrowed**: content-addressed `attachment` (sha256 unique, media type, optional BLOB) with an ordered junction (`prompt_attachment.position`); one row per **model call** holding usage, separate from the content chain (`model_response` ≈ `turns`); ordered typed parts with a JSON payload only for the open-ended rest (`content_block`); `forked_from` (→ `fork.parent_session_id`); FTS5 external content plus triggers. **Rejected**: content-addressed shared messages. Claude Code's fork copies can differ at the cut message, the files stay the source of truth, and the duplicated prefix is bounded and cheap. Sharing is still expressed logically: same `(uuid)` and `fork.prefix_line_count`. |
| Langfuse data model — <https://langfuse.com/docs/observability/data-model>, <https://langfuse.com/docs/observability/features/observation-types> | Session ⊃ trace ⊃ nested observations; types `generation` (model call with usage/cost), `tool`, `agent`, `span`, `event`; open `metadata`, `usageDetails`. | **Borrowed**: the generation/tool/agent split. `model_response` is the generation (usage and cost live here, never on content). `tool_call` is the tool observation. `subagent` is an agent observation nested under the tool call that spawned it (`spawn_tool_use_id`). Main usage counters are columns, and the full usage object is kept in `usage_json`. A human turn (`promptId`) plays the role of a trace. |
| LangSmith run format — <https://docs.langchain.com/langsmith/run-data-format> | `run`: `run_type`, `start_time`, `end_time`, `inputs`, `outputs`, `error`, `parent_run_id`, `trace_id`, `dotted_order`, token counts and `total_cost`. | **Borrowed for `run`**: explicit start/end, status and error, captured outputs (stdout/stderr), and the provider-reported cost next to token counts (`result_cost_usd`, `result_num_turns` from the stream-json `result` event). **Rejected**: `dotted_order`. Our tree already has `parent_uuid` and a recursive CTE walks it cheaply. |
| Open WebUI chats — <https://github.com/open-webui/open-webui/blob/main/backend/open_webui/models/chats.py> | `chat` row plus `chat_message` rows; tree via `parentId`; `childrenIds` maintained; `current_message_id` marks the active leaf; the visible branch is found by walking. (LibreChat's equivalent doc URL returned 404, so I did not rely on it.) | **Borrowed**: an adjacency-list tree with an explicit *current leaf* (`v_session_leaf`), and a linear view computed by walking from it. **Rejected**: storing `childrenIds`. It is redundant with `parent_uuid` plus an index and is a source of drift. |
| git object model — <https://git-scm.com/book/en/v2/Git-Internals-Git-Objects>, <https://git-scm.com/book/en/v2/Git-Branching-Branches-in-a-Nutshell> | Commits form a DAG by parent pointers; a branch is a movable ref to a tip; a branch's history is the ancestry of its tip. | **Borrowed as the mental model.** An entry is a commit, a session is a branch ref (its leaf), the linear view is the ancestry walk from the leaf, and a fork is a new branch created at a commit (`cut_entry_uuid`, the merge-base with the parent). Rewinds are sibling commits. |
| SQLite FTS5 — <https://www.sqlite.org/fts5.html> | External-content tables, sync triggers using the `'delete'` command, `'rebuild'`, tokenizers (unicode61, porter, trigram). | `content_fts` and `history_fts` as external content with the documented trigger trio; indexing a **generated column** (`search_text`) so `'rebuild'` and the triggers agree on what gets indexed; `unicode61 remove_diacritics 2 tokenchars '_'` so `snake_case` identifiers stay one token; `prefix='2 3'`. Porter was rejected because it stems code identifiers; trigram was rejected because the index is roughly 3× larger (it is an option if substring search is wanted). |
| SQLite STRICT — <https://www.sqlite.org/stricttables.html> | Rigid typing (INT/INTEGER/REAL/TEXT/BLOB/ANY), needs 3.37+, file format unchanged. | Every table is STRICT. Both runtimes here are ≥ 3.43. |
| SQLite foreign keys — <https://www.sqlite.org/foreignkeys.html> | Off by default and per connection; parent key must be PK/UNIQUE (composite allowed); deferred constraints are checked at COMMIT; NULL child columns satisfy the constraint; the pragma has no effect inside a transaction. | Natural-key composite FKs `(session_id, entry_uuid) → entry(session_id, uuid)`, DEFERRABLE INITIALLY DEFERRED; `fork.cut_entry_uuid` is nullable only for legacy forks whose parent is gone. |
| PRAGMA guidance — <https://www.sqlite.org/pragma.html#pragma_trusted_schema>, Litestream tips <https://litestream.io/tips/> | WAL + `synchronous=NORMAL`, `busy_timeout=5000`, `foreign_keys` per connection. Apple's `sqlite3` CLI defaults `trusted_schema=OFF`, which refuses FTS5 writes from triggers ("unsafe use of virtual table"); found in testing. | The schema header sets all of these; the app must set the per-connection ones on every connect. |
| Bare columns with min/max — <https://www.sqlite.org/lang_select.html#bareagg> | `SELECT a, max(b) … GROUP BY` returns `a` from the max row. | Used in `v_fork_lineage` and `v_session_leaf` instead of window functions. |
| Migrations: yoyo <https://ollycope.com/software/yoyo/latest/>, sqlite-migrate (now deprecated, folded into sqlite-utils 4) <https://github.com/simonw/sqlite-migrate>, Alembic batch mode <https://alembic.sqlalchemy.org/en/latest/batch.html> | yoyo: plain `.sql` migrations, `-- depends:`, `.rollback.sql`, per-migration transaction, lock, tracking tables. Alembic: needs SQLAlchemy metadata; SQLite ALTER needs move-and-copy "batch mode", which **drops unnamed CHECK constraints** and fails with referencing FKs while `foreign_keys` is on. | yoyo chosen (§8). |

---

## 4. Entity model

Conventions: `STRICT` tables; ISO-8601 UTC text timestamps; 0/1 booleans with
CHECKs; JSON only for open-ended payloads, always `CHECK (json_valid(...))`.
**M** marks a mirror table and **A** an app table.

### 4.1 Machine and ingestion bookkeeping
- **machine** (M): the OS account whose `~/.claude` is mirrored, identified by
  (os_user, home_dir); hostname and uid are recorded, and the hostname is refreshed
  when it changes (macOS's `gethostname()` follows the network, so it is no identity:
  migration 0005 merged the rows that split on it). Usually one row, but it lets two
  machines' data coexist.
- **source_file** (M): every file the ingester reads, of any kind (transcript,
  subagent transcript and meta, sessions-index, history, settings, instructions,
  process lock, paste, image, legacy app files). It stores the stat fingerprint
  (size, mtime_ns, inode, device), `ingested_offset`/`ingested_lines`, and
  `head_sha256`/`tail_sha256`, which detect rewrites. The ingestion state machine
  lives here (§6).
- **line_type** (M, seeded): registry of transcript `type`s and how each is
  handled (`entry`, `modeled`, `raw`, `reference_only`). Unknown types register
  themselves as `raw`.
- **ingest_omission** (seeded): bulky, re-derivable keys and attachment types that
  are deliberately not copied (finding 15).
- **transcript_line** (M): one row per physical line, holding 0-based `line_no`
  (the app's legacy `line`), `byte_offset`/`byte_length` (so any line can be
  re-read exactly), `line_type`, `parse_error`, and `raw` only for
  `raw`-handled types and unparseable lines.

### 4.2 Places
- **git_repo** (M): a repository identified by `git rev-parse --git-common-dir`,
  so all worktrees share one row. Holds the origin URL and `github_slug`, which
  joins `pr_link.repository`.
- **directory** (M): any real working directory seen (entry `cwd`, history
  `project`, app input). Holds its Claude-encoded name, git repo, worktree root
  and whether it still exists.
- **project** (M): a folder under `~/.claude/projects`, keyed by `encoded_name`.
  Links to the resolved real `directory`, with `resolution` recording how it was
  resolved (§5.5).

### 4.3 Sessions and their structure
- **account** (M): `accountUuid`/`organizationUuid` from `session-owner` lines.
- **session** (M; the app may pre-insert): key = Claude Code session UUID. Holds
  its project, main transcript file (NULL until the file exists), launch
  directory and account. Every other session attribute is derived in views.
- **subagent** (M): a subagent transcript keyed by (session, agentId), with
  metadata from `.meta.json` and `spawn_tool_use_id` linking it to the Agent tool
  call.
- **entry** (M): one transcript line with a `uuid` (user, assistant, system,
  attachment). It shares its primary key with `transcript_line`. Holds:
  - the tree edge `parent_uuid` (plus `logical_parent_uuid`);
  - `role`, classified at ingest: `human`, `tool_result`, `meta`, `command`,
    `task_notification`, `compact_summary`, `assistant`, `system`, `attachment`;
  - per-line context: timestamp, cwd → `directory`, git branch, Claude Code
    version, entrypoint, sidechain/meta flags, `prompt_id` (turn), permission
    mode, prompt source, turn origin;
  - the link to its `model_response` with `api_block_index`;
  - system fields (duration, level, content);
  - `payload_json` (attachment object, compactMetadata, hooks) and `extra_json`
    (any top-level key not mapped, so nothing new is lost).
- **model_response** (M): one API response (`message.id`). Holds request id, model,
  requested model, effort, stop reason, service tier/speed/geo, the token
  counters as columns plus `usage_json`, API-error fields, and the first line and
  time.
- **content_block** (M): ordered blocks of an entry (`text`, `thinking`,
  `redacted_thinking`, `tool_use`, `server_tool_use`, `tool_result`,
  `tool_reference`, `image`, `document`, `other`). String content becomes one
  `text` block. A `tool_result` whose content is a list gets child blocks through
  `parent_block_id`. Images reference `attachment`. `search_text` is a generated
  column that feeds FTS.
- **attachment** (M/A shared blob store): content-addressed bytes (sha256 unique).
  Kind, media type, size and optional `content` BLOB. Used by inline images,
  scratchpad images, pastes and images the app sends.
- **attachment_location** (M): where copies of an attachment's bytes live on disk
  (scratchpad image, paste cache, user file).
- **image_marker** (M): `[Image #N: source: path]` markers inside a text block,
  resolved to an `attachment` when the file exists.
- **tool** (M): tool dimension (`Bash`, `mcp__server__tool` split into server and
  tool name).
- **tool_call** (M): a `tool_use` block paired with its `tool_result` block, plus
  error, interrupted, persisted-output path and the permission decision or denial
  kind.

### 4.4 Session metadata lines (one row per line; views pick the latest)
- **session_title** (M): `ai-title` and `custom-title` lines.
- **session_state** (M): latest-wins state lines (`mode`, `permission-mode`,
  `last-prompt`, `tools-used`, `session-owner`, `atis-latch`) as key + JSON value.
- **cost_snapshot** / **cost_snapshot_model** (M): `cost-state` lines, the
  cumulative session totals and the per-model breakdown.
- **pr_link** (M): `pr-link` lines (repository, number, URL, time).
- **artifact_link** (M): `frame-link` lines (published artifact URL, title, local
  file).
- **compaction** (M): details of `compact_boundary` entries.
- **sessions_index_entry** (M): mirror of `sessions-index.json` entries. Its
  `session_id` is a soft reference, because the index lists sessions whose files
  are gone.

### 4.5 Other Claude Code files
- **history_prompt** / **history_paste** (M): `history.jsonl` prompts with their
  directory and (soft) session, plus pasted contents (inline or via paste-cache
  hash).
- **settings_file** (M): settings at user/project scope, with the content as JSON
  and the default model and permission mode pulled out.
- **permission_rule** (M): `permissions.allow|deny|ask` entries normalised into
  tool name and specifier (`Bash(find:*)` → `Bash`, `find:*`).
- **instruction_file** (M): `CLAUDE.md` and memory files, with frontmatter split
  into columns (name, description, type, origin session).
- **cc_process** (M, snapshot): live Claude Code processes from
  `~/.claude/sessions/*.json`, without secrets.

### 4.6 App data
- **launch_target** (A, seeded): `inline`, `warp`, `terminal`, and whether each is
  interactive and can carry images.
- **permission_preset** / **permission_preset_rule** (A, seeded): the five presets
  as data (`settings`, `auto`, `edits`, `tools`, `bypass`). Each has a permission
  mode or `--dangerously-skip-permissions`, plus an ordered `--allowedTools`
  list. The argv is generated from these columns.
- **app_setting** (A): app-wide defaults now kept in `localStorage` (default
  model and preset).
- **anchor** (A): a highlighted passage of one message. Holds
  `(session_id, entry_uuid)`, the legacy `line_no`, the selection text, the UI's
  `char_offset`, the resolved `resolved_start`/`resolved_end` with a `resolution`
  status, and a `render_version` naming the rendering the offsets refer to.
- **fork** (A): a session continuing another from a cut. Holds the parent,
  `cut_entry_uuid` (stable) and `cut_line_no` (legacy), the cut role, and
  `prefix_line_count`: the first N lines of the fork file are inherited copies.
  Also the dropped tool_use ids, the anchor, and `created_by` (`app`,
  `claude_code`, `detected`).
- **app_prompt** (A): a prompt the app composed. Holds its kind (`fork_opening`,
  `new_session`, `thread_follow_up`, `continue`), template (`fork_quote_v1`,
  `verbatim`), the user's question, the exact composed text, the legacy prompt
  file, and an `is_reconstructed` flag for migrated rows.
- **prompt_attachment** (A): images sent with a prompt, in order.
- **run** (A): one CLI invocation. Holds:
  - what was launched: target, `--session-id`/`--resume`, requested model,
    preset, full argv, shell command for terminals, cwd, input/output format, and
    the stdin payload with base64 replaced by attachment references;
  - process facts: pid, status, start/end, exit code, signal, stdout, stderr;
  - `transcript_start_offset`/`transcript_end_offset`, the bytes of the
    transcript this run produced;
  - the stream-json `result` fields.
- **session_pref** (A): per-thread remembered model, preset and launch target.

### 4.7 Views (derived, not stored)
| View | Meaning |
|---|---|
| `v_fork_lineage` | depth and root of every fork (recursive, cycle-guarded) |
| `v_session_usage` | context size at the last reply, compactions, own token totals, reported cost (migration 0006, `docs/features/context-usage.md`) |

Table added by migration 0007 (`docs/features/lean-fork.md`): `lean_summary`, one row per
summarising call behind a lean fork (the headless session it used, parent and cut, the
fork once created, summariser key, model, focus, status, sizes, summary text, cost). A
fork is lean when its `done` row exists.

Table added by migration 0008 (`docs/features/merge-back.md`): `merge`, one row per merge of a
thread's result into its parent (thread, parent at merge time, mode `verbatim|summary`, status
`summarising|pending|used|dismissed|failed`, the text and its word count, for a summary the
summariser key, model, headless session id, cost and duration or error, and the `app_prompt` it
went into once used). Index `merge_parent_status (parent_session_id, status)`.
| `v_main_entry` | main-thread entries with `line_no`, `byte_offset`, `inherited` |
| `v_message` | what the transcript/thread panels render (ui_role, model, request id, API error) |
| `v_session_title` | title candidates and the effective title with its source |
| `v_session_leaf` | last main-thread entry: where `--resume` continues |
| `v_branch_point` | real branches (more than one human-prompt child) |
| `v_session_activity` | active run, open in a Claude Code process, last run status/stderr |
| `v_session_list` | sidebar: title, cwd, recency, message count, depth, root, origin, running |
| `v_tool_call` | both halves of each tool call |
| `v_response_cost` | per-response cost from `model_price`, flagged inherited |
| `v_session_cost` | Claude Code's cumulative cost and the part inherited by a fork |
| `v_chip` | numbered chips per host session with question, offsets, running |
| `v_run_entry` | exactly which entries a run produced |
| `v_redundant_marker_entry` | image-marker meta lines that duplicate an inline image |
| `v_app_tables` | the list of app-owned tables, for export/backup |

---

## 5. Design decisions and trade-offs

### 5.1 Keys: natural vs surrogate
- **`session.session_id` is the natural UUID**, used as the primary key. Claude
  Code mints it, it is globally unique, and it appears in file names, CLI flags
  (`--resume`, `--session-id`), `history.jsonl`, process locks and the legacy
  `forks.json`. The app mints it *before* the transcript exists (new session,
  fork). A surrogate would add a lookup to every join with no gain, and would not
  survive a rebuild.
- **Everything else has an INTEGER surrogate plus a UNIQUE natural key.** Entries:
  `UNIQUE(session_id, uuid)`. Responses: `UNIQUE(file_id, api_message_id)`. Tool
  calls: `UNIQUE(session_id, tool_use_id)`. Lines: `UNIQUE(file_id, line_no)`.
  Integer keys keep the FTS rowid mapping and cascades cheap. Entry UUIDs cannot
  be primary keys on their own, because fork copies repeat them (finding 4).
- **App tables reference mirror rows only through natural keys**, with DEFERRABLE
  INITIALLY DEFERRED FKs. Surrogates of mirror rows may change when a file is
  re-ingested; natural keys do not. Deferred checking lets the ingester delete a
  rewritten file's rows and re-insert them in one transaction, and SQLite still
  refuses a COMMIT that would orphan an anchor or fork.
- **Soft references** (plain indexed TEXT, no FK) are used where the referenced
  session may legitimately not exist: `history_prompt.session_id`,
  `sessions_index_entry.session_id`, `instruction_file.origin_session_id`,
  `cc_process.session_id` and `entry.origin_session_id`.

### 5.2 Mirror vs app, and what "rebuild" means
Claude Code's files remain the source of truth for transcripts. Rebuilds come in
three sizes:

- **Incremental re-scan**: the normal path (§6).
- **Re-ingest a file**: delete its `transcript_line` rows; `ON DELETE CASCADE`
  removes entries, blocks, tool calls, responses and metadata rows; then
  re-insert, all in one transaction.
- **Full rebuild**: reset every `source_file` offset and re-ingest with upserts.
  Session rows are upserted, never deleted, so app references stay valid.
  Starting from an empty file is also possible: export the tables in
  `v_app_tables` (`sqlite3 .dump`), recreate, ingest, then import.

App writes and ingestion share one database and one schema; no `ATTACH`. That
keeps cross-family joins (chips, titles, costs) simple and FK-checked.

### 5.3 Entry, response, block: three tables, not one "message"
Claude Code's unit of storage is a line holding one block. The API's unit is a
response holding several blocks and one usage. The UI's unit has been "one line =
one message bubble". The model keeps all three explicitly:

- `entry` is the tree node: what `parentUuid` points at and what the app cuts at.
- `model_response` is the generation: usage, model, request id and error, counted
  once.
- `content_block` holds ordered content, with nesting for tool results.

A "message" in the brief's sense is therefore `entry` (+ blocks) for the tree
and `model_response` for model, usage and cost. `v_message` gives the UI the
shape it uses today; grouping by `response_id` gives one bubble per API
response if the UI wants that later.

### 5.4 The tree, the linear view, forks and Claude Code's own branches
- **Representation**: an adjacency list (`entry.parent_uuid`), indexed by
  `(session_id, parent_uuid)` for children and `UNIQUE(session_id, uuid)` for
  parents. Closure tables, nested sets and materialised paths were rejected:
  transcripts are append-only, depth is up to several thousand nodes, and a
  recursive CTE over the unique index is O(depth) lookups (192 nodes in 3 ms
  here). Children lists are never stored (unlike Open WebUI's `childrenIds`).
- **Session leaf and linear view** (Claude Code's semantics, git's `log`):
  `v_session_leaf` is the last main-thread entry in file order. The linear view
  walks `coalesce(parent_uuid, logical_parent_uuid)` from the leaf (query Q6),
  which skips dead rewind branches and crosses compaction boundaries.
- **What the app shows today (file order)** is `v_message` ordered by `line_no`.
  It includes dead branches. Q6 makes the faithful path available, and
  `v_branch_point` lets the UI offer the alternatives.
- **"Linear view up to the cut"**: for a fork, the parent's view up to the cut is
  `v_message WHERE session_id = parent AND line_no <= fork.cut_line_no`. The
  stable form is "the ancestry of `cut_entry_uuid` in the parent", i.e. Q6 started
  from the cut entry instead of the leaf. The fork's own *thread* is
  `v_message WHERE session_id = fork AND inherited = 0`, where `inherited` means
  `line_no < fork.prefix_line_count`.
- **Why `prefix_line_count` and not a UUID comparison**: the app knows exactly how
  many lines it wrote when it forked, which is a fact of fork creation. For legacy
  forks the migration computes it once: leading lines of the fork file whose
  UUIDs exist in the parent, metadata lines included. Per-row comparison is still
  possible through `(session_id, uuid)` if ever needed.
- **Composition with Claude Code's branches**: a fork is a session, so its file
  can itself contain rewind branches and subagents, all modelled the same way.
  Forks of forks compose through `fork.parent_session_id` (`v_fork_lineage` gives
  depth and root). In git terms, each session is a branch ref and each fork is a
  branch created at `cut_entry_uuid`. Claude Code's own rewinds are sibling
  commits inside one branch's file. `created_by = 'detected'` exists so the
  ingester can record a session that starts with another session's lines (e.g. a
  future `--fork-session`) as a fork too.
- **Sidechains**: subagent entries live in `entry` with `subagent_id` set and
  `is_sidechain = 1`. Every main-thread view filters them out. The agent hangs
  off the tool call that spawned it, as an agent observation does in Langfuse.

### 5.5 Lossy project names
`project` *is* the encoded folder: that is the key Claude Code uses and the place
the app must write a fork file. The real directory is resolved, in order, from:

1. `sessions-index.json originalPath`;
2. the first entry `cwd` whose encoding equals the folder name;
3. the app's own input, for new sessions.

The method is recorded in `project.resolution`. `ambiguous` is recorded when two
distinct cwds encode to the same name. Directories are first-class (`directory`),
because cwd changes per line and history and settings refer to directories
directly. Git identity sits one level up (`git_repo` by common dir), so worktrees
of one repository group together.

### 5.6 Derived vs stored
**Stored**: facts read from files. Ingest-time classifications are stored too,
when they are pure functions of one line and are needed for filtering:
`entry.role`, `model.family`, `tool.kind/mcp_server`, and permission-rule parsing.

**Views, not stored**: titles; depth, root and breadcrumbs; leaf, path and
branches; message counts; last activity; inheritance; chips; running state;
costs; produced entries of a run; image de-duplication.

The rule is to materialise only when a measured query is too slow. Nothing was
(§9). Candidates if the dataset grows 10×: `last_activity_at` and
`message_count` on `session`, maintained by the ingester.

### 5.7 JSON columns: where and why
JSON is used only for genuinely open-ended payloads: `content_block.input_json`
(tool input), `model_response.usage_json` (the counters are also columns),
`entry.payload_json` (attachment object, compaction metadata, hooks),
`entry.extra_json` (unmapped keys, so new Claude Code fields are never lost),
`session_state.value_json`, `settings_file.content_json` (hooks, MCP servers,
autoMode), `subagent.meta_json`, `tool_call.permission_json`, `run.argv_json`
and `fork.dropped_tool_use_ids`. Everything the app filters or joins on is a
typed column.

### 5.8 Other decisions
- **Timestamps** are ISO-8601 UTC TEXT with milliseconds, as written by Claude
  Code. They sort lexicographically and are readable in `sqlite3`. Epoch-ms
  sources (history, cost-state `startTime`, sessions-index `fileMtime`) are
  converted at ingest; `file_mtime_ms` is kept raw where it is a file stamp.
- **CHECK-constrained enumerations** are used where the app owns the vocabulary
  (role, block type, run status, preset mode). Where Claude Code owns it
  (`subtype`, `entrypoint`, `stop_reason`, `permission_mode` on entries), the
  value is free TEXT, so a new Claude Code release cannot break ingestion. Unknown
  block types map to `other` with `raw_json`.
- **Runs**: "only one run per session at a time" is now a constraint, the
  partial unique index `run_one_active_per_session`. Runs survive restarts. On
  startup, rows in `starting`/`running` whose pid is gone become `lost`. Which
  entries a run produced is **exact**: the app records the transcript size before
  spawning and after exit, and `v_run_entry` joins lines by byte range. This is
  sound because transcripts are append-only and the app refuses concurrent runs
  on one session.
- **Anchors are separate from forks** (1:1 today). An anchor is a fact about a
  message, independent of what was done with it. Storing it separately leaves
  room for anchors without forks (comments, highlights) and keeps the resolution
  state (`resolution`, `resolved_start/end`, `render_version`) out of `fork`.
- **FTS placement**: one external-content index over `content_block.search_text`
  (`text` + `thinking` + string `tool_result`, nested blocks included without
  double counting) and one over `history_prompt.display`. Titles are few enough
  for `LIKE`. Searches exclude inherited fork prefixes by joining `v_main_entry`.
- **Size**: the prototype database is 269 MB for 477 MB of transcripts. The
  largest parts are entry metadata (~116 MB), blocks (92 MB), attachments (49 MB,
  mostly tool screenshots) and FTS (33 MB).

---

## 6. Ingestion design

### 6.1 Principles
- **Idempotent**: every insert is keyed by a natural UNIQUE key (`INSERT … ON
  CONFLICT DO NOTHING/UPDATE`). The file offset is advanced in the **same
  transaction** as the rows it covers, so a crash replays at most an
  uncommitted batch.
- **Incremental**: transcripts are append-only. The ingester remembers
  `ingested_offset` (always just after a `\n`) and only reads new bytes.
- **Tolerant**:
  - Only complete lines are consumed; a truncated last line waits for the next
    scan.
  - An unparseable but complete line becomes a `transcript_line` with
    `parse_error` and `raw`.
  - Unknown `type`s auto-register in `line_type` as `raw`.
  - Unknown keys go to `extra_json`.
  - Unknown block types become `other`.
- **Read-only** towards `~/.claude`, project directories and `/private/tmp`.

### 6.2 File state machine (per `source_file`)
On each scan, `stat` the file and compare it with the stored row:

| Observation | Action |
|---|---|
| size, mtime, inode unchanged | skip (cost: one `stat`) |
| inode same, size grew, `head_sha256` and `tail_sha256` (the 4 KiB ending at `ingested_offset`) unchanged | **append**: read `[ingested_offset, EOF)`, process complete lines, advance offset |
| size shrank, inode changed, or either hash differs | **rewrite**: in one transaction, delete the file's `transcript_line` rows (cascades), re-ingest from byte 0; deferred FKs re-validate app references at COMMIT; if COMMIT fails (an anchored entry disappeared), roll back, mark `status = 'conflict'` with the error, keep the old rows, surface it in the UI |
| file gone | `status = 'missing'`; keep rows (history stays browsable); optional purge command |
| whole-file kinds (settings, memory, sessions-index, meta.json, process locks) | compare `content_sha256`; on change replace that file's rows |

### 6.3 Order of work (one scan)
1. **Machine and projects**: upsert `machine`; list `~/.claude/projects/*` and
   upsert `project` rows.
2. **Main transcripts** (`<enc>/<uuid>.jsonl`): upsert `session`, then process
   lines in file order, one transaction per file. Per line:
   - Insert `transcript_line`.
   - Dispatch on `line_type.handling`:
     - **`entry`**:
       1. Upsert `directory` for `cwd`.
       2. Assistant lines: upsert `model` and `model_response` (first line wins).
       3. Insert `entry` with its classified role.
       4. Insert `content_block`s. Text blocks are scanned for image markers,
          which become `image_marker` rows, with the file read into
          `attachment`/`attachment_location` when present. Inline base64 images
          become `attachment` rows.
       5. Each `tool_use` inserts a `tool_call`. A `tool_result` sets
          `result_block_id` on its call and copies the permission fields and the
          `toolUseResult` scalars.
     - **`modeled`**: insert into the matching metadata table.
       `session-owner` also upserts `account` and `session.account_uuid`.
     - **`raw`**: keep `raw`.
     - **`reference_only`**: line row only.
   - Apply `ingest_omission` while building `extra_json`/`payload_json`, and set
     `entry.omitted`.
   - Set `session.launch_directory_id` from the first entry and resolve
     `project.directory_id` (§5.5).
3. **Subagents** (`<uuid>/subagents/agent-*.meta.json` then `.jsonl`): upsert
   `subagent`, then ingest its lines with `subagent_id` set. Results are paired
   by `(session_id, tool_use_id)`; a subagent result whose call is not yet seen
   is paired in step 7.
4. **sessions-index.json**: replace that file's `sessions_index_entry` rows; set
   `project.resolution = 'sessions_index'`.
5. **history.jsonl**: append rows to `history_prompt`/`history_paste` (FTS via
   triggers). Resolve paste-cache files into `attachment`.
6. **Settings, instructions, processes**:
   - `~/.claude/settings.json` and, for every known `directory`, its
     `.claude/settings.json` and `.claude/settings.local.json`, into
     `settings_file` + `permission_rule`;
   - `~/CLAUDE.md`, `~/.claude/CLAUDE.md` and each project root's `CLAUDE.md`,
     plus `projects/*/memory/*.md` (frontmatter parsed), into `instruction_file`;
   - `~/.claude/sessions/*.json` replace `cc_process` (secrets dropped).
7. **Derived pass** (cheap, idempotent):
   - pair any unpaired tool results;
   - link `subagent.spawn_tool_use_id` to tool calls;
   - resolve `image_marker.attachment_id` for files that appeared late;
   - `git rev-parse` for directories not yet checked (or older than a day) to
     fill `git_repo` and `directory.git_*`;
   - detect forks not created by the app: a session whose first entries' UUIDs
     equal another session's prefix gets `fork.created_by = 'detected'`.

FTS needs no separate step: triggers maintain it. `INSERT INTO content_fts(content_fts) VALUES('rebuild')`
is the repair command.

### 6.4 Scheduling and concurrency
- **One writer**: an ingester thread owns writes. API handlers enqueue app writes
  (fork, run updates) or perform short `BEGIN IMMEDIATE` transactions. WAL lets
  UI reads proceed during ingestion; `busy_timeout = 5000` absorbs contention.
- **Startup**: run migrations, reconcile `run`s (`starting`/`running` with dead
  pid → `lost`), then do a full scan. A first scan of this machine takes about
  20 s with stdlib `json`. The UI can show sessions as soon as step 2 has passed
  them, because each file commits on its own.
- **Live tail**: while a session is open or a run is active, re-scan that one file
  every 1 to 2 s (the UI already polls at 2 s). Appending a few lines costs one
  `stat`, one small read and one transaction. Every 30 to 60 s, run a cheap
  global stat sweep (191 files) to pick up external sessions.
  File-system events (`watchdog`) are an optional optimisation.

### 6.5 How app actions write
- **Fork** (`/api/fork`), steps 1 to 3 in one transaction:
  1. Write the fork transcript file, as today.
  2. Insert `session` (placeholder), `anchor`, `fork` (with `prefix_line_count` =
     lines written, `dropped_tool_use_ids`), `app_prompt` (`fork_opening`,
     composed text) and `prompt_attachment`s.
  3. Insert a `run` in state `starting` with `transcript_start_offset` = size of
     the new file.
  4. Spawn, then set `pid` and `running`.
  5. On exit, set `ended_at`, `exit_code`, stdout/stderr,
     `transcript_end_offset` and the result fields, then ingest the file.
- **New session**: the same, without anchor and fork; `app_prompt.kind =
  'new_session'`; `run.session_flag = 'session-id'`.
- **Follow-up / continue**: `app_prompt` (`thread_follow_up` or `continue`,
  verbatim) + `run`; upsert `session_pref`.
- **Open in Warp/Terminal**: `run` with `launch_target = 'warp'|'terminal'`,
  `status = 'launched'`, `shell_command`, and no stdout tracking.
- **Recommendation for the implementer**: always run headless with
  `--output-format stream-json --verbose` (stdin stays plain text unless images
  are attached). The stream then gives the exact `result` event (cost, turns,
  duration, `is_error`) and message UUIDs, at no cost. Plain-text stdout gives
  neither.

### 6.6 First-run migration of `forks.json` and `prompts/`
This runs once, after the first full scan, so that parent transcripts are
already ingested. It is guarded by `app_setting['legacy_import_done']` and fully
idempotent. For each `forks.json` item:

1. Ensure a `session` row; insert a placeholder if the file is missing.
2. **`root: true`** → `app_prompt(kind='new_session', template='verbatim')`.
   The composed text comes from `prompts/<id>.txt` when present; otherwise it is
   `question` with `is_reconstructed = 1`, because `forks.json` truncates to
   1000 characters.
3. **Fork**:
   - Look up the parent's entry at physical line `line` to get `cut_entry_uuid`;
     NULL if the parent is gone.
   - Missing `role` comes from that entry's type.
   - `prefix_line_count` is computed as in §5.4.
   - Insert `anchor` (`selection`; `offset` may be NULL in old rows), `fork`
     (`created_by = 'app'`, `created_at` from epoch `created`), and
     `app_prompt(kind='fork_opening', template='fork_quote_v1')`. The composed
     text comes from `prompts/<id>.txt`; if that is missing, it is recomposed
     with the v1 template and flagged `is_reconstructed`.
4. Copy `model`/`perm` to `session_pref`; legacy `perm` `""`/`null` becomes
   `'settings'`.
5. Create **no** `run` rows. There is no record of the past invocations, and
   inventing them would be worse than leaving the gap.
6. Afterwards, rename `forks.json` → `forks.json.migrated` and leave `prompts/`
   in place. The app no longer reads either. `localStorage` defaults move to
   `app_setting` on first UI load.

---

## 7. App functionality as queries

All of these were run against the prototype database built from this machine's
real data (§9). Timings are warm.

**Q1. Session list (sidebar)**: 16 ms for all 92 sessions; most of it is title
resolution.
```sql
SELECT session_id, title, title_source, cwd, last_activity_at, message_count,
       depth, root_session_id, origin, running, open_in_claude_code
FROM v_session_list
WHERE message_count > 0
ORDER BY last_activity_at DESC;
```

**Q2. Transcript view** (main thread, file order, blocks aggregated, duplicate
image markers hidden): 3 ms for 95 messages.
```sql
SELECT m.line_no, m.uuid, m.ui_role, m.model, m.timestamp, m.inherited,
       json_group_array(json_object(
           'type', b.block_type, 'text', b.text, 'tool', b.tool_name,
           'input', b.input_json, 'isError', b.is_error, 'attachment', b.attachment_id)
       ) AS blocks
FROM v_message m
JOIN content_block b ON b.line_id = m.line_id AND b.parent_block_id IS NULL
WHERE m.session_id = :session_id
  AND m.line_id NOT IN (SELECT line_id FROM v_redundant_marker_entry)
GROUP BY m.line_id
ORDER BY m.line_no;
```
(`json_group_array` keeps `b.position` order because the join walks
`content_block_order`. Add `ORDER BY` inside an aggregate subquery if the
planner changes.)

**Q3. Thread view** (only what the fork added after the cut): < 1 ms.
```sql
SELECT m.line_no, m.uuid, m.ui_role, m.model, m.timestamp
FROM v_message m
WHERE m.session_id = :fork_id AND m.inherited = 0
ORDER BY m.line_no;
```

**Q4. Chips and inline marks for the messages of a host session**: < 1 ms.
```sql
SELECT chip_no, entry_uuid, line_no, anchor_id, selection_text, char_offset,
       resolved_start, resolved_end, question, thread_session_id, running
FROM v_chip
WHERE host_session_id = :session_id
ORDER BY line_no, chip_no;
```

**Q5. Breadcrumbs (nested threads)**: 2 ms.
```sql
WITH RECURSIVE up(session_id, lvl) AS (
    SELECT :fork_id, 0
    UNION ALL
    SELECT f.parent_session_id, up.lvl + 1
    FROM up JOIN fork f ON f.session_id = up.session_id
    WHERE up.lvl < 64)
SELECT up.lvl, up.session_id, t.title
FROM up LEFT JOIN v_session_title t USING (session_id)
ORDER BY up.lvl DESC;
```
Children of a thread or of a message:
`SELECT session_id FROM fork WHERE parent_session_id = :id [AND cut_entry_uuid = :uuid] ORDER BY created_at;`

**Q6. Active linear path** (Claude Code's view; skips dead rewinds, crosses
compactions): 3 ms for 192 nodes. Start from `fork.cut_entry_uuid` instead of
the leaf to get "the parent up to the cut".
```sql
WITH RECURSIVE path(line_id, uuid, parent_uuid, logical_parent_uuid, depth) AS (
    SELECT e.line_id, e.uuid, e.parent_uuid, e.logical_parent_uuid, 0
    FROM v_session_leaf l JOIN entry e ON e.line_id = l.leaf_line_id
    WHERE l.session_id = :session_id
  UNION ALL
    SELECT p.line_id, p.uuid, p.parent_uuid, p.logical_parent_uuid, path.depth + 1
    FROM path JOIN entry p
      ON p.session_id = :session_id
     AND p.uuid = coalesce(path.parent_uuid, path.logical_parent_uuid))
SELECT m.* FROM path JOIN v_message m USING (line_id) ORDER BY path.depth DESC;
```

**Q7. Running state** (composer and chip spinners, plus "open in a terminal"
warnings): < 1 ms.
```sql
SELECT active_run_id IS NOT NULL AS running, open_in_claude_code,
       last_run_status, CASE WHEN last_run_status IN ('failed','lost') THEN last_run_stderr END AS error
FROM v_session_activity WHERE session_id = :session_id;
```

**Q8. Costs**: per model for a thread's own spend, and Claude Code's
authoritative totals.
```sql
SELECT model, count(*) AS responses, sum(input_tokens), sum(output_tokens),
       sum(cache_read_input_tokens), sum(cost_usd) AS list_price_usd
FROM v_response_cost
WHERE session_id = :session_id AND inherited = 0
GROUP BY model;

SELECT cumulative_cost_usd, inherited_cost_usd,
       cumulative_cost_usd - inherited_cost_usd AS own_cost_usd
FROM v_session_cost WHERE session_id = :session_id;
-- real data: fork 8c2944df -> 2.153 total, 2.097 inherited, 0.056 own
```

**Q9. Search** across all messages (fork prefixes excluded, so a passage is not
reported once per fork): 2 ms.
```sql
SELECT e.session_id, e.uuid, e.line_no, t.title,
       snippet(content_fts, 0, '[', ']', '…', 12) AS hit
FROM content_fts
JOIN content_block b ON b.block_id = content_fts.rowid
JOIN v_main_entry e   ON e.line_id = b.line_id
LEFT JOIN v_session_title t ON t.session_id = e.session_id
WHERE content_fts MATCH :query AND e.inherited = 0
ORDER BY rank LIMIT 50;
```
Typed-prompt search: `SELECT … FROM history_fts JOIN history_prompt ON history_id = history_fts.rowid WHERE history_fts MATCH :q`.

**Q10. Tool usage and denials across sessions**: 30 ms over 12k calls.
```sql
SELECT tool_name, count(*) AS calls, sum(is_error) AS errors,
       sum(permission_decision = 'reject') AS rejected
FROM v_tool_call GROUP BY tool_name ORDER BY calls DESC;
```

**Q11. What did a run produce?**
`SELECT * FROM v_run_entry WHERE run_id = :run_id ORDER BY line_id;`

**Q12. Rewind branches in a session**:
`SELECT * FROM v_branch_point WHERE session_id = :session_id;`

---

## 8. Package recommendation

| Need | Choice | Why |
|---|---|---|
| Database driver | **stdlib `sqlite3`** (Python 3.14 here bundles SQLite 3.53) | The schema is SQL-first: STRICT, partial indexes, deferred composite FKs, FTS5, recursive CTEs, views. An ORM adds nothing to those and hides them. No dependency. The app's queries are views plus parameterised SQL, which is easy to test. |
| Migrations | **`yoyo-migrations` 9.0** | Battle-tested and small. Migrations are **plain `.sql` files**, so `01-schema.sql` becomes `migrations/0001.baseline.sql` almost verbatim. It has rollback files, a migration lock, and tracking tables (`_yoyo_migration`, `_yoyo_log`); its Python API is `get_backend` / `read_migrations` / `apply_migrations` and runs at app startup. Two implementation notes: (1) drop `PRAGMA`s and `BEGIN/COMMIT` from the migration file (yoyo wraps each migration in a transaction; WAL and the per-connection pragmas are set in the app's `connect()`); (2) yoyo splits statements with `sqlparse`, so test the `CREATE TRIGGER … BEGIN … END` blocks. If splitting misbehaves, use a yoyo *Python* migration whose step calls `conn.executescript()`. |
| Alternative for migrations | `sqlite-utils` 4.x (`sqlite-utils migrate`, which absorbed the now-archived `sqlite-migrate`) | A good choice if the implementer also wants `sqlite-utils`' helpers for bulk upserts and inspection. Migrations are Python functions rather than SQL files, which suits a team that prefers Python. |
| Rejected | Alembic + SQLAlchemy | Needs SQLAlchemy metadata as the schema source. Autogenerate does not understand FTS5, triggers, partial indexes or STRICT. SQLite changes go through move-and-copy batch mode, which drops unnamed CHECK constraints (this schema has many) and fails with referencing FKs while `foreign_keys` is on. |
| YAML frontmatter (memory files) | **`python-frontmatter`** (PyYAML underneath) | The standard parser for `---` frontmatter; avoids a hand-rolled parser. |
| JSON parsing | stdlib `json` (optionally **`orjson`**) | Stdlib ingests this machine in ~20 s on first run and incrementally in milliseconds. Add `orjson` only if first-run time matters. |
| File change detection | stat polling (stdlib); optionally **`watchdog`** | `stat` on 191 files is sub-millisecond, and the UI already polls. `watchdog` (7.x) is the standard if push events are wanted later. |
| Dev tooling (not runtime) | `datasette`, `pytest` | `datasette forks.db` gives the critic, implementer and tester a browsable view of the model and views; `pytest` for the ingestion and query tests. |

All runtime additions go into `.venv` and into `requirements.txt` at the repo
root, per the brief: `yoyo-migrations`, `python-frontmatter`, and optionally
`orjson`/`watchdog`.

---

## 9. Validation performed

- `01-schema.sql` applied cleanly to a scratch database with the `sqlite3` CLI
  3.43.2 and with Python's sqlite3 3.53.4. `PRAGMA integrity_check` returns `ok`
  and `foreign_key_check` is empty.
- A throwaway prototype ingester (scratchpad, not a deliverable) loaded **all**
  real data with zero constraint violations: 92 sessions, 100 subagents, 90,532
  lines, 61,399 entries, 37,515 blocks, 10,032 responses, 12,043 tool calls, 274
  attachments, 20 image markers, 5,815 history prompts, and the legacy
  `forks.json` (11 forks, depth up to 3). It took 19 s and produced a 269 MB
  database.
- Every query in §7 was run against that database with plausible results. For
  example: chips numbered per host message, breadcrumbs 3 levels deep, fork own
  cost $0.056 vs $2.097 inherited, and search hits excluding inherited copies.
- **Deferred-FK rewrite semantics were tested**:
  - Deleting a parent transcript's rows and re-inserting the same UUIDs in one
    transaction commits, and all 11 anchors still resolve.
  - Deleting an anchored entry is refused at COMMIT (`FOREIGN KEY constraint failed`).
- Found during testing: Apple's `sqlite3` CLI defaults `trusted_schema=OFF`,
  which makes FTS5 writes inside triggers fail ("unsafe use of virtual table").
  The schema header sets `PRAGMA trusted_schema = ON`, and the app must do the
  same per connection. The database is app-owned, so this is safe.

---

## 10. Open questions (for the critic and implementer)

1. **Meaning of the snake_case `session_id` field** (finding 8). Evidence suggests
   "process/launch session that survives `/clear`". If confirmed, a view can
   expose `/clear` continuations as a lineage kind of their own. Until then it is
   stored raw in `entry.origin_session_id` and not interpreted.
2. **Claude Code's own `--fork-session` / `/branch`**: none on this machine. Do
   they copy UUIDs, as the app does? `fork.created_by = 'detected'` and the
   prefix heuristic assume they do.
3. **Retention**: Claude Code deletes old transcripts (`cleanupPeriodDays`). Should
   the database keep `missing` sessions browsable (current default) or purge
   them? Keeping them makes the DB, not the files, the long-term record for those
   sessions. That is a product decision.
4. **Image bytes in the DB** (`attachment.content`, 49 MB here, mostly tool
   screenshots): kept for simple serving and because scratchpad files under
   `/private/tmp` vanish on reboot. The alternative is storing only hashes and
   paths.
5. **Rendering offsets**: `anchor.char_offset` is relative to the text after
   marked + DOMPurify. `render_version` must be bumped when rendering changes,
   with anchors re-resolved (`resolution` / `resolved_*`). Should resolution run
   in the backend (by porting `locate`) or stay in the browser and be written
   back?
6. **Switching headless runs to `--output-format stream-json`** (§6.5) is a small
   behaviour change in `run_inline`. It gives exact cost and UUIDs; I recommend
   it.
7. **`model_price`** is empty by design (no authoritative price list on disk).
   `v_session_cost` (Claude Code's own numbers) is the cost of record, and
   `v_response_cost` is only as good as the prices someone enters.
8. **Transcript view: file order vs active path.** Today the app shows file
   order, including dead rewind branches. The model supports both (Q2 vs Q6). The
   UI decision is out of scope here.
9. **`file-history-*`, `queue-operation`, `api-request*` lines** are kept raw or
   reference-only. If a future feature (e.g. "what files did this thread change")
   needs them, they deserve tables. `file-history-delta.trackingPath` would map
   cleanly to a `file_change` table.
10. **Multiple machines**: `machine` allows it, but merging two machines'
    databases is not designed (paths differ, the same session cannot exist on
    both). Out of scope unless asked.
