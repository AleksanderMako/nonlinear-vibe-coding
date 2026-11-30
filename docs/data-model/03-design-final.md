# 03 — Final data model design: Claude Session Forks on SQLite

Stage 3 of the designer → critic → implementer → tester pipeline. This document
is self-contained and supersedes `01-design.md`. It folds in every finding of
`02-critique.md` (5 MUST FIX, 11 SHOULD FIX, 11 CONSIDER) and the coordinator's
request to make the model provider-aware. §14 maps each finding to what changed.

The DDL is `03-schema.sql`: 52 tables, 19 views, 38 indexes, 6 triggers and two
FTS5 indexes. It applies unchanged with the macOS `sqlite3` CLI 3.43.2 and with
Python's `sqlite3` (library 3.53.4), and through `yoyo-migrations` 9.0.0 once
PRAGMAs and BEGIN/COMMIT are stripped. All numbers in this document were measured
on this machine's real data; §10 lists the runs.

Contents

1. Summary
2. What the real data looks like
3. What was borrowed from existing tools
4. Architecture: core, Claude Code extension, app; providers and adapters
5. Entity model
6. Design decisions and trade-offs
7. Operations: database location, backup, recovery, several app processes, runs
8. Ingestion design
9. App functionality as queries
10. Verification
11. Implementation plan
12. Adding another provider
13. Open questions
14. Change log: critique findings and coordinator requests

---

## 1. Summary

- **Three table families.**
  - **Core** tables are provider-neutral: session, entry, model_response,
    content_block, tool_call, attachment, titles, costs and the rest. Any agent
    tool's transcripts map onto them.
  - **`cc_*` extension** tables hold what only Claude Code has, so the archive of
    this machine stays lossless.
  - **App** tables hold the app's own data: forks, anchors, prompts, runs,
    presets, preferences and instances.

  Each provider plugs in through an **adapter**: an ingester (its files into
  core plus extension rows) and a runner (continue or fork a session with a
  prompt, mapping the permission presets to its CLI flags). Only the Claude Code
  adapter is built in this round.
- **The database is the archive.** Claude Code deletes transcripts after about
  30 days (the oldest transcript here is exactly 30 days old, and only 78 of the
  830 sessions in `history.jsonl` still have one). Rows of deleted files are kept,
  so the database must be backed up (§7).
- **One lifetime rule.** Everything ingested from a file carries `file_id … ON
  DELETE CASCADE`. Re-ingesting a rewritten file means deleting its
  `source_file` row and ingesting again, in one transaction.
- **App data never blocks ingestion.**
  - App tables keep hard (deferred) foreign keys only to `session`, whose rows
    are never deleted.
  - They point at entries **softly**, by native id; broken references show up in
    `v_orphan_anchor` and `v_orphan_fork`.
  - There is no "conflict" freeze.
- **Three layers of a transcript**, kept apart:
  - `entry` is a tree node (one transcript line with an id);
  - `model_response` is one API call, holding the usage figures **from its last
    line**, because earlier lines carry streaming partials;
  - `content_block` holds the ordered content.
- **Most features are views:** titles, lineage and depth, the linear path, branch
  points, thread messages, per-message chips, running state, costs, search and
  orphans. Every example query answers in ≤ 34 ms warm on 92 sessions and 61.7k
  entries.

---

## 2. What the real data looks like

I read all transcript files read-only: 92 main transcripts and 101 subagent
transcripts, 477 MB at the time. I also read `history.jsonl`, the
`sessions-index.json` files, settings, 122 memory files, the process-lock files
and `/private/tmp/claude-502`. Nothing under `~/.claude` was modified.

1. **A response is split across lines, and early lines are streaming partials.**
   - Every assistant line holds exactly one content block, and one API response
     (`message.id`) spans 1 to 8 or more lines.
   - The **last** line carries the final `usage` and `stop_reason`. In 470
     responses the earlier lines differ, for example `output_tokens` 7, 7, 7,
     **827**.
   - Taking the first line undercounts output tokens by 6 % (9.76 M against
     10.38 M today). The ingester therefore applies "last line wins"
     (`ON CONFLICT … DO UPDATE`).
   - 2,185 responses legitimately end with `stop_reason: null` in the file, so
     NULL is data, not an ingest gap.
   - *(Corrected: `01-design.md` claimed the usage never differs.)*
2. **Retention.** Claude Code deletes transcripts after about 30 days
   (`cleanupPeriodDays` is not set here, so the default applies):
   - the oldest main transcript is dated 2026-10-31;
   - 830 sessions appear in history, but 78 still have a transcript;
   - 90 `sessions-index` entries point at deleted files;
   - forks and their parents will be deleted the same way.
3. **Subagents live in nested files.** Their transcripts are
   `projects/<enc>/<session>/subagents/agent-<id>.jsonl`, next to an
   `agent-<id>.meta.json` holding `{agentType, description, toolUseId, spawnDepth, …}`.
   Their lines carry the **parent's** `sessionId` and `isSidechain: true`.
4. **`parentUuid` fan-out is mostly parallel tool use.** There are 1,941
   multi-child nodes, and all of them are a tool_use line with two children:
   the next assistant line and the result. Only **14 real branches** exist: two
   human prompts under one parent (interrupt and resubmit, or `/rewind`). So a
   branch point is defined as more than one human-prompt child.
5. **Entry ids are not unique across files.** App forks copy parent lines
   verbatim, apart from `sessionId`. Identity is therefore (session, thread,
   native id). No file contains a duplicate id today. A main thread and a
   subagent could in principle repeat one, so `thread_key` separates them.
6. **Compaction.** A `compact_boundary` line has `parentUuid: null` plus a
   `logicalParentUuid`; there are 19. Linear walks follow
   `coalesce(parent, logical_parent)`.
7. **`cwd` and `gitBranch` change inside a session** (28 and 45 sessions), so
   they are stored per entry. The launch directory is the first entry's `cwd`.
8. **The encoded project folder name is lossy**, for example `.superset` becomes
   `-superset`. For 7 of 91 sessions the most common `cwd` does not encode to the
   folder name, and only 5 of 35 folders have `sessions-index.json`
   (`originalPath`).
9. **A second session id field.** A snake_case `session_id` field on about 12k
   lines differs from `sessionId`. It looks like the id of the process session
   that survives `/clear`. It is stored raw in `cc_entry.origin_session_id` and
   not interpreted (§13).
10. **`cost-state` is cumulative and copied into forks.** Fork `8c2944df` reports
    $2.153, of which $2.097 is inherited.
11. **`last-prompt.leafUuid` is not the leaf** in 35 of 92 sessions. The leaf is
    the last main-thread entry in file order.
12. **Headless runs are visible.** `entrypoint = 'sdk-cli'` marks them. `promptId`
    groups a turn.
13. **Approvals and tool results.** Tool results carry `permissionDecision` and
    `toolDenialKind`. `toolUseResult` is a 75 MB structured duplicate; its
    scalars are kept. Large outputs are persisted to
    `<session>/tool-results/*.txt`.
14. **Nested tool results.** 1,294 tool_result blocks have list content
    (text, image and tool_reference children).
15. **API errors** are synthetic assistant lines: model `<synthetic>`,
    `isApiErrorMessage`, `error`, `apiError`, `apiErrorStatus` 429.
16. **Bulky, unused data:**
    - thinking `signature` (21 MB);
    - `wireToolInputs` (14.5 MB);
    - attachment `rendered` (16 MB);
    - `serverClassifierContext` (6.7 MB);
    - prompt snapshots and tool or skill catalogues (35 MB);
    - `api-request` lines (6 MB).

    None of these is copied (`ingest_omission`, `line_type`). The bytes stay
    addressable through `transcript_line.byte_offset` while the file exists.
17. **Memory files.** All 122 were parsed:
    - 107 parse as YAML;
    - one (`project_prospector_tool.md`) has an unquoted `: ` inside
      `description` and fails in YAML, so it needs a lenient fallback;
    - 14 have no frontmatter;
    - the type is in `metadata.type` (98) or at the top level (9), and
      `originSessionId` sits in either place too.
18. **Process locks.** `~/.claude/sessions/<pid>.json` holds pid, `procStart`,
    `sessionId`, cwd and status (busy or idle), plus secrets (`peerToken`,
    `messagingSocketPath`), which are never copied.
19. **Scratch images.** `/private/tmp/claude-<uid>/<enc>/<session>/{scratchpad, images/<n>.png, tasks/<id>.output}`.
    Image markers and inline images share the turn's `promptId`.
20. **Existing app bugs to fix during implementation.**
    - `server.py` reads `o.get("title")` on `ai-title` lines, but the key is
      `aiTitle`.
    - `fork_session` uses `splitlines()`, which also splits on U+2028/U+2029,
      `\x85` and `\x0c`, and re-serialises lines with `json.dumps`. It should
      split on `b"\n"` and copy the raw bytes.

---

## 3. What was borrowed from existing tools

| Source | What it does | Borrowed / rejected |
|---|---|---|
| Simon Willison's `llm` logs.db — <https://llm.datasette.io/en/stable/logging.html> | `threads` (tip pointer, `forked_from`), `turns` (one model call with usage), hash-keyed `messages`, ordered `parts` (`position`, `type`, `tool_name`, `payload`), content-addressed `attachments` with an ordered junction, `tool_calls`/`tool_results` by call id, FTS5 over responses as external content. | **Borrowed**: content-addressed `attachment` with an ordered junction (`prompt_attachment.position`); one row per model call holding usage, separate from content (`model_response`); typed, ordered parts with a JSON remainder (`content_block`); `forked_from` (`fork.parent_session_id`); external-content FTS5. **Rejected**: hash-shared messages. Fork copies can differ at the cut, the files are the source while they exist, and the duplicated prefix is bounded. Sharing is expressed through `fork.inherited_until_seq` and native-id equality instead. The sync triggers are not llm's; they come from the FTS5 docs. |
| Langfuse — <https://langfuse.com/docs/observability/data-model>, <https://langfuse.com/docs/observability/features/observation-types> | Session ⊃ trace ⊃ observations typed `generation` (usage and cost), `tool`, `agent`, `span`. | The generation, tool and agent split: `model_response`, `tool_call`, and `subagent` hung off the tool call that spawned it. Usage counters are columns plus `usage_json`. A turn (`turn_id`) plays the role of a trace. |
| LangSmith run format — <https://docs.langchain.com/langsmith/run-data-format> | `run`: type, start/end, inputs/outputs, error, parent/trace, `dotted_order`, tokens and cost. | `run` with explicit lifecycle, captured outputs, and the cost the provider reports (`result_cost_usd`). `dotted_order` was rejected; `parent_native_id` plus a recursive CTE is enough. |
| Open WebUI chats — <https://github.com/open-webui/open-webui/blob/main/backend/open_webui/models/chats.py> | Messages in their own table, a `parentId` tree, `current_message_id` as the active leaf. | An adjacency list plus an explicit leaf (`v_session_leaf`). Storing `childrenIds` was rejected as redundant. |
| git — <https://git-scm.com/book/en/v2/Git-Internals-Git-Objects>, <https://git-scm.com/book/en/v2/Git-Branching-Branches-in-a-Nutshell> | Commits form a DAG by parent pointers; branches are refs to tips. | The mental model: an entry is a commit, a session is a branch ref, the linear view is the ancestry of the leaf, a fork is a branch created at a commit (`cut_native_id`), and rewinds are sibling commits. |
| SQLite FTS5 — <https://www.sqlite.org/fts5.html> | External content; *"the responsibility of the user to ensure … consistent"*; the documented insert/delete/update triggers; `rebuild`; `integrity-check`. | The trio of triggers **exactly as documented, without WHEN clauses**, on a dedicated `search_doc` table, so `rebuild` and the triggers index the same rows and `integrity-check` passes. |
| SQLite STRICT, foreign keys and pragmas — <https://www.sqlite.org/stricttables.html>, <https://www.sqlite.org/foreignkeys.html>, <https://www.sqlite.org/pragma.html#pragma_trusted_schema>, <https://litestream.io/tips/> | STRICT needs 3.37. Foreign keys are per connection, a no-op inside a transaction, and deferrable. WAL with `synchronous=NORMAL`, `busy_timeout`. | All tables STRICT. Deferred foreign keys to `session` only. Pragmas set by `connect()`, which asserts `foreign_keys = 1`. `trusted_schema = ON`, because Apple's CLI defaults it to OFF and then refuses FTS writes from triggers. |
| Bare columns in aggregates — <https://www.sqlite.org/lang_select.html#bareagg> | `max()` picks the row that bare columns come from. | Used in `v_fork_lineage` and `v_session_leaf`. |
| Migrations — yoyo <https://ollycope.com/software/yoyo/latest/>, sqlite-utils 4 (absorbed the archived `sqlite-migrate`) <https://github.com/simonw/sqlite-migrate>, Alembic batch mode <https://alembic.sqlalchemy.org/en/latest/batch.html> | yoyo: plain SQL files, per-migration transaction, lock. Alembic on SQLite: move-and-copy, which drops unnamed CHECK constraints and fails with referencing foreign keys. | yoyo (§11.1). |

---

## 4. Architecture

```
            ┌─────────── provider adapter (one per tool) ────────────┐
 files on   │ ingester: native files → core rows (+ cc_* rows)        │      app (server.py)
 disk  ───► │ runner:   prompt + preset + target → CLI argv → run row  │ ◄──  forks, anchors,
            └──────────────────────────┬──────────────────────────────┘      prompts, runs
                                       ▼
   CORE (provider-neutral)     session, subagent, entry, model_response, content_block,
                               search_doc, tool, tool_call, attachment(+location),
                               session_title, cost_snapshot(+model), pr_link, compaction,
                               history_prompt(+paste), instruction_file, directory, git_repo,
                               source_file, transcript_line, file_kind, line_type, ingest_omission
   CC_* (Claude Code only)     cc_project, cc_session, cc_account, cc_entry, cc_response,
                               cc_session_state, cc_artifact_link, cc_sessions_index_entry,
                               cc_image_marker, cc_settings_file, cc_permission_rule, cc_process
   APP                         provider, app_instance, launch_target, permission_preset(+args),
                               app_setting, anchor, fork, app_prompt, prompt_attachment, run,
                               session_pref
```

**Session identity: one `session_id` key, with `(provider, native_session_id)`
unique.** `session.session_id` (TEXT, 36 characters) is the app-wide key:

- For `claude_code` it **equals** the native session UUID. A CHECK enforces this,
  so existing ids in file names, CLI flags, `forks.json` and URLs keep working
  unchanged.
- For any other provider it is
  `uuid5(UUID('91dae4b2-8b5e-4ce8-89bb-c235a16312c2'), provider + ':' + native_id)`.
  This is deterministic: ids from different tools cannot collide, and an export
  restores to the same keys.

I rejected a composite primary key `(provider, native_id)` because every app
table would then need two-column foreign keys. I rejected an integer surrogate
because it would not survive the JSON export and restore of §7.

**Where Claude-only facts live.** Core column names and checks carry no
Claude-only meaning. For example:

- `uuid` became `native_id`; `promptId` became `turn_id`;
- `tool_use` blocks are `tool_call` blocks, identified by `call_id`;
- `cache_creation_input_tokens` became `cache_write_tokens`;
- `permissionDecision` became `approval`;
- presets map to CLI flags in `permission_preset_args` per provider.

Claude-only attributes live in `cc_*` tables keyed 1:1 to the core row
(`cc_entry`, `cc_response`, `cc_session`). The open-ended remainder goes in the
core `payload_json`/`extra_json`/`usage_json` columns, whose content is
provider-defined by comment.

---

## 5. Entity model

Conventions: STRICT tables; ISO-8601 UTC text timestamps; 0/1 booleans; JSON
with `json_valid` checks, only for open-ended payloads.

### 5.1 Providers, files, bookkeeping (core)
- **provider**: an agent tool. Holds its storage format, whether an ingester and a
  runner exist, and its adapter module. Seeded with `claude_code`.
- **machine**: the computer and OS account.
- **file_kind**: kinds of files an ingester reads, each with an owning provider
  (NULL means the app's own legacy files) and whether it is read incrementally
  by offset or as a whole file.
- **source_file**: every file read. Holds provider, kind, stat fingerprint, the
  consumed offset and line count, head and tail hashes (rewrite detection),
  `rewrite_count` and `status` (`pending`, `ok`, `missing`, `error`), with
  `missing_since`. **Deleting a row deletes everything ingested from it.**
- **transcript_line**: physical lines of JSONL files. Holds `line_no`, byte
  offset and length, native type, parse error, and raw text only for `raw` types
  and parse errors.
- **line_type** (per provider): how lines *without* an id are handled (`modeled`,
  `raw`, `reference_only`). Any line with an id and a timestamp becomes an entry,
  whatever its type. Unknown types register themselves as `raw`.
- **ingest_omission** (per provider): keys, attachment types and block keys that
  are deliberately not copied.

### 5.2 Places (core)
- **git_repo**: a repository, keyed by its common git dir so worktrees group
  together. Holds the origin URL and `github_slug`, which joins `pr_link`.
- **directory**: every real working directory seen, with git info and whether it
  exists.

### 5.3 Conversations (core)
- **session**: `session_id` (see §4), provider, native id, main transcript file,
  launch directory. Rows are never deleted.
- **subagent**: a side thread run by a sub-agent. Holds the native agent id, its
  file, type, description, the call that spawned it, and `meta_json`.
- **model / model_price**: models as reported (vendor, free-text family) and
  optional list prices.
- **model_response**: one model call. Holds the native message id, request id,
  model, requested model, stop reason, generic token counters (input, output,
  cache write, cache read, reasoning) plus `usage_json`, error fields,
  `first_seq`/`last_seq`/`part_count` and the first timestamp. Last part wins.
- **entry**: a tree node. Columns:
  - position: `file_id`, `seq` (its order in the file, which for Claude is the
    line number);
  - identity: `session_id`, `subagent_id`, and `thread_key` (`''` for the main
    thread);
  - tree: `native_id`, `parent_native_id`, `logical_parent_native_id`;
  - kind: `native_type`/`native_subtype` and `role` (`human`,
    `subagent_prompt`, `assistant`, `tool_result`, `meta`, `command`,
    `task_notification`, `compact_summary`, `system`, `context`, `other`);
  - per-entry context: `timestamp`, `directory_id`, `git_branch`, `turn_id`;
  - links and payloads: `response_id`, `payload_json`, `extra_json`, `omitted`.
- **content_block**: ordered blocks (`text`, `thinking`, `redacted_thinking`,
  `tool_call`, `server_tool_call`, `tool_result`, `tool_reference`, `image`,
  `document`, `other`). Tool results with list content have child blocks.
- **search_doc**: cleaned, searchable text per block (`prompt`, `reply`,
  `thinking`, and optionally `tool_output`). This is the FTS content table.
- **attachment / attachment_location**: content-addressed bytes (sha256) and
  where copies live on disk.
- **tool / tool_call**: the tool dimension (built-in or MCP), and each call
  paired with its result. Holds error, interrupted, output path and approval
  (`accepted`/`rejected` with reason and JSON).
- **session_title**: titles reported by the tool (`ai`, `custom`,
  `provider_summary`), one row per report.
- **cost_snapshot / cost_snapshot_model**: provider-reported cumulative cost and
  per-model breakdown.
- **pr_link**: pull requests a session linked to.
- **compaction**: details of context-compaction events.
- **history_prompt / history_paste**: the cross-session prompt history and its
  pastes.
- **instruction_file**: instruction and memory files (`user_instructions`,
  `project_instructions`, `local_instructions`, `memory_index`, `memory`), with
  frontmatter fields and which parser succeeded.

### 5.4 Claude Code extension (`cc_*`)
- **cc_project**: a folder under `~/.claude/projects`, linked to its resolved
  directory, with the resolution method.
- **cc_session**: per-session Claude data (project folder, account).
- **cc_account**: account and organisation UUIDs.
- **cc_entry**: per-line CLI metadata: version, entrypoint, user type,
  `isSidechain`, `isMeta`, permission mode, prompt source, turn origin, origin
  kind, API block index, durations, level, system content, the snake_case
  `session_id`, agent id, slug, source tool assistant uuid.
- **cc_response**: Anthropic usage details: effort, service tier, speed, geo,
  stop sequence, 5-minute and 1-hour cache writes, web search and fetch counts,
  `apiError`.
- **cc_session_state**: latest-wins state lines (`mode`, `permission-mode`,
  `last-prompt`, `tools-used`, `session-owner`, `atis-latch`).
- **cc_artifact_link**: `frame-link` lines.
- **cc_sessions_index_entry**: mirror of `sessions-index.json`.
- **cc_image_marker**: `[Image #N: source: …]` markers.
- **cc_settings_file / cc_permission_rule**: settings files, with
  `cleanupPeriodDays` pulled out, and allow/deny/ask rules.
- **cc_process**: live process locks, including `procStart`, without secrets.

### 5.5 App
- **app_instance**: one running copy of the app. Holds pid, process start time,
  entrypoint, port and heartbeat.
- **launch_target**: `inline`, `warp`, `terminal`.
- **permission_preset**: provider-neutral presets with a risk level.
- **permission_preset_args**: the argv a preset means for one provider. Missing
  row = unsupported.
- **app_setting**: app-wide settings (default model, default preset,
  `index_tool_output`, `legacy_import_done`).
- **anchor**: a highlighted passage. Holds session, entry native id (soft), seq,
  selection text and `char_offset` (in the browser's rendered text).
- **fork**: parent, `cut_native_id` (soft), `cut_seq`, `cut_role`,
  `inherited_until_seq` (exclusive), dropped call ids, anchor, `created_by`
  (`app`, `provider`, `detected`).
- **app_prompt / prompt_attachment**: composed prompts (kind, template, question,
  exact composed text, legacy file, reconstructed flag) and their images.
- **run**: one CLI invocation. Holds:
  - what was launched: provider, mode `new`/`resume`, target, model, preset,
    argv, shell command, cwd, stdin and output formats, stdin payload;
  - who owns it: the owner instance, the child's pid and process start time;
  - outcome: status, times, exit code, signal, stdout/stderr file paths plus
    their tails;
  - the transcript byte range the run grew;
  - what the CLI reported (`reported_*`, `result_*`).
- **session_pref**: per-thread remembered model, preset and target.
- **view_event** (migration 0003): the user opened a session on the main screen
  (`main`) or as a thread (`thread`); time and app instance. Feeds the
  "last interacted" ordering (`docs/features/last-interacted-ordering.md`).

### 5.6 Views

| View | Purpose |
|---|---|
| `v_fork_lineage` | depth and root of every fork |
| `v_main_entry` | main-thread entries of a session's own file, with `inherited` |
| `v_message` | what the transcript and thread panels render |
| `v_block` | top-level blocks with tool-result children folded back into `text` |
| `v_session_title` | title candidates and the effective title with its source |
| `v_session_leaf` | last main-thread entry (where a resume continues) |
| `v_branch_point` | real branches (more than one human-prompt child) |
| `v_dangling_parent` | health: main-thread entries whose parent is missing (expect 0) |
| `v_session_activity` | active run, open in a CLI process, last run status and stderr |
| `v_session_list` | sidebar: title, cwd, recency, `message_count`, `own_message_count`, depth, origin, `transcript_status`, running |
| `v_tool_call` | both halves of each tool call |
| `v_response_cost` | per-response list-price cost, flagged when inherited |
| `v_session_cost` | provider-reported cumulative cost and the part a fork inherited |
| `v_chip` | chips numbered **per anchored message** |
| `v_orphan_anchor`, `v_orphan_fork` | app references whose target entry is not in the database |
| `v_run_entry` | exactly which entries a run produced |
| `v_redundant_marker_entry` | image-marker lines duplicating an inline image |
| `v_session_interaction` | (0003) own `last_interacted_at` = latest own message, run start/end, view |
| `v_session_effective` | (0003) `effective_last_interacted_at` = max over the session and its fork descendants |
| `v_app_tables` | app-owned tables, for export and restore |

---

## 6. Design decisions and trade-offs

### 6.1 Keys
- **Sessions**: a natural text key, with the provider-aware rule of §4.
- **Everything else**: an INTEGER surrogate plus UNIQUE natural keys:
  - `entry (session_id, thread_key, native_id)` and `(file_id, seq)`;
  - `model_response (file_id, native_message_id)`;
  - `tool_call (session_id, thread_key, call_id)`;
  - `transcript_line (file_id, line_no)`.
- **App → mirror references**:
  - **hard** (deferred foreign key) to `session` only, because sessions are never
    deleted;
  - **soft** to entries: `anchor (session_id, entry_native_id)`,
    `fork (parent_session_id, cut_native_id)`, both indexed.

  This is the deliberate change from stage 1. With hard foreign keys to entries,
  a transcript that Claude Code rewrites or deletes would either block ingestion
  or make a rebuild fail (critique M2). Integrity is checked by views instead of
  constraints.
- **Orphan status is a view, not a column.** The critic proposed
  `anchor.status`. A stored status would need re-computing after every ingest
  and could drift; `v_orphan_anchor` costs one indexed lookup per anchor.

### 6.2 The database is the archive
- A file that disappears is marked `missing` (`missing_since`). All its rows stay
  and the session remains browsable (`v_session_list.transcript_status`).
- Consequence: the database can no longer be rebuilt from disk alone, so backups
  are mandatory (§7.2).
- A **rewritten** file (one that shrank, changed inode, or whose head or tail
  hash differs) is re-ingested. Content that vanished from the file vanishes
  from the database, and app references to it become orphans: visible, never
  blocking.
- An optional, explicit purge command (never automatic) removes `missing` files'
  rows that no app row references.
- The app may *offer* to set `cleanupPeriodDays` in `~/.claude/settings.json`,
  but only with the user's consent and never silently.

### 6.3 Entry, response and block
The tree node is what `parentUuid` points at and where the app cuts. The
response is the unit of usage. The block is the unit of content. Usage is stored
once per response, from the **last** line (§2.1). `v_message` gives the UI one
row per line, as today; grouping by `response_id` gives one bubble per API call
if the UI wants that later.

### 6.4 Tree, linear view, forks, branches
- **Adjacency list.** Children are found through `entry_children (session_id,
  thread_key, parent_native_id)`. A 2,032-node path walk takes 5 ms (Q6), so
  nothing is materialised.
- **The linear view** walks `coalesce(parent, logical_parent)` from
  `v_session_leaf`. "The parent up to the cut" is the same walk started at
  `cut_native_id`.
- **The thread view** is `v_message WHERE session_id = fork AND inherited = 0`,
  where `inherited` means `seq < inherited_until_seq`.
- **`inherited_until_seq` is exact.** It is the number of non-empty parent lines
  in `0..cut_seq`, i.e. the lines the app copied. The stage-1 heuristic counted 9
  resume-written metadata lines as inherited on every fork (critique S2).
  Measured: cut 74 gives 75.
- **Composition.** Forks of forks compose through `fork.parent_session_id`.
  Claude Code's own rewinds are sibling human prompts inside one file
  (`v_branch_point`). Subagents are separate threads (`thread_key`).

### 6.5 Derived vs stored
- **Stored**: facts from the files, plus ingest-time classifications that are
  pure functions of one line (`role`, model family, tool kind, rule parsing,
  cleaned `search_doc.body`).
- **Views**: everything else.
- **Candidates to materialise only if measured slow**: last activity and message
  counts on `session`, and an "on active path" flag. Today Q1 takes 34 ms warm.

### 6.6 JSON
JSON columns are used only for open-ended payloads:

- tool input (`input_json`);
- the full usage object (`usage_json`);
- type-specific payloads (`payload_json`) and unmapped native keys (`extra_json`);
- state values;
- settings content;
- subagent meta;
- approval details;
- argv;
- dropped call ids.

### 6.7 Full-text search
- **`search_doc` + `search_fts`.**
  - `search_doc` holds only searchable rows, with reminder boilerplate stripped.
  - `search_fts` uses external content with the documented triggers, so
    `integrity-check` passes (it did not in stage 1, critique M3).
  - `snippet()` works because content is available (a contentless index could
    not return snippets).
- **Scope** (critique C3): by default human prompts, assistant text and thinking
  (4,770 rows). Tool output (35 MB of text) is opt-in via `index_tool_output`.
  Searches exclude inherited fork prefixes and subagents through `v_main_entry`.
- **Titles** use the same cleaned first prompt.

### 6.8 Size
- Measured: 217 MB (was 269 MB). The largest parts are `content_block` 67 MB,
  `attachment` 49 MB (mostly tool screenshots) and `entry` 29 MB.
- Expected growth is about 2.4 MB per session, roughly 1.5 to 2 GB a year with
  archiving.
- `auto_vacuum = INCREMENTAL` is set in migration 0001. The app runs
  `PRAGMA optimize` on close and `incremental_vacuum` after a purge.
- Copying content (instead of keeping only offsets into the files) is right
  *because* the files disappear after 30 days (critique C1).

---

## 7. Operations

### 7.1 Database location
- **Path**: `~/Library/Application Support/claude-session-forks/forks.db`. This
  folder is the *app data directory*; it also holds `backups/`, `runs/` (run
  stdout and stderr files) and `export/`.
- **Overrides**:
  - `CLAUDE_FORKS_HOME` moves the whole app data directory;
  - `CLAUDE_FORKS_DB` names the database file;
  - `CLAUDE_FORKS_CLAUDE_DIR` points the Claude Code adapter at a fixture
    `~/.claude` (default `~/.claude`). Tests use these.
- **Not under `~/Desktop` or the repo.** Synced folders upload the `-wal` and
  `-shm` files independently, which can corrupt a WAL database.
- **`.gitignore`** adds `*.db`, `*.db-wal`, `*.db-shm`, `backups/`, `runs/` and
  `export/`.

### 7.2 Backup
- **When**: at startup if the last backup is more than 24 h old, then daily while
  running.
- **What**:
  - `VACUUM INTO 'backups/forks-YYYYMMDD.db'`, keeping the 7 most recent;
  - `export/app-YYYYMMDD.json`, every row of the `v_app_tables` tables plus the
    `session` rows they reference (provider, native id). It is a few hundred KB
    and survives schema changes.

### 7.3 Recovery
At startup, run `PRAGMA quick_check`. If it fails, or the file is missing:

1. Move the damaged file to `forks.db.corrupt-<ts>`.
2. Create a new database via migrations and run a full scan.
3. Restore, in order:
   - the newest healthy backup (copy it in place, then re-scan);
   - otherwise, the newest JSON export into the app tables;
   - otherwise, re-import the legacy `forks.json.migrated` and `prompts/`.
     These legacy files are therefore **kept**, not deleted.

Mirror rows of transcripts that Claude Code has already deleted can only come
back from a backup. This is the reason backups exist.

### 7.4 Several app processes
The app can run as a window (`app.py`), as `./run.sh --browser`, and as
`server.py`, possibly at the same time. I chose **multi-instance support**
rather than a lock file, because the brief names all three ways of running it.

- Each process registers an `app_instance` row (uuid, pid, process start time)
  and heartbeats every 10 s.
- **Every write is a short `BEGIN IMMEDIATE` transaction.** An ingest batch
  re-reads its `source_file` row *inside* the transaction, then stats and reads
  the file. A second process therefore waits and then sees the advanced offset.
  `transcript_line` inserts never use `ON CONFLICT DO NOTHING`: a conflict
  aborts and rolls back that file's batch, which is retried on the next scan.
- One-time jobs (legacy import, fork detection) check their guard row inside the
  write transaction.
- Verified: two ingesters started at the same moment on an empty database both
  exit 0, the counts equal a single run, and the FTS integrity check passes
  (§10).

### 7.5 Run lifecycle
1. **Insert.** In one transaction:
   - the `run` row (`starting`, `owner_instance_id`);
   - its `app_prompt`;
   - for a fork: the `session` placeholder, `anchor` and `fork`;
   - `transcript_start_offset` = the current transcript size.
2. **Spawn.** The child's stdout and stderr go to `runs/<run_uuid>.out` and
   `.err` (files, not pipes, so output survives an app crash and the child
   cannot die of SIGPIPE). Set `pid`, `proc_started_at` (via `psutil`) and
   `running`.
3. **While running.** Parse `.out` incrementally (stream-json, §11.5): the
   `system/init` event fills `reported_*`.
4. **On exit.** Set `ended_at`, `exit_code`/`signal`, the `result_*` fields from
   the `result` event, the stdout/stderr tails and `transcript_end_offset`. The
   status is `succeeded` or `failed`. Then ingest the transcript.
5. **Reconciliation** runs in every instance on every poll (about 2 s):
   - a run in `starting`/`running`/`orphaned` whose owner instance is dead
     (heartbeat older than 30 s and pid gone or with a different start time)
     becomes `orphaned`;
   - if the child pid is alive with the same start time, a live instance adopts
     it and watches it;
   - once the child is gone, the run becomes `lost` (exit code unknown), with
     `ended_at` and the transcript end offset set.

   The partial unique index `run_one_active_per_session` blocks a new run only
   while a run is `starting`, `running` or `orphaned` (child still alive). A dead
   owner therefore cannot block a session forever (critique M4).

---

## 8. Ingestion design

### 8.1 Principles
- **Idempotent.** Natural-key uniqueness, and the offset advances in the same
  transaction as the rows it covers.
- **Incremental.** Append-only files are read from `ingested_offset`.
- **Tolerant.**
  - Only complete (`\n`-terminated) lines are consumed.
  - Unparseable lines are kept, with `parse_error` and `raw`.
  - Unknown `type`s auto-register.
  - Any line with an id and a timestamp becomes an entry (`role 'other'` if the
    type is unknown).
  - Unknown keys go to `extra_json`, and unknown block types become `other`.
  - A duplicate `(session, thread, native_id)` keeps its `transcript_line` with
    `parse_error = 'duplicate id'` and no entry, without aborting the file.
- **Read-only** towards `~/.claude`, project directories and `/private/tmp`.
- **Never blocked by app data.**

### 8.2 File state machine (per `source_file`; inside `BEGIN IMMEDIATE`)

| Observation | Action |
|---|---|
| size, mtime and inode unchanged | update `last_scanned_at`; done |
| same inode, grew, head and tail hashes match | **append**: read `[ingested_offset, EOF)`, complete lines only, advance |
| shrank, inode changed, or a hash differs | **rewrite**: `DELETE FROM source_file WHERE file_id = ?` (cascades every derived row; `session.file_id` and `subagent.file_id` are set NULL), insert a fresh row with `rewrite_count + 1`, relink, ingest from 0. App rows are untouched; vanished targets show up as orphans |
| not on disk any more | `status = 'missing'`, `missing_since = now`; rows kept |
| reappears | treated as a rewrite by fingerprint |
| whole-file kinds (settings, memory, sessions-index, meta.json, process lock) | if `content_sha256` changed: delete the `source_file` row and insert again |
| any exception | `ROLLBACK`; in a separate transaction set `status = 'error'` and `error`; retried next scan |

### 8.3 Order of one scan (Claude Code adapter)
1. **Machine and projects.** Upsert `machine` and the `cc_project` rows.
2. **Main transcripts.** For each, upsert `session` + `cc_session`, then ingest
   the file. Per line:
   - **`uuid` + `timestamp` → `entry`.** Upsert `directory`. For assistant lines,
     upsert `model` and `model_response` (**DO UPDATE**: last line wins for usage
     and stop and error fields; `last_seq`, `part_count`) plus `cc_response`.
     Then insert `entry` and `cc_entry`, and the content blocks:
     - text blocks get `search_doc` rows and `cc_image_marker` rows (image files
       read into `attachment` and `attachment_location`);
     - inline base64 images become `attachment` rows;
     - each `tool_call` block inserts a `tool_call` row;
     - a `tool_result` block sets `result_block_id` and the approval and
       `toolUseResult` scalars;
     - a `compact_boundary` line adds a `compaction` row.
   - **Otherwise**, by `line_type.handling`:
     - `modeled` goes to `session_title`, `cc_session_state`, `cost_snapshot`
       (+model), `pr_link` or `cc_artifact_link`;
     - `raw` is kept in `transcript_line.raw`;
     - `reference_only` keeps the line row only.
   - `ingest_omission` rules apply throughout (`entry.omitted = 1`).
   - Set `session.launch_directory_id` from the first entry and resolve
     `cc_project.directory_id`, in order of preference: `sessions-index`
     `originalPath`, then the first cwd whose encoding equals the folder name;
     `ambiguous` is recorded if two cwds collide.
3. **Subagents.** Read the meta into `subagent`, then the file, with
   `thread_key = native_agent_id`.
4. **`sessions-index.json`** files go to `cc_sessions_index_entry`.
5. **`history.jsonl`** (incremental) goes to `history_prompt`/`history_paste`.
   Paste-cache files are read into `attachment`.
6. **Instruction and settings files.**
   - `CLAUDE.md` files (user, project, local) and memory files go to
     `instruction_file`, parsed with PyYAML `safe_load` and, on error, a lenient
     `key: value` parser (nested `metadata:` supported).
     `memory_type`/`origin_native_session_id` are read from either the top level
     or `metadata`.
   - Settings files (user, project, local) go to `cc_settings_file` +
     `cc_permission_rule`.
   - `~/.claude/sessions/*.json` go to `cc_process` (secrets dropped).
7. **Missing files.** Mark `source_file` rows not seen on disk as `missing`.
8. **Derived pass.**
   - Pair unpaired tool results.
   - Resolve late image files.
   - `git rev-parse` for unchecked directories.
   - **Fork detection** runs only after the legacy import is done. For a session
     whose first native ids equal another session's prefix, choose as parent the
     candidate in which the last shared id is **not inherited** (its own line);
     break ties by the longest shared prefix. Insert `fork(created_by =
     'detected')` and never overwrite a `created_by = 'app'` row (critique S5).

FTS needs no step: triggers maintain it. `INSERT INTO search_fts(search_fts) VALUES('rebuild')`
repairs it, and `('integrity-check', 1)` verifies it.

### 8.4 How app actions write
- **Fork** (`POST /api/fork {path|session_id, line, uuid, selection, offset, …}`):
  1. Inside `BEGIN IMMEDIATE`, ingest the parent file synchronously first, so
     the selected line is present even while it is being tailed (critique S8).
  2. Verify that the line at `line` has native id `uuid` (the UI now sends
     both); reject if not.
  3. Write the fork file by copying the parent's raw bytes of lines `0..line`
     (split on `b"\n"`), rewriting only `sessionId`, and dropping unanswered
     tool calls on the cut line. `inherited_until_seq` = number of lines written.
  4. Insert `session` (+`cc_session`), `anchor`, `fork`, `app_prompt`
     (+`prompt_attachment`) and `run`; commit.
  5. Spawn the run (§7.5).
- **New session**: `session` placeholder, `app_prompt(new_session)`, `run(mode =
  'new')`.
- **Follow-up or continue**: `app_prompt(thread_follow_up | continue)` + `run`,
  and upsert `session_pref`.
- **Open in Warp or Terminal**: `run(status = 'launched', shell_command)`.

### 8.5 First-run migration of `forks.json` and `prompts/`
This runs once, after the first transcript scan and before fork detection. It is
guarded by `app_setting.legacy_import_done`, checked inside `BEGIN IMMEDIATE`.

1. **Every entry.** Ensure a `session` row (placeholder if the file is missing).
2. **`root: true`** → `app_prompt(new_session, verbatim)`, using
   `prompts/<id>.txt` when present and otherwise the question with
   `is_reconstructed = 1`.
3. **A fork.**
   - Fill `cut_native_id` from the parent's entry at `seq = line`; NULL if the
     parent is gone, in which case the fork lists in `v_orphan_fork`.
   - `cut_role` comes from `role`, or else the entry's native type.
   - `inherited_until_seq` = the number of non-empty parent lines `0..line`.
     Fallback `line + 1`.
   - Insert `anchor` (`offset` may be NULL; the `"-"` selection is kept as is),
     `fork(created_by = 'app', created_at` from the epoch `created`) and
     `app_prompt(fork_opening, fork_quote_v1)` with the composed text from
     `prompts/<id>.txt`, otherwise reconstructed.
   - Copy `model`/`perm` into `session_pref` (empty or null `perm` becomes
     `'settings'`).
4. Insert no `run` rows (they were never recorded).
5. Rename `forks.json` to `forks.json.migrated` and keep `prompts/`; both are
   recovery sources (§7.3).
6. Move the UI's `localStorage` defaults into `app_setting` on first load.

---

## 9. App functionality as queries

All of these were run on the final database built from real data. Timings are
warm. `:x` marks parameters.

**Q1. Session list (sidebar)**: 34 ms for 92 sessions.
```sql
SELECT session_id, provider, title, title_source, cwd, last_activity_at,
       message_count, own_message_count, depth, root_session_id, origin,
       transcript_status, running, open_in_cli
FROM v_session_list WHERE message_count > 0 ORDER BY last_activity_at DESC;
```
Real data: fork `f8b76b31` → `message_count` 79, `own_message_count` 2.

**Q2. Transcript view**: 9 ms. Rows come back in order and are grouped per
entry in Python, which avoids relying on aggregate order on SQLite 3.43.
```sql
SELECT m.entry_id, m.seq, m.native_id, m.ui_role, m.model, m.timestamp, m.inherited,
       b.position, b.block_type, b.text, b.tool_name, b.input_json, b.is_error,
       b.attachment_id, b.child_attachment_ids
FROM v_message m JOIN v_block b ON b.entry_id = m.entry_id
WHERE m.session_id = :session_id
  AND m.entry_id NOT IN (SELECT entry_id FROM v_redundant_marker_entry)
ORDER BY m.seq, b.position;
```
848 tool results with list content come back with folded text (`v_block`).

**Q3. Thread view**: < 1 ms.
```sql
SELECT seq, native_id, ui_role, model, timestamp FROM v_message
WHERE session_id = :fork_id AND inherited = 0 ORDER BY seq;
```

**Q4. Chips per message**: < 1 ms. On real data the two chips at line 74 are
numbered 1 and 2, as in the UI.
```sql
SELECT chip_no, entry_native_id, seq, anchor_id, selection_text, char_offset,
       question, thread_session_id, running
FROM v_chip WHERE host_session_id = :session_id ORDER BY seq, chip_no;
```

**Q5. Breadcrumbs**: < 1 ms. Children of a thread or message:
`SELECT session_id FROM fork WHERE parent_session_id = :id [AND cut_native_id = :nid] ORDER BY created_at`.
```sql
WITH RECURSIVE up(session_id, lvl) AS (
    SELECT :fork_id, 0
    UNION ALL
    SELECT f.parent_session_id, up.lvl + 1 FROM up JOIN fork f ON f.session_id = up.session_id
    WHERE up.lvl < 64)
SELECT up.lvl, up.session_id, t.title
FROM up LEFT JOIN v_session_title t USING (session_id) ORDER BY up.lvl DESC;
```

**Q6. Active linear path**: 5 ms for 2,032 nodes. Start from `cut_native_id` for
"the parent up to the cut".
```sql
WITH RECURSIVE path(entry_id, session_id, parent, lparent, depth) AS (
    SELECT e.entry_id, e.session_id, e.parent_native_id, e.logical_parent_native_id, 0
    FROM v_session_leaf l JOIN entry e ON e.entry_id = l.leaf_entry_id WHERE l.session_id = :session_id
  UNION ALL
    SELECT p.entry_id, p.session_id, p.parent_native_id, p.logical_parent_native_id, path.depth + 1
    FROM path JOIN entry p ON p.session_id = path.session_id AND p.thread_key = ''
                          AND p.native_id = coalesce(path.parent, path.lparent))
SELECT m.* FROM path JOIN v_message m USING (entry_id) ORDER BY path.depth DESC;
```

**Q7. Running state**: < 1 ms.
```sql
SELECT active_run_id IS NOT NULL AS running, open_in_cli, last_run_status,
       CASE WHEN last_run_status IN ('failed', 'lost') THEN last_run_stderr END AS error
FROM v_session_activity WHERE session_id = :session_id;
```

**Q8. Costs.** Real data: fork `8c2944df` has $2.153 cumulative, $2.097
inherited, so $0.056 is its own.
```sql
SELECT model, count(*), sum(input_tokens), sum(output_tokens), sum(cost_usd)
FROM v_response_cost WHERE session_id = :id AND inherited = 0 GROUP BY model;
SELECT cumulative_cost_usd, inherited_cost_usd, cumulative_cost_usd - inherited_cost_usd AS own
FROM v_session_cost WHERE session_id = :id;
```

**Q9. Search**: 2 ms. No duplicates across fork copies.
```sql
SELECT e.session_id, e.native_id, e.seq, snippet(search_fts, 0, '[', ']', '…', 12) AS hit
FROM search_fts
JOIN content_block b ON b.block_id = search_fts.rowid
JOIN v_main_entry e  ON e.entry_id = b.entry_id
WHERE search_fts MATCH :query AND e.inherited = 0
ORDER BY rank LIMIT 50;
```

**Q10. Tool usage**: 195 ms over 12k calls (an analytics query, not on the hot
path).
`SELECT tool_name, count(*), sum(is_error), sum(approval = 'rejected') FROM v_tool_call GROUP BY 1 ORDER BY 2 DESC;`

**Q11. Health.**
`SELECT count(*) FROM v_dangling_parent` (0), `v_orphan_anchor` (0),
`v_orphan_fork` (0), `v_branch_point` (14).

**Q12. What a run produced.** `SELECT * FROM v_run_entry WHERE run_id = :run_id;`

**Presentation logic that stays in Python** (critique S7): tool-input summaries
(`summarize_tool_input`), truncating tool output and thinking for display,
`clean_title` (tag stripping), the image URLs (`/api/attachment/<sha256>`), and
grouping the Q2 rows per entry.

---

## 10. Verification

All of these were run in the session scratchpad.

| Check | Result |
|---|---|
| `sqlite3` CLI 3.43.2 applies `03-schema.sql` | ok; `integrity_check` ok, `foreign_key_check` empty, `auto_vacuum = 2` (incremental); 54 table objects (52 + 2 FTS), 19 views, 38 indexes, 6 triggers |
| Python `sqlite3` 3.53.4 `executescript` | ok |
| yoyo-migrations 9.0.0 (PRAGMAs and BEGIN/COMMIT stripped) | applied; the same object counts, all 6 trigger bodies intact |
| Full ingest of real data (prototype adapter) | 193 files in 20.2 s (21.0 s with history and memory); 92 sessions, 101 subagents, 90,998 lines, 61,705 entries, 37,782 blocks, 4,769 search docs, 10,115 responses, 12,127 tool calls, 274 attachments, 5,817 history prompts, 122 instruction files, 11 forks; **217 MB** |
| `foreign_key_check` / `integrity_check` | empty / ok |
| FTS `integrity-check` (search_fts and history_fts) | **ok** (it failed in stage 1) |
| Re-scan (idempotence) | 192 files unchanged, 1 appended (this live session); 0.1 s; counts change only by the appended lines |
| Last-line-wins usage | database output tokens 10,378,818 = sum of last lines in the files; first lines would give 9,759,521 |
| Two ingesters concurrently on an empty database | both exit 0; counts equal a single run (± live appends); legacy import ran exactly once; FTS integrity ok |
| Rewrite (scratch copy: parent truncated from 473 to 300 lines) | committed; `rewrite_count = 1`; 4 anchors and 4 forks listed as orphans; lines appended afterwards ingest normally; after deleting the file its 133 entries remain |
| Chips | line 74 → 1, 2 (was 1, 3) |
| `inherited_until_seq` | cut 74 → 75 (was 83) |
| Memory frontmatter | 107 yaml, 1 lenient (`project_prospector_tool.md`), 14 none, 0 failures |
| Health views | 0 dangling parents, 0 orphans, 0 duplicate ids, 14 branch points |

---

## 11. Implementation plan

### 11.1 Packages (into `.venv`, pinned in `requirements.txt`)

| Package | Version | Why |
|---|---|---|
| stdlib `sqlite3` | Python 3.14 (SQLite 3.53) | The SQL-first schema (STRICT, partial indexes, FTS5, recursive CTEs, views) gains nothing from an ORM. |
| `yoyo-migrations` | ==9.0.0 | Plain-SQL migrations with tracking, lock and rollback. Verified on this schema. It pulls in `sqlparse` (0.6.1), `tabulate` and `importlib-metadata`. It opens its own connection, so close it before the app connects. It emits a harmless Python 3.12+ datetime-adapter DeprecationWarning. |
| `PyYAML` | ==6.0.4 | Memory and CLAUDE.md frontmatter (`safe_load`), with the lenient fallback of §8.3. Chosen instead of `python-frontmatter`, which raises on the same file and would still need the fallback. |
| `psutil` | ==7.2.2 | Process start time and liveness for runs and instances (pid-reuse guard), portable and battle-tested. |
| `pywebview` | (already used) | unchanged |
| optional `orjson` | ==3.13.0 | only if first-run ingest time matters (stdlib takes about 20 s here) |
| optional `watchdog` | ==7.1.1 | only if stat polling ever proves too slow (it does not: 0.1 s per re-scan) |
| dev: `pytest` | ==9.2.0 | tests |
| dev: `datasette` | ==0.65.6 | browsing the database during development |

Rejected: Alembic/SQLAlchemy (batch mode drops unnamed CHECKs and fails on
referencing foreign keys) and `python-frontmatter` (see above).

### 11.2 Module layout
```
forks/                          # new package next to server.py
  config.py        app data dir, DB path, env overrides (CLAUDE_FORKS_HOME/_DB/_CLAUDE_DIR)
  db.py            connect() (pragmas; assert foreign_keys = 1; trusted_schema = ON;
                   isolation_level=None + explicit BEGIN IMMEDIATE), quick_check,
                   backup (VACUUM INTO + JSON export), recovery, optimize-on-close
  migrations/0001.baseline.sql  = 03-schema.sql without PRAGMAs / BEGIN / COMMIT
  migrate.py       yoyo apply at startup (before db.connect)
  instance.py      app_instance registration + heartbeat thread
  ingest/
    scheduler.py   scan loop: full sweep every 60 s, live tail of open/running sessions every 2 s
    files.py       generic source_file state machine (§8.2), per-file BEGIN IMMEDIATE
  providers/
    base.py        Adapter protocol: discover(), ingest_file(), runner.build_argv(),
                   runner.parse_output(), fork_transcript(), paths
    claude_code/
      paths.py     encode cwd, project dir, scratch dirs
      ingest.py    line dispatch (§8.3), omissions, cleaning, memory/settings/process files
      runner.py    argv per mode/preset/model/target, stream-json in/out, Warp/Terminal launch
      fork.py      byte-exact prefix copy (split on b"\n"), sessionId rewrite, drop unanswered tool calls
  repo.py          read queries (Q1–Q12) returning the JSON shapes server.py already serves
  runs.py          run lifecycle and reconciliation (§7.5)
  legacy.py        forks.json / prompts import (§8.5)
  present.py       clean_title, tool-input summaries, truncation, attachment URLs
server.py          thin HTTP layer calling repo / runs / providers; no more file parsing
app.py             unchanged apart from startup (migrate, instance, scheduler)
```

### 11.3 How the endpoints map

| Endpoint | Today | With the model |
|---|---|---|
| `GET /api/sessions` | glob + parse every file | Q1 (`v_session_list`), titles cleaned by `present.clean_title` |
| `GET /api/session?path=` (also `?id=`) | `parse_session` | ingest that file (tail), Q2, Q4 chips via `v_chip`, Q7 running/error |
| `GET /api/thread?id=` | parse + `PROCS` | tail the file, Q3, child forks (`fork WHERE parent_session_id`), Q7 |
| `GET /api/file?path=` | serve image by path | kept; plus `GET /api/attachment/<sha256>` serving `attachment.content` (works after `/private/tmp` is cleared) |
| `POST /api/fork` | copy file, `forks.json`, Popen | §8.4; accepts `uuid` next to `line`; 409 if the uuid at `line` differs |
| `POST /api/new` | `forks.json` root | `session` + `app_prompt(new_session)` + `run(mode = 'new')` |
| `POST /api/continue`, `/api/thread/ask` | Popen, `forks.json` | `app_prompt` + `run`; **409** when `run_one_active_per_session` rejects the insert |
| `POST /api/thread/open` | Warp/Terminal | `run(launched)` |
| **new** `GET /api/search?q=` | — | Q9 |
| **new** `GET /api/health` | — | integrity checks, FTS integrity, orphan counts, last scan, last backup |

### 11.4 First run
1. Run the migrations.
2. Register the instance.
3. Do a full scan (the UI can list sessions as files commit).
4. Run the legacy import (§8.5).
5. Run fork detection.
6. Take a backup.

### 11.5 Runs: stream-json always
Headless runs use
`claude -p --{session-id|resume} <id> --output-format stream-json --verbose [--model M] <preset argv> -- "<prompt>"`.
With images, use `--input-format stream-json` and the user message on stdin, as
today.

The runner parses `runs/<uuid>.out` line by line:

- the `system`/`init` event gives `reported_native_session_id`,
  `reported_model` and `reported_cli_version`;
- the final `result` event gives `result_status` (subtype), `result_is_error`,
  `result_cost_usd` (`total_cost_usd`), `result_duration_ms`,
  `result_duration_api_ms` and `result_num_turns`.

The implementer must confirm these field names against `claude -p
--output-format stream-json --verbose` once, in a throwaway directory; I did not
run the CLI, so as not to write into `~/.claude`.

The thread reply is still read from the transcript, which stays the source of
truth for content.

### 11.6 Acceptance checklist for the black-box tester
Everything here is observable from outside, via HTTP on `server.py` (port 8765)
or `sqlite3` on the database file. Use `CLAUDE_FORKS_HOME` and
`CLAUDE_FORKS_CLAUDE_DIR` to point at fixtures where noted.

1. **Location.** After start,
   `~/Library/Application Support/claude-session-forks/forks.db` exists (or
   `$CLAUDE_FORKS_DB`). `PRAGMA journal_mode` is `wal`. The repo contains no
   `*.db`, and `.gitignore` lists `*.db`, `*.db-wal` and `*.db-shm`.
2. **Integrity.**
   - `sqlite3 "$DB" "PRAGMA integrity_check"` returns `ok`.
   - `sqlite3 "$DB" "PRAGMA trusted_schema=ON; INSERT INTO search_fts(search_fts, rank) VALUES('integrity-check', 1)"`
     exits 0; the same for `history_fts`. (Ad-hoc CLI writes need
     `PRAGMA trusted_schema=ON` first.)
   - `GET /api/health` reports both as ok.
3. **Session list.** `GET /api/sessions` lists every
   `~/.claude/projects/*/*.jsonl` that has a title or prompt. Forks have
   `depth ≥ 1` and nested forks have increasing depth. Titles of root sessions
   are the AI title (not `null`, which was the old `aiTitle` bug).
4. **Legacy migration.**
   - After the first start, `forks.json` is renamed `forks.json.migrated` and
     `prompts/` still exists.
   - All 11 legacy threads appear as chips on their messages, numbered per
     message: two threads on the same message are 1 and 2.
   - Each thread view shows only the messages after the cut.
5. **Fork flow.**
   - `POST /api/fork` with a small model (`haiku`) returns an id.
   - `GET /api/thread?id=` shows `running: true`, then a reply.
   - The `run` row then has `status = 'succeeded'`, `exit_code = 0`, non-null
     `result_cost_usd` and `reported_native_session_id` equal to the id, and
     `v_run_entry` lists the new entries.
6. **One run at a time.** A second `POST /api/thread/ask` on a running thread
   returns an error (409); it succeeds once the first run has finished.
7. **Owner crash.** Start a run, kill the app process (`kill -9`), restart. The
   run shows `orphaned` while the child lives, then `succeeded` or `lost`. A new
   follow-up is accepted afterwards. The reply is visible.
8. **Two instances.** Run `server.py` and `./run.sh --browser` together. Both
   serve the same session list with no errors, and there are no duplicate rows:
   `SELECT count(*) - count(DISTINCT session_id||thread_key||native_id) FROM entry`
   returns 0.
9. **Search.** `GET /api/search?q=<word from a thread answer>` returns that
   message once, not once per fork copy. Results contain no `<system-reminder>`
   text.
10. **Incremental tail** (fixture dir). Append half a JSON line to a transcript:
    no error and no new message. Complete the line: the message appears within
    one poll. Append a line with an unknown `type`: no error.
11. **Archive** (fixture dir). Delete a fixture transcript and wait one scan. The
    session is still listed, with `transcript_status = 'missing'`, and its
    transcript still renders.
12. **Rewrite** (fixture dir). Truncate a fixture parent below a thread's cut
    line. Ingestion continues (new lines appended later appear), and the thread
    is reported in `GET /api/health` as an orphan; the app does not crash.
13. **Backup.** `backups/forks-YYYYMMDD.db` and `export/app-YYYYMMDD.json` exist
    after start, and at most 7 backups are kept.
14. **Recovery.** Stop the app, replace `forks.db` with garbage, start. The app
    moves the bad file aside, rebuilds, and the 11 threads and their chips are
    back.
15. **Usage.** For any session,
    `SELECT sum(output_tokens) FROM model_response WHERE session_id = ?` equals
    the sum of `message.usage.output_tokens` over the **last** line of each
    `message.id` in the file.
16. **Images.** Send a pasted image in a thread. It renders after reply and
    after deleting `/private/tmp/claude-<uid>/…/images`, because it is served
    from `/api/attachment/<sha256>`.
17. **Packages.** `requirements.txt` pins `yoyo-migrations==9.0.0`,
    `PyYAML==6.0.4` and `psutil==7.2.2` (plus `pywebview`), and
    `.venv/bin/pip check` is clean.

---

## 12. Adding another provider

Only `claude_code` is implemented in this round. A new adapter (Codex CLI,
Gemini CLI, Cursor, aider, …) must supply:

1. **Registration rows**: `provider` (key, label, vendor, storage format,
   `adapter_module`), its `file_kind`s, its `line_type`s and `ingest_omission`s
   if it is line-based, and `permission_preset_args` for each preset it supports.
   A missing row means that preset is not offered for that provider.
2. **`discover()`**: the files to read under its data directory, with kinds.
3. **`ingest_file(file)`**: maps native records to **core** rows only, plus
   optional extension tables named `<prefix>_*`:
   - `session` (with `session_id = uuid5(NS, provider:native_id)`);
   - `entry`, with `native_id`, `parent_native_id`, `seq`, and a `role` from the
     core list. It must synthesise stable ids and parents (previous entry) if the
     tool has none, e.g. aider's markdown history;
   - `model_response` (last record wins), `content_block` and `tool_call`;
   - `attachment`, `session_title`, `cost_snapshot`, `history_prompt` and
     `instruction_file` where the tool has them;
   - `search_doc` with cleaned text.

   It must obey the generic file state machine (§8.2) and `BEGIN IMMEDIATE`
   rules. Non-JSONL stores (Cursor's SQLite, Gemini's JSON) use `seq` as their
   own record order and skip `transcript_line`.
4. **Runner**:
   - `build_argv(mode new|resume, native_session_id, prompt, model, preset,
     images)` and `interactive_command(...)` for the terminal targets;
   - `parse_output()` to fill `reported_*` and `result_*`;
   - whether it accepts images.
5. **`fork_transcript(parent, cut_seq) → (new native id, inherited_until_seq)`**
   if the tool can resume from a copied history; otherwise forking is disabled
   for that provider (`has_runner` still allows continue and new).
6. **Display cleaning rules** for its boilerplate, used for `search_doc.body` and
   titles.

The core tables, views, fork, anchor and run logic need no change.

---

## 13. Open questions

1. **The snake_case `session_id`** on Claude lines (process session across
   `/clear`?). It is stored raw; it could later back a "continued after /clear"
   lineage.
2. **Claude Code's own `--fork-session` or `/branch`.** None exist on this
   machine, so the detection heuristic is untested on them.
3. **Offering `cleanupPeriodDays`.** A product decision; the app must ask the
   user.
4. **Rendering offsets.** `char_offset` lives in the browser's DOM text. Server
   resolution was dropped (critique C4). If the renderer changes, old offsets
   only degrade chip placement, since text matching is the primary mechanism.
5. **`stream-json` field names** must be confirmed once against the CLI (§11.5).
6. **Prices.** `model_price` is empty by design; Claude Code's reported cost is
   the cost of record.
7. **Default transcript view: file order or active path** (Q2 vs Q6). A UI
   decision.
8. **Not modelled, listed as known gaps** (critique C8):
   - `~/.claude.json` (MCP servers and per-project trust);
   - `skills/`, `commands/`, `plugins/` and `mcp-servers/`;
   - scratchpad `tasks/*.output` content;
   - `tool-results/*.txt` content (path only);
   - `file-history-*` and `queue-operation` lines (kept raw).

---

## 14. Change log

### MUST FIX
| # | Finding | What changed |
|---|---|---|
| M1 | First line holds streaming partials; stale responses after a rewrite | `model_response` upsert is `ON CONFLICT DO UPDATE` with last line wins for usage, stop and error fields; `last_seq` and `part_count` added; every derived row cascades from `source_file`, and a rewrite deletes the `source_file` row, so no stale rows remain. Verified: database total = sum of last lines (10,378,818). Finding 1 corrected (§2.1). |
| M2 | Retention: about 30-day cleanup contradicts "rebuildable", hard foreign keys block rebuilds, `conflict` freeze | Declared the database the archive (§6.2): `missing` status keeps rows; app → entry references are soft (indexed) with `v_orphan_anchor`/`v_orphan_fork`; hard deferred foreign keys only to `session`, which is never deleted; the `conflict` status is gone (rewrites always ingest); purge is explicit and optional; offering `cleanupPeriodDays` requires consent. Verified with a truncation test. **Partial disagreement**: orphan status is a view, not an `anchor.status` column (no drift, no maintenance). |
| M3 | FTS WHEN clauses corrupt the index | A dedicated `search_doc` content table with exactly the documented triggers (no WHEN). `integrity-check` passes on both FTS tables, including after concurrent ingest. Chose this over `contentless_delete`, because contentless tables cannot return `snippet()`. |
| M4 | Two app processes ingest at once; runs can block forever | Multi-instance support (§7.4): `BEGIN IMMEDIATE`, then re-read `source_file`, then read the file; no `DO NOTHING` on lines; guards checked inside the lock; `app_instance` heartbeat; run ownership (`owner_instance_id`, `pid`, `proc_started_at`), an `orphaned` state, and periodic reconciliation to `lost`. Child output goes to files (no SIGPIPE). Verified with two concurrent ingesters. |
| M5 | Database location, backup and recovery unspecified | §7.1 to §7.3: Application Support path with env overrides; `VACUUM INTO` daily, keeping 7, plus a JSON export of app tables; `quick_check` at startup and a recovery order; `.gitignore` entries; legacy files kept as the last recovery source. |

### SHOULD FIX
| # | Finding | What changed |
|---|---|---|
| S1 | Chips numbered per session | `v_chip` partitions by `(session, entry_native_id)`; verified 1, 2. |
| S2 | Prefix overcounts by 9 | `inherited_until_seq` = non-empty parent lines `0..cut`, recorded at fork time; CHECK `≤ cut_seq + 1`; verified 75 for cut 74. |
| S3 | Unknown uuid-bearing types | Dispatch on `uuid` + `timestamp`; `native_type` is free text; `role 'other'`; `v_dangling_parent` health view (0 today). |
| S4 | A uuid collision aborts a session | `thread_key` in `UNIQUE(session_id, thread_key, native_id)` (also on `tool_call`); duplicates within a thread become `parse_error = 'duplicate id'` lines; one transaction per file, not per session. |
| S5 | Fork detection ambiguous and racing the legacy import | Detection runs after the import; parent chosen where the last shared id is not inherited, ties by longest prefix; never overwrites `created_by = 'app'`; the import guard is checked inside the write lock. |
| S6 | Frontmatter parse failures, two shapes | PyYAML with a lenient fallback; `frontmatter_parser` column; fields read from the top level or `metadata`. Verified: 107 yaml, 1 lenient, 14 none. |
| S7 | Nested tool-result text, aggregate order, display cleaning | `v_block` folds children; Q2 returns ordered rows grouped in Python; `search_doc.body` is cleaned text, used for FTS and first-prompt titles; Python presentation duties listed in §9. |
| S8 | Forking at a line not yet ingested | `/api/fork` ingests the parent synchronously inside its transaction and verifies the `uuid` the UI now sends next to `line`. |
| S9 | Counts include the inherited prefix and per-block counting; recency includes subagents | `message_count` and `own_message_count` count a response once; `last_activity_at` covers the main thread only. |
| S10 | Bytes nobody reads | Thinking signatures omitted (`block_key` omission), `api-request` is `reference_only`, the line-type index is dropped; corrected sizes in §6.8 (now 217 MB). |
| S11 | Record the stream, not only the exit | stdout and stderr go to files during the run, with tails copied at the end; `reported_*` from `system/init`; `result_*` from `result`; stream-json is the default output format. |

### CONSIDER
| # | Decision |
|---|---|
| C1 | **Adopt (keep `transcript_line`)**: about 6 MB; it maps the UI's line to an entry and makes `v_run_entry` exact. Content is copied because the files disappear after 30 days. |
| C2 | **Reject (two database files)**: the mirror is now an archive too, so it needs backing up as well; one file keeps cross-family joins and session foreign keys simple. |
| C3 | **Adopt**: FTS covers prompts, replies and thinking by default; tool output is opt-in (`index_tool_output`); subagents are excluded from search by design. |
| C4 | **Adopt**: dropped `resolved_start/end`, `resolution` and `render_version`; `char_offset` and text matching stay in the browser. |
| C5 | **Adopt**: pinned `yoyo-migrations==9.0.0`; `connect()` asserts `foreign_keys = 1` and uses `isolation_level=None` with explicit `BEGIN IMMEDIATE` (avoids the 3.12+ autocommit pitfall); close yoyo's connection first. |
| C6 | **Adopt**: `trusted_schema = ON` set by `connect()`; the tester is told to set it for CLI writes; views use no syntax newer than 3.37 (no ordered aggregates). |
| C7 | **Adopt**: `auto_vacuum = INCREMENTAL` in migration 0001 (verified = 2); `PRAGMA optimize` on close; `incremental_vacuum` after purge; growth estimate in §6.8. |
| C8 | **Adopt partially**: `cc_process` gains `proc_start`, `pid_domain` and `name_source`; the other sources are listed as known gaps (§13.8). |
| C9 | **Adopt the measurement, no materialisation**: with the `thread_key` index the 2,032-node path takes 5 ms (the critic measured 42 ms on the stage-1 schema); revisit only if the active path becomes the default view. |
| C10 | **Adopt**: the fork copy splits on `b"\n"` and copies raw bytes (§8.4). |
| C11 | **Adopt**: `role 'subagent_prompt'` for a subagent's first prompt. |

### Coordinator: provider awareness
| Request | What changed |
|---|---|
| Provider reference table and provider columns | `provider` (seeded `claude_code`); `provider` on `session`, `source_file`, `run`, `file_kind`, `line_type`, `ingest_omission`, `history_prompt`, `instruction_file`, `permission_preset_args`. |
| Session identity | `session_id` stays the single key, equal to the native id for Claude Code, deterministic uuid5 of `provider:native_id` for others; `UNIQUE(provider, native_session_id)` (§4). |
| Adapter boundary | Ingester and runner per provider (§4, §11.2, §12). |
| Core tables free of Claude-only semantics | Renamed (`native_id`, `turn_id`, `call_id`, `tool_call` blocks, `cache_write_tokens`, `approval`, `mode new/resume`, `stdin_format`, `reported_*`); Claude-only attributes moved to `cc_entry`, `cc_response`, `cc_session`; presets made provider-neutral with `permission_preset_args`; Claude mirror tables renamed `cc_*` as extension tables. |
| Only Claude Code implemented; "Adding another provider" | §12. |

---

## Deviations (implementation, stage 3)

Recorded by the implementer. Everything not listed here is implemented as designed.

### Verified, no correction needed
- **stream-json field names (§11.5, §13.5).** Confirmed with one real run of
  `claude -p --session-id <id> --output-format stream-json --verbose --model haiku`
  (claude 2.1.326, scratch directory). `system`/`init` carries `session_id`, `model`
  and `claude_code_version` (the source of `reported_cli_version`); `result` carries
  `subtype`, `is_error`, `total_cost_usd`, `duration_ms`, `duration_api_ms`,
  `num_turns` and `result` (the reply text). The init event is preceded by
  `system/hook_started` and `system/hook_response` events, so the parser matches on
  `subtype = 'init'`, not on the first line.

### Additions
- **`CLAUDE_FORKS_LEGACY_DIR`** (default: the repo). Without it, a fixture run
  (`CLAUDE_FORKS_CLAUDE_DIR`) would import, and rename, the real legacy files.
- **The legacy source is `forks.json`, else `forks.json.migrated`.** The design
  keeps `.migrated` as a recovery source (§7.3) but the import read only
  `forks.json`; now a database rebuilt without backup or export re-imports from it.
- **`CLAUDE_CONFIG_DIR`** is passed to the `claude` children (and prefixed to the
  terminal command) when `CLAUDE_FORKS_CLAUDE_DIR` is not `~/.claude`, so runs on
  fixtures write where the app reads.
- Endpoints beyond §11.3: `GET /api/costs`, `GET /api/runs`, `GET/POST
  /api/settings` (§8.5 step 6: the UI's `localStorage` defaults are moved there once),
  `GET /api/directories`, `POST /api/ingest`, `POST /api/backup`; `server.py --port`.
  CLI: `python -m forks migrate|ingest|rescan|health|backup|search|export|purge|paths`.
- Run status **`killed`** is used for a child ended by a signal; `/api/health` marks
  each instance `alive`.

### Changes
- **Startup order (§11.4).** Recovery and migrations, then (when the database was
  rebuilt from nothing) the export restore, instance registration and the legacy
  import run *before* the HTTP server accepts requests; the full scan, fork detection
  and the first backup follow in the background. The legacy import ingests just the
  transcripts it resolves against (a few files) instead of waiting for the full scan.
  Reason: an export or legacy restore that ran after the UI could already create
  forks would collide on app-row ids (`INSERT OR IGNORE` would drop restored rows).
- **`busy_timeout = 30000`** instead of 5000: the first ingest of a large transcript
  holds the write lock for a few seconds and request threads must wait, not fail.
- **Process locks (`cc_process`) are live state, not archive.** A lock whose pid is
  gone or belongs to another process (start time differs) is not ingested, and a
  vanished lock file deletes its rows; otherwise `open_in_cli` would stay true
  forever. `procStart` is a UTC `ctime` string (verified on this machine).
- **Settings content is redacted** before `cc_settings_file.content_json`: values
  under `env` and of keys that look like credentials (token, secret, password, key,
  auth, cookie) become `"<redacted>"`.
- **Fork detection** adds three rules to "last shared id not inherited, then longest
  prefix": a candidate that continued after the shared prefix *later* than the child
  is the copy, not the parent; a session that adds nothing after the shared prefix is
  never a child; and children are resolved in rounds (a child waits while its chosen
  parent is itself an undetected copy), because on real data two sibling copies were
  otherwise attached to each other. Cycles are refused.
- **`lost` runs** still get `result_*` filled from their `runs/<uuid>.out` when the
  `result` event is there, and the UI shows no error for a lost run whose result was
  `success`.
- **`GET /api/health`** runs `PRAGMA quick_check` by default (`?full=1` or `forks
  health --full` for `integrity_check`, about 1.5 s on 220 MB).
- **Acceptance item 15** needs `AND subagent_id IS NULL` to compare with the main
  transcript file: a session's `model_response` rows also include its subagents'
  responses, which live in other files.
- **Session list filter** (Q1): `title IS NOT NULL AND message_count > 0`, i.e. the
  old app's "has a title or a prompt".
- **Chips** carry the anchored message's *current* line, resolved through
  `anchor.entry_native_id`; an orphaned anchor gets `line: null` and no chip is drawn
  on an unrelated message (the thread stays reachable from the sidebar).
- **Search input** is turned into quoted FTS5 tokens (a trailing `*` keeps prefix
  search), so user text can never be an FTS syntax error.
- **Terminal prompts** are written to `<app data>/runs/<run-uuid>.prompt.txt`
  (`app_prompt.prompt_file_path`) instead of the legacy `prompts/` directory.
- **Fork copy (§8.4)**: the top-level `sessionId` is rewritten as a byte replacement
  when its `"sessionId":"<old>"` occurs exactly once in the line, otherwise the line
  is re-serialised compactly; unparseable parent lines are copied verbatim; the cut
  line is re-serialised only when tool calls are dropped from it.
- **Legacy anchors without a resolvable message** get `entry_native_id = ''` (the
  column is NOT NULL) and therefore list as orphans; an empty selection becomes `-`.

### Fix round after the black-box test (05-test-report.md)
- **Recovery (M1).** §7.3 said "the newest JSON export"; it is now the newest *usable*
  export: exports are tried newest first, unreadable or invalid ones are skipped with a
  warning and recorded in `last_recovery.export_restore.skipped`, and only when none is
  usable do the legacy files serve. The rebuilt database is assembled under
  `forks.db.rebuild` (migrations + export restore) and renamed into place when complete;
  before, a crash during the restore left an empty migrated database that the next start
  accepted as healthy, silently losing every thread made after the legacy import.
- **Slash-command prompts (m3).** Migration 0002 redefines `v_session_title`:
  `first_prompt` falls back to the first `command` entry when the session has no typed
  prompt, and the ingester indexes a command's name and arguments (`/review PR 42`) as a
  `prompt` search_doc. Existing rows are backfilled by the scan.
- **System reminders (m2).** An unclosed `<system-reminder>` is stripped to the end of
  the text (display and search); already-indexed rows are re-cleaned by the scan.
- **`index_tool_output`** now backfills already-ingested tool output when enabled and
  removes it when disabled (the scan and `POST /api/settings` keep the index in line).
- **`app_runs_cost_usd` (m4)** sums per-run increases of the cumulative cost the CLI
  reports, not the reported figures themselves.
- **Default model.** An inline run with no model chosen passes the settings model
  explicitly (`ANTHROPIC_MODEL`, then settings files by precedence), because `claude
  --resume` without `--model` keeps the session's last model; `run.model_requested`
  stays NULL.
- **`PRAGMA user_version`** = number of the latest migration: 1 after 0001 (as in the
  spec DDL), 2 after 0002.
- Terminal command: `cd <dir> && CLAUDE_CONFIG_DIR=… claude …` (the assignment used to
  precede `cd`, so it never reached `claude`) (m1); `app.py` marks its instance stopped
  on SIGTERM (m5); sidebar titles are capped at 160 characters; "↑ Top" jumps to 0.

### Not exercised live
- Warp/Terminal launch was covered by tests with the launcher replaced, not by opening
  real terminal windows on this machine (it would start interactive Claude sessions).

### Environment fix
- `.venv/bin/pip` had a shebang pointing at the repo's former location
  (`~/Desktop/claude-fork-ui`); pip 26.1.1 was reinstalled into the venv so the
  scripts point at the current interpreter.
