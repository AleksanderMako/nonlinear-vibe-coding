# 02 — Critique of the data model design

Stage 2 of the designer → critic → implementer → tester pipeline. This reviews
`01-design.md` and `01-schema.sql` against the brief (`00-brief.md`), the
current app (`server.py`, `static/index.html`), the real data under `~/.claude`
(read only), and the sources the design cites.

## How this was checked

- I rebuilt the prototype database from today's data with the designer's
  throwaway ingester, into a separate copy (`scratchpad/critic/c.db`). It took
  20.8 s and produced 269.1 MB: 92 sessions, 90,679 lines, 61,492 entries,
  37,590 blocks, 10,053 responses and 12,066 tool calls. `foreign_key_check`
  was empty and `integrity_check` returned ok.
- I ran my own surveys over all 193 transcript files (92 main, 101 subagent),
  the memory files, `~/.claude/sessions/*.json`, `history.jsonl` and `forks.json`.
- I applied the schema with the Apple `sqlite3` CLI (3.43.2), with Python 3.14.5's
  `sqlite3` (library 3.53.4), and through `yoyo-migrations` 9.0.0 in a scratch
  venv. I ran every view and the queries Q1–Q12.
- I fetched and checked the cited sources: llm logging, the FTS5 docs, Open
  WebUI `chats.py`, and the Claude Code settings docs.

Most of the design holds up. The split into mirror and app tables is sound, and
so is the entry / response / block split. Natural keys for app references and
the adjacency-list tree are good choices. The path walk (Q6) reaches a root in
all 92 sessions, and yoyo splits the trigger bodies correctly. The findings below
are what would break, or be wrong, if the design were implemented as written.

Counts: **5 MUST FIX, 11 SHOULD FIX, 11 CONSIDER.**

---

## MUST FIX

### M1. `model_response` takes "first line wins", but the first line holds streaming partials; re-ingest also leaves stale responses

**Claim (design §2 finding 1):** "The same `usage` object is repeated on every
line (8,287 repeats, 0 differences)." Ingestion step 2.2 says "upsert `model` and
`model_response` (first line wins)".

**Evidence:**
- Across all files, 12,186 lines continue a response that already had a line.
  In **470 responses** the lines disagree. The differing keys are
  `output_tokens`, `output_tokens_details`, `iterations` and `server_tool_use`
  in `usage`, and `stop_reason` in `message`.
- The early lines carry streaming partials and the last line carries the final
  values, for example `output_tokens` 7, 7, 7, **827**. For those 470 responses
  the first line gives 3,539 output tokens in total and the last line gives
  622,836.
- Over all responses, "first line wins" stores **9,619,503** output tokens; the
  true value is **10,238,800**, an undercount of **6.0 %**. `stop_reason` is NULL
  on those 470 responses as well.
- **Stale rows after a rewrite.** `model_response` cascades from `source_file`,
  not from `transcript_line`. The designed re-ingest deletes the file's
  `transcript_line` rows; I tested this inside a transaction that I rolled back,
  on session `a9bf56c9`:

  ```
  before {'entry': 259, 'model_response': 26, 'tool_call': 48, 'session_title': 16}
  after  {'entry': 0,   'model_response': 26, 'tool_call': 0,  'session_title': 0}
  ```

  The 26 responses survive. Re-insertion then uses `ON CONFLICT DO NOTHING`, so
  their `first_line_no` and usage stay stale. Responses that are no longer in the
  file are never removed.

**Change:**
- Make the response upsert `ON CONFLICT(file_id, api_message_id) DO UPDATE`. Take
  usage, `stop_reason`, `stop_sequence` and the error fields from the line with
  the highest line number; keep `first_line_no` and `first_timestamp`. Add
  `last_line_no`. This matters for incremental ingest too, because a response's
  lines can arrive in different batches.
- Give `model_response` a lifetime tied to its lines. Either reference the first
  line (`first_line_id REFERENCES transcript_line ON DELETE CASCADE`), or have
  the rewrite path delete `model_response WHERE file_id = ?` explicitly.
- Correct finding 1 in the design document.

### M2. Retention: Claude Code deletes transcripts after about 30 days, which contradicts "rebuildable mirror" and the hard FKs from app tables

**Evidence that cleanup is active here:**
- The oldest main transcript on disk is dated **2026-10-31**, exactly 30 days
  before today.
- `history.jsonl` names **830** distinct sessions since 2025-11-04; only **78**
  of them still have a transcript.
- 90 `sessions-index.json` entries point at sessions whose files are gone.
- `settings.json` does not set `cleanupPeriodDays`, so the default retention
  applies.
- The parent of 8 of the 11 forks (`70eaa110`) and the fork files themselves,
  which hold the only copy of every thread answer, will be deleted by Claude Code
  in the same way.

**Consequences for the design as written:**
1. §5.2 "Full rebuild … export app tables, recreate, ingest, then import"
   **fails** as soon as one anchored parent has been cleaned up. `anchor` and
   `fork` have deferred FKs to `entry(session_id, uuid)`, the rows are gone after
   a rebuild, and the import's COMMIT is refused.
2. After a rewrite whose COMMIT fails, §6.2 marks the file `conflict` and keeps
   the old rows. Nothing ever clears that state, so new lines appended to the
   file are never ingested again. The UI freezes on a live session.
3. The "optional purge command" cannot purge anything an anchor points at.
4. If the database is deleted, threads older than 30 days are gone for good. The
   files no longer exist, and the app's anchors and forks were in the database.

Open question 3 treats retention as a product decision. It also decides whether
the schema works at all, so it has to be settled in the design.

**Change (recommended):**
- State plainly that **the database is the archive**. Mirror rows of `missing`
  files are kept by default, and the database is therefore not fully rebuildable
  from disk. That makes M5 (backup) mandatory.
- Weaken the app→mirror coupling:
  - keep the deferred FKs to `session(session_id)` only, since session rows are
    never deleted;
  - make `(session_id, entry_uuid)` on `anchor` and `fork` a soft reference with
    an index;
  - add a `v_orphan_anchor` view and an `anchor.status` column
    (`ok | orphaned`).
- Never let app data block mirror ingestion. On a rewrite, ingest the new
  content and flag the affected anchors instead of refusing the COMMIT.
- Optionally, have the app offer to set `cleanupPeriodDays` in
  `~/.claude/settings.json`. That is the user's decision, and the app must not
  write it silently.

### M3. The FTS5 triggers deviate from the documented pattern, and the index fails its own integrity check

**Claim (§3, FTS row):** "external content with the documented trigger trio".

**Evidence:**
- The FTS5 documentation (§4.4.3) shows the three triggers **without WHEN
  clauses**. It also says "It is the responsibility of the user to ensure that an
  FTS5 external content table … is kept consistent with the content table".
- The schema adds `WHEN new.search_text IS NOT NULL` and
  `WHEN old.search_text IS NOT NULL`. As a result:
  - on the full reference database,
    `INSERT INTO content_fts(content_fts, rank) VALUES('integrity-check', 1)`
    returns **`database disk image is malformed`** (SQLITE_CORRUPT_VTAB);
  - minimal reproduction in `scratchpad/critic/f.db`: one text block passes; one
    added `tool_use` block (NULL `search_text`) fails;
  - after `'rebuild'`, the design's stated repair command, NULL rows *are* added
    to `content_fts_docsize`. Deleting such a block afterwards skips the 'delete'
    because of the WHEN clause and leaves an orphan docsize row (2 docsize rows
    for 1 content row).
- So the repair command and the triggers disagree about what the index
  contains. The integrity check cannot be used as a health check, and bm25
  statistics drift with every re-ingest.

**Change (either one):**
- (a) Drop the WHEN clauses so every `content_block` row is indexed, with NULL
  indexed as empty. This costs one docsize row per block.
- (b) Index only searchable rows through a dedicated FTS5 table with
  `content='', contentless_delete=1` (SQLite ≥ 3.43; both runtimes qualify).
  The ingester writes and deletes it explicitly, keyed by `block_id`.

Either way, add `integrity-check` with rank 1 to the tester's checks.

### M4. Two app processes can ingest at once; the design assumes a single writer thread

**Evidence:**
- `app.py` starts its own `server.serve(0)`; `./run.sh --browser` does the same;
  and `.venv/bin/python server.py` (port 8765) is a third, independent process.
  The brief names both ways of running the app, so a window and a browser server
  can easily run side by side.
- §6.4 has "One writer: an ingester thread" per process, and §6.1 only says the
  offset advances in the same transaction as the rows. If the stored
  `ingested_offset` is read before `BEGIN IMMEDIATE` (as `proto_ingest.py` does),
  two processes read the same bytes, and the second fails on
  `UNIQUE(file_id, line_no)`.
- Worse, if the implementer writes `INSERT … ON CONFLICT DO NOTHING` on
  `transcript_line` (the design's "every insert is keyed … ON CONFLICT DO
  NOTHING"), `lastrowid` is stale, and entries get attached to the wrong
  `line_id`.
- Startup reconciliation ("`starting`/`running` with dead pid → `lost`") runs in
  each process. A run owned by a live sibling process is left alone, which is
  correct. But nothing ever finishes a run whose owning process exited while the
  child `claude` kept running. That row stays `running` forever, and because of
  `run_one_active_per_session` every later run on that session is refused.

**Change:**
- Specify that an ingest batch does `BEGIN IMMEDIATE`, then re-reads
  `source_file`, then stats and reads the file, all inside the transaction.
  Never use `DO NOTHING` on `transcript_line`; a conflict means another writer
  got there first, so roll back and skip.
- Add `run.owner_instance` (an app-instance UUID plus pid) and
  `run.proc_started_at` (process start time, to guard against pid reuse; Claude
  Code's own `sessions/*.json` carries `procStart` for the same reason).
  Reconcile periodically (for example every poll), not only at startup. A run
  whose pid is alive but whose owner instance is dead can be adopted, by watching
  the transcript for its end, or marked `lost` once the pid exits.
- Alternatively, make the app single-instance with a lock file. State the choice
  either way.

### M5. Database location, backup and recovery are not specified

The design never says where the database lives. The only hints are
`sqlite3 forks.db` and `datasette forks.db`. Because of M2, it holds the only
copy of anchors, forks, prompts, runs and of every thread whose transcript
Claude Code has cleaned up.

**Evidence:**
- The repo sits on `~/Desktop`. The machine's `MobileMeAccounts.plist` lists the
  `CLOUDDESKTOP` service as `active` (iCloud Drive reports `Enabled: False`, so
  syncing could not be confirmed).
- A WAL database in a synced folder is a known corruption risk: the main file,
  `-wal` and `-shm` are uploaded independently. It would also re-upload about
  270 MB.
- The repo's `.gitignore` does not cover `*.db`, `*.db-wal` or `*.db-shm`, and
  the database contains conversation text.

**Change:** specify all of the following.
1. **Path:** `~/Library/Application Support/claude-session-forks/forks.db`,
   overridable with an environment variable (tests need that). Add `*.db*` to
   `.gitignore` in case someone points it at the repo.
2. **Backup:** on startup (and daily), run `VACUUM INTO` or the
   `sqlite3.Connection.backup` API to a rotating `backups/forks-YYYYMMDD.db`
   (keep about 7). Also run a cheap export of the `v_app_tables` rows to JSON
   (a few hundred KB), which survives schema changes.
3. **Recovery when the file is missing or corrupt:**
   - create it with the migrations and run the full scan;
   - restore app tables from the latest backup or export;
   - fall back to re-importing `forks.json.migrated` and `prompts/`. This means
     the legacy files must be kept, not deleted, which §6.6 already does.
   - on `PRAGMA quick_check` failure at startup, move the file aside and recover
     the same way.

---

## SHOULD FIX

### S1. `v_chip` numbers chips per host session; the UI numbers them per message

- The UI uses `state.forks.filter(f => f.line === m.line)` and then
  `makeChip(f, i + 1)` (`static/index.html:454-457`, and `:803` for threads).
- `v_chip` uses `row_number() OVER (PARTITION BY a.session_id ORDER BY
  f.created_at, …)`.
- On real data, the two chips at line 74 of `70eaa110` come out as **1 and 3**,
  where the UI shows 1 and 2.
- §9 says "chips numbered per host message", which contradicts the DDL.

**Fix:** `PARTITION BY a.session_id, a.entry_uuid`.

### S2. The legacy `prefix_line_count` heuristic is off by 9 lines on every fork

- `prefix_line_count` comes out as `cut_line_no + 10` on all 11 migrated forks.
  For example `3e4a399a` has cut line 74 and a prefix of 83.
- Lines 75–82 of that fork are `ai-title, mode, permission-mode, session-owner,
  atis-latch, tools-used, file-history-snapshot ×2`. Claude Code wrote them on
  resume, so they are the fork's own lines, but the heuristic ("leading lines
  whose UUIDs exist in the parent, metadata lines included") counts them as
  inherited.
- The heuristic is also unnecessary. `fork_session` writes exactly the non-blank
  lines `lines[:cut+1]` (and no transcript here contains blank lines).

**Fix:** `prefix_line_count` = the number of non-blank physical lines among
parent lines `0..cut_line_no`. Keep the UUID comparison only as a sanity check.

### S3. Unknown line types that carry a `uuid` must still become tree nodes

- Dispatch is on `line_type.handling`, and unknown types become `raw`.
  `entry.entry_type` is limited by a CHECK to four values.
- On this machine every uuid-bearing line is one of those four types, and no
  parent link points at another type (verified).
- Earlier Claude Code versions did write uuid-bearing lines of other types into
  the chain, such as `progress` and `summary`. A new type would break Q6: the
  walk stops at a parent that is missing from `entry`. Nothing reports it,
  because `parent_uuid` is a soft reference.

**Fix:**
- Dispatch "has `uuid` and `timestamp`" → `entry`, whatever the type. Relax
  `entry_type` to free TEXT, or add `'other'`, with role `'other'`.
- Add a health view, `v_dangling_parent`: main-thread entries whose
  `coalesce(parent_uuid, logical_parent_uuid)` is not found in the same session.
  Today it should return only the 5 known subagent first lines, and those are
  excluded because they are subagent lines.

### S4. One colliding UUID between a main file and a subagent file would abort the whole session's ingest

- `UNIQUE(session_id, uuid)` spans the main file and every subagent file, because
  subagent lines carry the parent's `sessionId`. There is no collision today.
- Nothing guarantees it, though; a context-inheriting subagent could copy parent
  messages.
- Because ingestion is one transaction per session (main file plus subagents), a
  single collision makes the whole session fail to ingest.

**Fix (either one):**
- Specify the conflict handling: the subagent line keeps its `transcript_line`
  with `parse_error = 'duplicate uuid'` and no `entry`.
- Or key subagent entries separately: `UNIQUE(session_id, subagent_key, uuid)`,
  where `subagent_key` is `''` for the main thread, and point app FKs at
  `(session_id, '', uuid)`.

### S5. Fork detection (§6.3 step 7) is ambiguous between sibling forks and races the legacy import

- Forks `5afc7152` and `5cd58278` were both cut at line 441 of `70eaa110`.
  `9808a290` (cut 469) contains the same first 442 parent lines.
- "A session whose first entries' UUIDs equal another session's prefix" therefore
  matches `70eaa110`, `9808a290` and the sibling fork equally well. The
  heuristic can pick a sibling as the parent.
- Step 7 also runs on every scan, starting with the first one. The legacy import
  (§6.6) runs *after* the first full scan, so the 11 app forks would first be
  inserted as `created_by = 'detected'`. The import would then hit the `fork`
  primary key.

**Fix:**
- Run the legacy import before detection.
- Choose as parent the candidate in which the last shared UUID is **not**
  inherited (its own line, `inherited = 0`), with ties broken by the longest
  shared prefix.
- Never overwrite a fork row whose `created_by = 'app'`.

### S6. Memory files: `python-frontmatter` fails on real data, and frontmatter comes in two shapes

- All 122 memory files were parsed with `python-frontmatter` 1.3.0.
  **`project_prospector_tool.md` raises `yaml.ScannerError`**, because an
  unquoted `description:` contains `: `. Claude Code reads that file without
  complaint.
- The type sits in `metadata.type` in 98 files and in top-level `type` in 9.
- `originSessionId` appears in `metadata` (85) and at the top level (7).
- 14 files have no frontmatter at all.

**Fix:**
- Catch YAML errors and store `body` with `frontmatter_json` NULL and a parse
  error on `source_file.error`, or fall back to a lenient `key: value` parser.
- Map `memory_type` and `origin_session_id` from either location.

### S7. Some UI functionality still needs ad-hoc code the design does not acknowledge

- **Q2 drops nested tool-result content.** It joins only `parent_block_id IS
  NULL`, while 1,294 `tool_result` blocks have NULL `text` because their content
  is a list. Today `server.py` shows the joined text children (`block_text`), so
  those results render empty.
- **Q2 relies on unspecified aggregate order.** The design itself notes
  "json_group_array keeps position order because …". `json_group_array(… ORDER
  BY …)` needs SQLite 3.44, and the Apple CLI is 3.43. Use an ordered subquery,
  or assemble the blocks in Python.
- **Display cleaning is not modelled.** `server.py` strips
  `<system-reminder>…</system-reminder>`, strips tags in titles (`clean_title`),
  truncates tool output to 600 characters and summarises tool inputs.
  `v_session_title.first_prompt` and `content_fts` therefore show and index raw
  reminder text.

**Fix:**
- Add a `content_block.display_text` column (or a `search_text` derived at ingest
  time) with reminders stripped, and index that.
- Have Q2 include children, or add a `v_block` view that folds tool-result
  children into their parent.
- List in §7 the presentation logic that stays in Python: tool-input summaries,
  truncation, and image URLs.

### S8. Forking at a line that has not been ingested yet

- The UI posts `{path, line}`. The fork transaction needs `cut_entry_uuid` from
  `transcript_line`/`entry`, and the anchor's FK needs that entry to exist.
- While a session is being tailed, the selected message may be newer than the
  last ingest, so the lookup fails or the commit is refused.

**Fix:** specify that `/api/fork` first ingests the parent file synchronously in
the same `BEGIN IMMEDIATE`, then resolves `line` → `uuid`. Better, have the UI
send `uuid` and keep `line` only for verification.

### S9. `v_session_list` counts are not what the sidebar wants

- `message_count` counts copied prefix lines: fork `f8b76b31` reports 152 when
  its own count is 3. Assistant lines are counted per block, so one response
  counts several times.
- `last_activity_at` includes subagent entries.

**Fix:**
- Add `own_message_count` (`inherited = 0`, human or assistant, counted as
  `count(DISTINCT coalesce(response_id, line_id))`).
- Filter subagent entries out of recency, or state that they count on purpose.

### S10. Drop bytes nobody reads

Space by table on the 269 MB database (measured with `dbstat`):

| Table | MB | Notes |
|---|---|---|
| `content_block` | 92.5 | tool_result text 35.6, **thinking `signature` 21.4**, tool_use `input_json` 14.1, text 7.6, thinking text 0.1 |
| `attachment` | 49.3 | |
| `entry` | 33.5 | plus about 21 MB of indexes |
| `content_fts` | 32.9 | |
| `transcript_line` | 14.2 | of which `raw` 8.9: **`api-request` 6.1**, `queue-operation` 1.8, `file-history-snapshot` 0.9 |

- Thinking signatures are opaque and needed only to replay a request to the API,
  which the app never does. Leave them out (−21 MB, 8 %).
- Make `api-request` `reference_only` (−6 MB).
- Drop the `transcript_line_type` index (1.8 MB); no query in §7 uses it.
- Correct §5.8 as well: it says "entry metadata (~116 MB)", but `entry` plus its
  indexes is about 55 MB.

### S11. Runs: record the stream, not only the exit

- Stdout and stderr are written to `run` only on exit, so a crash loses them.
- The design recommends `--output-format stream-json` (agreed), but the schema
  keeps only the final `result_*` fields.

**Fix:** store `session_id` and `uuid` from the stream's `system/init` event
(Claude Code's view of which session it wrote to), and append stdout to the row
or to a log file under the app data directory while the run is going.

---

## CONSIDER

**C1. `transcript_line` per physical line: keep it.** The table plus its two
unique indexes and its type index is about 19 MB of 269 (7 %), and 8.9 MB of that
is `raw`. Without `raw` and the type index it is about 8 MB for 90k lines, roughly
90 bytes per line. It is what maps the UI's `line` to `uuid` to a byte range, and
what makes `v_run_entry` exact.

The alternative is to keep only offsets and leave content in the files: drop
`content_block.text`, `input_json` and the attachment BLOBs (about 140 MB), and
read lines back by `byte_offset` when rendering. That would cut the database to
roughly 100 MB. But because of M2 the copies are the only record after 30 days,
so **copying content is the right trade-off**. The design should give that reason
explicitly.

**C2. Two database files.**
- Option: put the mirror in `cache.db` (disposable, rebuildable) and the app data
  in `app.db` (small, backed up), joined with `ATTACH`.
- §5.2 rejected `ATTACH` because foreign keys cannot cross files. After M2, the
  app→entry FKs become soft anyway, which removes the main objection.
- Backups become a copy of a few hundred KB.
- Recommended if M2 is fixed the soft-reference way. Otherwise keep one file and
  do M5.

**C3. Narrower FTS.** `tool_result` text (35.6 MB) dominates the FTS index. If
search is meant to find conversation text, index only human and assistant text
(plus thinking), and offer tool-output search as a separate, optional index.
Q9 already excludes subagents through `v_main_entry`; for `ingestion` 15 hits
are subagent-only. Decide whether that is intended.

**C4. Anchor resolution columns are speculative.** `char_offset` counts
characters in the browser's DOM text (`messageText()` inserts `\n` at block
boundaries, `static/index.html:491-500`). The backend cannot reproduce that
without a DOM. Until the UI writes resolutions back, `resolved_start/_end`,
`resolution` and `render_version` will stay NULL or 'unresolved'. Either define
that write-back endpoint, or drop the columns until it exists.

**C5. Packages.**
- `yoyo-migrations` 9.0.0 applied the baseline on Python 3.14.5 with PRAGMAs and
  `BEGIN`/`COMMIT` removed. All 6 trigger bodies came through intact
  (sqlparse 0.6.1), so the splitting risk the design flags did not happen.
- Under `-W always` it emits `DeprecationWarning: The default datetime adapter is
  deprecated as of Python 3.12`. That is harmless today and worth pinning
  (`yoyo-migrations==9.0.0`).
- yoyo opens its own connection, so close it before the app opens its own.
- Its dependencies are `sqlparse`, `tabulate` and `importlib-metadata`.
- A 30-line `PRAGMA user_version` runner would also be defensible, but yoyo is
  acceptable.
- `python-frontmatter` is fine with the S6 fallback.
- Stdlib `sqlite3` is the right driver. Note the Python 3.12+ pitfall: with
  `autocommit=False`, `PRAGMA foreign_keys=ON` runs inside an implicit
  transaction and **silently does nothing**. Keep the default transaction control
  or set `autocommit=True`, and assert `PRAGMA foreign_keys` returns 1 after
  connect.

**C6. `trusted_schema`.**
- Confirmed: Apple's CLI defaults to 0, and inserting into `content_block` fails
  with `unsafe use of virtual table "content_fts"`. Python's build defaults to 1.
- The `PRAGMA trusted_schema = ON` in the schema file only affects the connection
  that applies it, and it is removed for yoyo anyway.
- Document for the tester that ad-hoc CLI writes need `PRAGMA
  trusted_schema=ON;` first.
- Keep views free of 3.44+ syntax so the CLI can still read them (see S7).

**C7. Growth and vacuum.**
- History suggests about 60 sessions a month, at about 2.9 MB of database per
  session. If missing sessions are retained (M2), that is about 175 MB a month,
  or **about 2 GB a year**.
- `PRAGMA auto_vacuum = INCREMENTAL` only takes effect on an empty database, so
  decide it in migration 0001.
- Run `PRAGMA optimize` on close. A purge then reclaims space with
  `incremental_vacuum`.

**C8. Sources neither the brief survey nor the design models.** None of these
blocks the app; list them as known gaps.
- `~/.claude.json`: MCP servers and per-project trust; note it lives outside
  `~/.claude/`.
- `~/.claude/skills/`, `commands/`, `plugins/` and `mcp-servers/`. The brief
  lists them; the design covers MCP servers only through
  `settings_file.content_json`.
- The scratchpad `tasks/<id>.output` files that `task_notification` entries refer
  to.
- `projects/<enc>/<session>/tool-results/` (28 sessions) is stored only as a path.
- `cc_process` lacks `procStart`, `pidDomain` and `nameSource`. `procStart`
  matters for M4.

**C9. Q6 cost.**
- The design quotes 3 ms for 192 nodes. Measured: 73 ms for a 1,001-node path
  (`1cfc00c3`) and 42 ms for 2,032 nodes (`4f6fdd4a`), warm.
- Fine for an on-demand view.
- If the UI switches to the active path by default, store `entry.on_active_path`
  or a depth, maintained by the ingester.

**C10. Line numbering in the app code.**
- `fork_session` uses `f.read().splitlines()`, which also splits on ` `,
  ` `, `\x85` and `\x0c`. `parse_session`, `transcript_line` and the UI's
  `line` count only `\n`.
- No transcript here contains those characters today. If one ever does, the cut
  line and `cut_line_no` stop matching.
- The implementer should split on `b"\n"` only, and copy the raw bytes of
  prefix lines instead of `json.dumps` re-serialisation, which also changes
  their bytes.

**C11. `role = 'human'` for subagent prompts.** All 96 subagent first prompts are
classified `human`. Every view filters on `subagent_id`, so nothing breaks today.
A `subagent_prompt` role (or classifying with `isSidechain`) would make `role`
mean what the CHECK comment says.

---

## Citation check

| Source | Verdict |
|---|---|
| llm logging | Accurate. The page shows `threads` (`forked_from`, `tip_message_hash`), `turns`, hash-keyed `messages`, `parts`, the legacy `responses`, `attachments`, `prompt_attachments(order)`, `tool_calls`/`tool_results`, and `responses_fts` as external content. The page shows no triggers, so "plus triggers" is the designer's addition, not llm's. |
| Open WebUI | Accurate. `chat.current_message_id` is a column, messages are in `chat_message`, and the tree is rebuilt from `parentId`/`childrenIds`. |
| FTS5 | The tokenizer and external-content parts are accurate. The "documented trigger trio" claim is not (M3). |
| SQLite FK, STRICT and trusted_schema | Accurate; the `trusted_schema` behaviour was reproduced. |
| Claude Code settings | The design does not cite `cleanupPeriodDays`. The on-disk evidence in M2 shows it in effect. |

---

## Verdict

**The implementer should not start until M1–M5 are addressed in a revised
design. None of them needs a redesign: each is a local change to the DDL or to
§5/§6.** The core model (mirror/app split, entry–response–block, adjacency tree
with `prefix_line_count`, natural-key app references, views for derived facts)
is sound and should stay.

What the designer should change in the revision:

1. **M1:** response upsert takes the last line's usage, stop reason and errors
   (`DO UPDATE`, plus `last_line_no`); tie `model_response` to its lines so a
   rewrite removes it; correct finding 1.
2. **M2:** declare the database the archive for transcripts Claude Code has
   deleted:
   - make app→entry references soft, with an orphan status and view, and keep
     the FKs to `session` only;
   - replace the `conflict` freeze with "ingest the new content and flag
     anchors";
   - rewrite §5.2 "full rebuild" accordingly;
   - optionally add a prompt to set `cleanupPeriodDays`.
3. **M3:** remove the WHEN clauses from the FTS triggers, or move to a
   `contentless_delete` index; add `integrity-check` (rank 1) to validation.
4. **M4:** define the multi-process story:
   - read the offset inside `BEGIN IMMEDIATE` and never use `DO NOTHING` on
     `transcript_line`;
   - add run ownership columns (`owner_instance`, `proc_started_at`);
   - reconcile periodically, or make the app single-instance.
5. **M5:** define the database path (Application Support, with an environment
   override), the backup routine (`VACUUM INTO` with rotation plus a JSON export
   of the app tables), the recovery path, and the `.gitignore` entries.
6. Fold in S1 (chip partition), S2 (exact prefix count), S3 (uuid-based
   dispatch), S5 (detection order and parent choice), S6 (lenient frontmatter)
   and S8 (synchronous ingest before a fork). Each is a few lines in the DDL or
   in §6.
7. State the remaining ad-hoc presentation code (S7) and the size reductions
   (S10) so the implementer does not have to rediscover them.

The CONSIDER items can be decided by the designer or deferred to the
implementer, as long as the decision is written down.
