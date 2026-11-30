# 05 — Black-box test report: `feat/data-model`

Stage 4 of the designer → critic → implementer → tester pipeline. Everything was
tested from outside, as the specification describes it: HTTP, the `python -m forks`
command line, the SQLite file, and the browser UI. The specification is
`03-design-final.md`, `03-schema.sql`, `04-interface.md`, `00-brief.md` and the
README. I did not read the implementation (`server.py`, `app.py`, `forks/`,
`tests/`, `static/`) or the git history. Where a Python traceback appears below, it
is the server's own console output.

Date: 2026-11-30. Branch `feat/data-model`; the branch was not switched, nothing was
committed, and no tracked file was changed. The repo's `forks.json` is still in
place and was never renamed.

## 1. Environment and isolation

| | |
|---|---|
| Machine | macOS (Darwin 24.6), Python 3.14.5 (`.venv`), sqlite3 CLI 3.43.2, claude 2.1.326 |
| Scratch root `$S` | `/private/tmp/claude-502/-Users-aleksandermako-Desktop-jw-app/bff928b7-…/scratchpad/tester` |
| Old processes left alone | `server.py` on 8765 (pid 46603) and the `app.py` window (pid 47926). Neither was touched. Port 8765 was not used. The real default database (`~/Library/Application Support/claude-session-forks/`) did not exist before the test and was never created. |
| **Real-data instance** | `CLAUDE_FORKS_HOME=$S/real/home`, `CLAUDE_FORKS_LEGACY_DIR=$S/real/legacy` (a **copy** of the repo's `forks.json` and `prompts/`), Claude dir = the real `~/.claude`, read only. Ports **8791**, 8792 (second `server.py`), and a random port for `./run.sh --browser` (started with `BROWSER=true`, so no browser window opened). |
| **Synthetic instance** | `CLAUDE_FORKS_HOME=$S/syn/home`, `CLAUDE_FORKS_CLAUDE_DIR=$S/syn/claude` (a fake `~/.claude` I generated: `$S/syn/gen.py`), `CLAUDE_FORKS_LEGACY_DIR=$S/syn/legacy` (my own `forks.json` with two threads on line 6 of session `aaaaaaaa…`). Ports 8793 and 8794. `PATH` started with `$S/syn/bin`, which holds **my own** fake `claude` (honours `FAKE_CLAUDE_SLEEP`/`FAKE_CLAUDE_EXIT`, writes stream-json and transcript lines under `$CLAUDE_CONFIG_DIR`). I did not use the repo's `tests/bin/claude` or `tests/fixtures`. |
| Default-location test | `HOME=$S/fakehome` with no `CLAUDE_FORKS_HOME`, so the default path resolved under the fake home. |
| Real `claude` runs | 9 headless runs, all `haiku`, trivial prompts, in `$S/work`, about $0.02 in total. They wrote new transcripts under `~/.claude/projects/-private-tmp-claude-502--…-scratchpad-tester-work/`, which is Claude Code's normal behaviour. I deleted nothing under `~/.claude`. |
| Shutdown | I stopped every server I started (8791 with SIGTERM; 8792 was the `kill -9` subject; 8793 and 8794 with SIGTERM; `run.sh --browser` with SIGTERM). The Playwright browser is closed. |

Things I changed outside the scratchpad, as the checklist asks: one Claude scratch
images directory (`/private/tmp/claude-502/-private-tmp-claude-502--…-tester-work/1e0719a4…/images`)
was deleted for item 16, and Playwright snapshots/screenshots landed in
`~/Desktop/jw-app/.playwright-mcp/` (the MCP's fixed output folder, already untracked).

## 2. Acceptance checklist (03-design-final.md §11.6 / 04-interface.md §5)

| # | Item | Result | Evidence (command → observed) |
|---|---|---|---|
| 1 | Location | **PASS** | With `HOME=$S/fakehome` and no overrides, `forks paths` → `…/fakehome/Library/Application Support/claude-session-forks/forks.db`. After `forks ingest` the file exists and `PRAGMA journal_mode` → `wal`. `CLAUDE_FORKS_DB=$S/custom/x.db forks ingest` → `db_path` `$S/custom/x.db`, file created. `git ls-files '*.db*'` → nothing. `.gitignore` has `*.db`, `*.db-wal`, `*.db-shm`. (Deliberately not run against the real HOME: it would import and rename the repo's real `forks.json`.) |
| 2 | Integrity | **PASS** | Real DB (216 MB): `PRAGMA integrity_check` → `ok`. `PRAGMA trusted_schema=ON; INSERT INTO search_fts(search_fts, rank) VALUES('integrity-check',1)` → exit 0, and the same for `history_fts`. `PRAGMA foreign_key_check` → empty. `GET /api/health` → `"fts":{"search_fts":"ok","history_fts":"ok"}`, `"ok":true`. `forks health --full` → `ok: true`, `integrity_mode: integrity_check`, exit 0. |
| 3 | Session list | **PASS** (one exception, see m3) | 96 `~/.claude/projects/*/*.jsonl` files before my runs; `/api/sessions` listed 95. The one missing, `ea227933…`, contains only `/clear` command lines, so it has no prompt. Sorted newest first: yes. `8c2944df…` has depth 3. Depths: 82×0, 9×1, 3×2, 1×3. Title sources: 76 `ai`, 11 `fork_question`, 6 `first_prompt`, 2 `custom`. No null titles. |
| 4 | Legacy migration | **PASS** | After the first start the legacy dir holds `forks.json.migrated` and `prompts/`, and `forks.json` is gone. `GET /api/session?id=70eaa110…` → chips `[(74,1),(74,2),(380,1),(441,1),(441,2),(469,1)]`, exactly as specified. `v_chip` lists all 11 legacy threads (also on hosts `9808a290` 811/860, `befb7692` 825, `bff928b7` 469, `c0f7b233` 101), numbered per message. `SELECT count(*) FROM fork WHERE created_by='app'` → 11. `GET /api/thread?id=c0f7b233…` → the first message is line 83, the thread's own prompt; `inherited_until_seq` = 75 for cut 74. `health.startup.legacy.state = "imported"`, 11 sessions. |
| 5 | Fork flow | **PASS** | `POST /api/new` (haiku, `$S/work`) → run 1 `succeeded`. `POST /api/fork {path, line:25, uuid, selection:"HELLO-NEW", question:"Reply with exactly: FORK-OK", model:"haiku"}` → `{"id":"f7a4707b…","launched":"inline","run_id":2}`. `GET /api/thread` showed `running: true`, then the reply `FORK-OK` (line 32, `claude-haiku-5-5`). `GET /api/runs?session_id=f7a4707b…` → `status succeeded`, `exit_code 0`, `result_cost_usd 0.00038`, `reported_native_session_id == f7a4707b…`, 5 entries; `v_run_entry WHERE run_id=2` → 5 rows. Fork file: the first 26 lines are byte-identical to the parent apart from the `sessionId` rewrite. |
| 6 | One run at a time | **PASS** | While run 2 was running, `POST /api/thread/ask` → **409** `{"error":"a run is already in progress for this session"}`, and the same for `/api/continue`. After it finished: 200 (run 3, `FOLLOW-OK`). Race across two instances on one DB (8793 and 8794 posting `/api/continue` for the same session at the same moment, 4 rounds): every round gave exactly one 200 and one 409. |
| 7 | Owner crash | **PASS** | *Real haiku:* a run was started on 8792 and the instance killed with `kill -9`. 8791 showed `running` and then `lost` once the child ended, with `result_status success` and `result_cost_usd` recovered from the `.out` file. The reply (a 1,200-word story) was visible in `/api/thread`, and the next `POST /api/thread/ask` was accepted (run 9). *Fake CLI, 50 s:* kill -9 at 19:34:21, restart. Run 1 stayed `running` until 19:34:46, was `orphaned` from 19:34:50 (adopted by the new instance) while the child lived, and became `lost` at 19:35:11 when the child exited. `/api/thread` then showed the reply, and the next ask → 200, `succeeded`. |
| 8 | Two instances | **PASS** | `server.py` 8791 + `server.py` 8792 + `./run.sh --browser` (port 62423) on one DB. `/api/sessions` was identical on all three (99 sessions; diff empty). `SELECT count(*) - count(DISTINCT session_id‖thread_key‖native_id) FROM entry` → 0. `/api/health` listed 3 instances, all `alive: true`. Six simultaneous `POST /api/ingest` (3 per instance) → all 200, `duplicate_entries 0`. |
| 9 | Search | **PASS with one exception (m2)** | `q=NESTED-OK` → 2 hits (the thread's prompt and reply), each once. `q=GTM-53RWB5` → 4 distinct (session, uuid) pairs, no fork-copy duplicates. On synthetic data, `zebrafinch` → only the original session, not the detected fork copy `bbbb…`. Subagent text (`emuword`) → 0 hits; reminder text (`SECRET-REMINDER`) → 0. Exception: `q=system-reminder` returns one real assistant reply whose text contains an unclosed `<system-reminder>` (m2). |
| 10 | Incremental tail | **PASS** | Synthetic session `dddd…`: half a line appended → `GET /api/session` gives 8 messages, no error. `printf '}\n'` → 9 messages, the last one `hello tail`, on that same request. Then `{"type":"never-seen"}`, an unknown type carrying a uuid, and `NOT JSON AT ALL` → no error and health ok. `line_type` auto-registered `never-seen` and `weird-with-id` as `raw`. The uuid line became an entry with `role 'other'`. The garbage line is kept with `parse_error 'invalid JSON…'` and its raw text. |
| 11 | Archive | **PASS** | Deleted the `cccc…` transcript and a subagent file, then `POST /api/ingest` → `marked_missing: 2`. `/api/sessions` still lists `cccc…` with `transcriptStatus: "missing"`. `/api/session?id=cccc…` → 200 with both messages. Search still finds its text. `forks purge` (dry run) lists exactly those two files. |
| 12 | Rewrite | **PASS** | `head -n 3` on `aaaa…` (the legacy threads are on line 6) → `transcript_rewritten: 1`, `rewrite_count 1`. `/api/health` → `ok: true`, `orphan_anchors` lists both anchors, `orphan_forks` lists the 2 legacy forks plus the detected fork `bbbb…`. The session's chips come back with `line: null, orphan: true`. A line appended afterwards appears. Restoring the original file → rewrite again, 0 orphans, usage back to 500. A same-size, one-character content change is also detected as a rewrite. |
| 13 | Backup | **PASS** | After start: `backups/forks-20261130.db` and `export/app-20261130.json` exist. With 8 dummy `forks-202601NN.db` and `app-202601NN.json` files added, `POST /api/backup` left 7 of each (the oldest two pruned). The backup passes `quick_check` and holds the data. `forks backup` and `forks export FILE` work. |
| 14 | Recovery | **PASS for the documented scenario; FAIL on a variant (M1)** | Stopped the instance, `echo garbage > forks.db`, removed `-wal`/`-shm`, started again → `forks.db.corrupt-20261130T193607`, `recovery.state: "backup"`, the 3 threads and their chips are back, and the archived session `cccc…` is back too. With no backups: `state "fresh"` + `export_restore` → threads back, `cccc…` gone (as documented). With no backups and an **unreadable newest export**: the start crashes (M1). |
| 15 | Usage | **PASS** | Real data, all 96 sessions with a live file: the database sum `output_tokens … AND subagent_id IS NULL` equals the last-line sum from the file for every session (0 mismatches; total 7,749,650). Today's real files contain no streaming partials (the first-line total is identical), so last-line-wins was proved on synthetic data: `msg_A1` with lines of 5, 5, 500 → 500, `part_count 3`; appending a further line of an existing `msg_A3` (7 → 99) on a later scan → 99, `part_count 2`. |
| 16 | Images | **PASS** | UI: a synthetic paste of a 16×16 red PNG into the "Fork from here" form showed a thumbnail. Asked with haiku, the reply was "Red". The thread's user message has an image block `src: /api/attachment/1363c28e…`. The run used `--input-format stream-json`. `curl /api/attachment/<sha>` → 200 `image/png`, and still 200 after `rm -rf …/1e0719a4…/images`. Unknown sha → 404. |
| 17 | Packages | **PASS** | `requirements.txt` pins `pywebview==6.2.1`, `yoyo-migrations==9.0.0`, `PyYAML==6.0.4`, `psutil==7.2.2`. `.venv/bin/pip check` → "No broken requirements found." |

**Totals: 17 of 17 items pass as written.** Item 14 has a failing variant (M1), and
items 3 and 9 each have a minor exception (m3, m2).

## 3. Specification conformance beyond the checklist

**Schema.** I built a reference DB from `03-schema.sql` and diffed `sqlite_master`
(whitespace-normalised) against the live DB:

- Every table, view, index and trigger matches exactly: 0 missing, 0 different SQL.
- Extra objects in the live DB are only the 4 yoyo bookkeeping tables (`_yoyo_log`, `_yoyo_migration`, `_yoyo_version`, `yoyo_lock`).
- Live objects: 38 indexes, 19 views, 6 triggers. The tables are the 52 designed tables, the 2 FTS tables with their shadow tables, and yoyo's tables.
- File-persistent pragmas: `journal_mode = wal` and `auto_vacuum = 2` (incremental) match.
- `user_version` is **0**; the spec DDL ends with `PRAGMA user_version = 1` (n1).

**Per-connection pragmas.** A fresh connection shows:

| Pragma | Python sqlite3 | macOS CLI |
|---|---|---|
| `foreign_keys` | 0 | 0 |
| `trusted_schema` | 1 | 0 |
| `busy_timeout` | 5000 | — |
| `synchronous` | 2 | — |

These are per-connection settings, so a fresh connection cannot show what the app's
`connect()` sets. The CLI's `trusted_schema = 0` is why the README asks for
`PRAGMA trusted_schema=ON` before ad-hoc writes.

**HTTP endpoints exercised:**

- All GET endpoints in 04 §2:
  - `/api/sessions`, `/api/session`, `/api/thread`, `/api/file`, `/api/attachment`, `/api/search`, `/api/health[?full=1]`, `/api/costs`, `/api/runs`, `/api/settings`, `/api/directories`, `/`;
  - shapes match the documented keys.
- POST `/api/fork`, `/api/new`, `/api/continue`, `/api/thread/ask`, `/api/ingest`, `/api/backup`, `/api/settings`.
- Error codes:

| Request | Status |
|---|---|
| fork with the wrong uuid | 409 "the transcript changed…" |
| fork without a question | 400 |
| fork at line 9999 | 404 "no message at that line" |
| fork from an unknown parent | 404 |
| a body that is not JSON | 400 |
| `/api/new` with a non-existent `cwd` | 400 |
| a bmp image | 400 |
| unknown `perm` | 400 |
| unknown setting key | 400 |
| `/api/thread?id=nope` | 404 `{"error":"unknown fork"}` |
| `/api/session?id=<unknown uuid>` | 404 |
| `/api/session?path=/etc/passwd` | 400 |
| `/api/file?path=/etc/passwd` | 404 |
| `/api/file` path traversal (`/private/tmp/claude-502/../../etc/hosts`) | 404 |
| unknown route | 404 |
| `/api/thread/open` on an unknown id | 404 |

- `POST /api/thread/open` was not run against a real session, because it would open Warp or Terminal.

**CLI.** `paths`, `migrate`, `ingest`, `health [--full]`, `backup`,
`search [--limit N]`, `export FILE` and `purge` (dry run) all work and print JSON.
`health` exits 0 when ok. `ingest` and `rescan` honour the environment overrides.

**Environment overrides.**

- `CLAUDE_FORKS_HOME`, `CLAUDE_FORKS_DB`, `CLAUDE_FORKS_CLAUDE_DIR` and `CLAUDE_FORKS_LEGACY_DIR` all take effect.
- With `CLAUDE_FORKS_CLAUDE_DIR` set, the `claude` children receive `CLAUDE_CONFIG_DIR`. My fake CLI logged `cfg = $S/syn/claude`.
- That variable does **not** reach `claude` in the terminal command (m1).

**Lifecycle.**

- SIGTERM on `server.py` sets `app_instance.stopped_at`.
- SIGTERM on `app.py --browser` does not (m5).
- Dead instances flip to `alive: false`.
- A failing run (fake exit code 3) → `status failed`, `exit_code 3`, `result_is_error 1`; `/api/thread` shows `lastRunStatus failed` and the stderr text as `error`.

**Ingestion robustness on the synthetic tree** (all PASS):

- **Idempotence.** I counted the rows of every table (`$S/counts.py`) before and after `POST /api/ingest` plus `forks ingest`: identical. The stats show `*_unchanged` and `seconds 0.0`.
- **Incremental tail.** Item 10 above, plus `transcript_appended`, `history_appended` (the new prompt is found in `history_fts`) and a memory file change (`instructions_rewritten: 1`).
- **Truncated last line, unknown line types, rewritten or truncated file, deleted file kept as archive.** Items 10, 11 and 12 above.
- **Subagent files.**
  - `agent-x1.jsonl` and `.meta.json` → one `subagent` row (type, description, `spawn_call_id toolu_1`) and 3 entries with `thread_key 'x1'`.
  - A subagent line reusing a main-thread uuid (`a-u1`) is accepted under its own thread key.
- **Duplicate uuids.** A main-thread line that repeats an existing uuid → `parse_error 'duplicate id'`, no entry, and the following line is ingested (`duplicate_id: 1` in the stats).
- **Fork copy detection.** `bbbb…`, a byte copy of `aaaa…` up to `a-a4` with its own lines added, was detected: `created_by 'detected'`, `cut_seq 6`, `inherited_until_seq 7`, depth 1, `own_message_count 2`. On real data, 2 implementer test copies were detected.
- **`sessions-index.json`.** Project 1 resolved its directory by `sessions_index` and its 2 entries (including one for a deleted file) were mirrored. Project 2 has no index and resolved by `transcript_cwd`.
- **`history.jsonl`.** Pastes go to `history_paste`.
- **Memory files.**
  - `good.md` (nested `metadata`) → `yaml`, with type and origin session.
  - `bad.md` (unquoted `: `) → `lenient`.
  - `broken.md` (invalid YAML) → `lenient`.
  - `none.md` and `MEMORY.md` → `none`.
- **Settings.** `env.API_KEY` is stored as `"<redacted>"`. Allow and deny rules were parsed into `cc_permission_rule` (`Bash`, `ls:*`).
- **Content.** Thinking, table markdown, a tool_use/tool_result pair, an inline base64 image (→ `attachment`) and `<system-reminder>` stripping (title and search) all behaved as specified.

**UI against the real data** (Playwright, port 8791; all PASS):

- **Session list.** Recency order, `fork` badge with `↳` indentation per depth, message counts, project names, filter box present.
- **Open a transcript.** "GTM container ID lookup" rendered 81 messages:
  - six numbered chips (`1, 2, 1, 1, 2, 1`) with inline `mark.anchor` highlights;
  - 2 GFM tables, 15 lists, 68 code elements, no raw pipe-table text, no `<script>` in messages.
- **Threads.** Opening chip 2 (OK-INLINE) opens the thread panel, crumbs `GTM container ID lookup › Reply with exactly: OK-INLINE`. That thread's chip "Nested test" opens a nested thread with three crumbs, and **BACK** climbs one level. Earlier image messages in that thread render from `/api/attachment/…`.
- **Fork from a highlighted passage.**
  - A mouse-drag selection made the "Fork from here" form show the passage. The model picker was set to haiku and an image pasted (see item 16).
  - The haiku answer "Red" arrived in the panel, and the chip numbering on the message became `1, 2`.
- **Follow-up.** In the thread footer I chose haiku and the second permission option and pressed ⌘⏎.
  - Run argv: `--model haiku --permission-mode auto`; reply `UI-FOLLOW`.
  - `session_pref` → `haiku | auto | inline`; `/api/settings` defaults → `haiku`, `auto`.
- **Continue composer.** The main composer with haiku → `UI-CONTINUE` appended to the transcript.
- **New session form.** "+ New", directory `$S/work`, haiku, prompt → transcript opened with `UI-NEW`.
- **Jump buttons.** "↑ Top" scrolled the transcript from 21537 to 379, and "↓ Latest" back to 21204. The README does not define their exact targets (n4).

## 4. Data quality on the real ingest

- **Health.** 502 files `ok`, 0 file errors, 0 dangling parents, 0 FK violations, 0 duplicate entries, 0 orphan anchors or forks, 15 branch points (the design measured 14 on older data). FTS is consistent.
- **Counts.** 96 sessions, 62,346 entries, 103 subagents, 10,264 responses, 12,273 tool calls (0 unpaired), 282 attachments, 5,821 history prompts, 143 instruction files. The first scan took 26.4 s; later scans take 0.1 to 0.2 s.
- **Tokens.**
  - 10.72 M output tokens over all responses (main threads 7.75 M) and 1.87 B cache-read tokens; no NULL output counts.
  - By model: `claude-fable-5-1` 7.5 M, `claude-opus-5-5` 3.2 M, haiku 49 k, 2 `<synthetic>` error responses with 0.
  - These figures are plausible for this machine.
- **Costs.**
  - Inherited cost is separated: fork `8c2944df` → cumulative $2.1529, inherited $2.0974, own $0.0556 (the design's figures); `f8b76b31` → $2.468 / $2.371 / $0.097.
  - `9808a290` → inherited 0. That is correct, because the parent's first `cost-state` line (line 473) lies after the cut (469).
  - `app_runs_cost_usd` double-counts (m4).
- **Chips.** Numbered per anchored message, oldest first (see item 4).
- **Response time (warm).** `/api/sessions` 0.09 s, `/api/session` (81 messages) 0.01 s, `/api/search` 0.005 s, `/api/health` 1.05 s (`quick_check` on 216 MB).

## 5. Findings

### BLOCKER
None found. I saw no data loss, no corruption and no crash in normal operation.

### MAJOR

**M1. Recovery crashes, and the app does not start, when the newest `export/app-*.json` is unreadable.** The documented recovery chain (backup → export → legacy) stops with an unhandled exception instead of moving on.

Repro (synthetic env, no healthy backups):
```sh
mv "$CLAUDE_FORKS_HOME/backups" elsewhere
echo '{not json' > "$CLAUDE_FORKS_HOME/export/app-20261201.json"   # newer than a valid app-20261130.json
echo garbage > "$DB"; rm -f "$DB-wal" "$DB-shm"
.venv/bin/python server.py --port 8793        # or: python -m forks migrate
```

- **Observed:**
  - `json.decoder.JSONDecodeError` traceback (`server.py main → serve → forks/service.py start → prepare_database → forks/db.py restore_app_data`) and the process exits. `forks migrate` crashes the same way.
  - The corrupt DB was already moved aside and a new empty one created.
  - An **older, valid** export in the same folder is never tried.
  - On the *next* start the app comes up with `recovery.state "ok"` and imports only the legacy file. Every app thread created after the legacy migration is then silently missing, even though a valid export existed. In my run, the thread "slow fork" and its 3 runs were lost from the DB.
- **Expected (04 §4, 03 §7.3):** use the newest *usable* export, otherwise fall back to legacy, and never fail to start. A half-written export is a plausible real case, for example after a crash or a full disk during the daily backup.

### MINOR

**m1. With `CLAUDE_FORKS_CLAUDE_DIR` set, the terminal command does not pass `CLAUDE_CONFIG_DIR` to `claude`.**

- **Observed:** `POST /api/fork` returned `"command": "CLAUDE_CONFIG_DIR='…/syn/claude' cd '…/syn/proj' && claude --resume <id>"`. A variable assignment in front of `cd` applies only to `cd`. Checked: `CLAUDE_CONFIG_DIR=/x cd /tmp && sh -c 'echo $CLAUDE_CONFIG_DIR'` prints an empty value in both zsh and bash.
- **Consequence:** with fixtures, a Warp/Terminal launch would resume from the real `~/.claude` and fail to find the forked transcript.
- **Expected:** `cd … && CLAUDE_CONFIG_DIR=… claude …`, or `export` first.
- This only affects fixture use together with a terminal launch.

**m2. A `<system-reminder>` text can reach search results and the transcript.**

- **Repro:** `GET /api/search?q=system-reminder` on the real data returns session `b7d6a489…` line 53. It is an assistant reply whose text begins with an unclosed `<system-reminder>\n<task-notification>…` (the model echoed it; there is no closing tag).
- `/api/session` renders that text as is.
- **Expected:** 03 §11.6 item 9 says "no result text contains `system-reminder`", and 04 says `<system-reminder>` blocks are removed. The input is pathological (the tag is never closed), so this is minor, but the stated invariant does not hold.

**m3. Sessions whose first prompt is a slash command with arguments are hidden from the session list and not searchable.**

- **Repro:** a transcript whose first user line is `<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args>PR 42 please check numbatword</command-args>`, followed by an assistant reply.
- **Observed:**
  - `v_session_list` → title NULL, `message_count 1`; the session is not in `/api/sessions`;
  - `search?q=numbatword` → `[]`.
- **Expected:** "lists every transcript that has a title or prompt"; the old app titled such sessions from the first user text with tags stripped.
- On real data this affects only a `/clear`-only session (`ea227933…`), which arguably has no prompt anyway.

**m4. `GET /api/costs` → `app_runs_cost_usd` double-counts on resumed sessions.**

- **Observed:** Claude Code's `total_cost_usd` on `--resume` is cumulative for the session. Run 2 reported $0.00038 and run 3 reported $0.00074508, which equals the `cost-state` cumulative after both runs. `app_runs_cost_usd` returned $0.00112478, the plain sum, so the first run is counted twice.
- The field is not defined precisely in 04, so it is minor; any UI that shows it will over-report.

**m5. A clean stop of `app.py --browser` (SIGTERM) does not mark its instance as stopped.**

- **Observed:** `app_instance.stopped_at` stays NULL (port 62423). The row only turns `alive: false` once its heartbeat is older than 30 s. `server.py` sets `stopped_at` correctly on SIGTERM.
- 04 promises the clean stop explicitly only for `server.py`; noted for consistency.

### NOTES

- **n1.** `PRAGMA user_version` is 0 in the live DB; `03-schema.sql` sets 1. yoyo tracks migrations itself, so this is harmless, but it differs from the spec DDL.
- **n2.** Turning `index_tool_output` on (`POST /api/settings`) does not backfill tool output that is already ingested. After an ingest, `search?q=file1` is still empty. Presumably only newly ingested lines are indexed; neither document says whether a backfill is expected.
- **n3.** First-prompt titles are not truncated. Two real sessions whose first prompt is a long workspace-naming system prompt show a title of several hundred characters in the sidebar. This is cosmetic; 04 does not specify a maximum.
- **n4.** "↑ Top" scrolls near the top (scrollTop 379, not 0). Its exact target is unspecified.
- **n5.** A UI fork answered by `claude-haiku-5-5` without `--model`, although the user settings say `claude-fable-5-1` (I had changed the wrong picker). Claude Code itself seems to keep a resumed session's last model. It is worth knowing that "Default (your settings)" on a thread may not mean the settings model.
- **n6.** The real `cost-state` data shows the cumulative cost restarting per session file, and no streaming-partial usage lines exist in today's real transcripts (first-line sum = last-line sum). The last-line-wins logic was therefore proved only on synthetic data.

## 6. Not verifiable from the outside

- The per-connection pragmas the app's own `connect()` sets (`foreign_keys = 1` asserted, `trusted_schema = ON`, `busy_timeout = 30000`, `synchronous`). A fresh connection always shows its own defaults.
- That every write is a short `BEGIN IMMEDIATE` transaction and that `source_file` is re-read inside the lock. I only saw the outcome: no duplicates, races resolved to one 200 and one 409, concurrent ingests clean.
- The timing promises: the 60 s full sweep, the 2 s tail of running sessions, the hourly backup check and daily backup while running, and the 10 s heartbeat. Behaviour consistent with them was seen; the exact intervals were not measured.
- The Warp and Terminal launches (`POST /api/thread/open`, launch `warp|terminal`): not run, because they would open real terminal windows with interactive Claude sessions. Only the returned `command` text was inspected (m1).
- `PRAGMA optimize` on close, and `incremental_vacuum` after a purge (`purge --yes` was not run).
- The native pywebview window and its folder dialog. The user's `app.py` window was left alone, and `run.sh --browser` was tested headless.
- The one-time move of the UI's `localStorage` defaults into `app_setting` (`ui_defaults_migrated`): it depends on a browser profile with old localStorage.
- Fork detection of real `claude --fork-session` copies: none exist on this machine. Only app-style byte copies were tested.

## 7. Verdict

*(Superseded by §8: after the fix round the branch is ready to merge.)*

**Ready to merge after M1 is fixed. No blockers.**

- All 17 acceptance items pass as specified, both on the real data (read-only ingest of `~/.claude`, legacy threads restored with their anchors) and on a synthetic tree that covers the edge cases.
- The schema matches `03-schema.sql` exactly.
- Ingestion is idempotent, incremental and tolerant.
- Runs survive an owner crash and are reconciled.
- Two or three instances coexist on one database without duplicates.

M1 matters because it hits the recovery path, which is exactly where the archive must not fail: one unreadable export file stops the app from starting and then leads to silent loss of app threads on the next start. The minor findings can be fixed after the merge.

---

## 8. Re-verification after the fix round (2026-11-30, 19:54–19:58)

I tested the current state of `feat/data-model` black-box, under the same rules as
before. Only the permitted documents were read; for this round that meant their fix
notes (03 "Fix round after the black-box test", 04 §2 and §4, the README). The
environment was the same:

- **Real data.** The pre-fix database `$S/real/home/forks.db`, which was created by the old code with `user_version 0`, was opened by the new code on port 8791. This tests the migration and the re-cleaning of rows ingested before the fix.
- **Synthetic data.** A fresh synthetic tree (`$S/syn/claude`, regenerated) with a new home `$S/syn/home2`, my fake `claude` CLI, and port 8793.

There were **no real `claude` runs** in this round, and all servers I started are
stopped. The `app.py` window that was running at the start of the first round
(pid 47926) was no longer running when I finished. None of my `kill` commands
targeted it: every one used the pids I recorded at launch (25403, 24245, 89448,
26395, 3325).

| Item | Result | Evidence |
|---|---|---|
| **M1** newest export unreadable, older one valid, DB garbage, no backups | **PASS** | Synthetic: thread "post-legacy thread M1" created through `POST /api/fork` after the legacy import, then `POST /api/backup`, server stopped, `backups/` moved away, `export/app-20261201.json` = `{not json`, `forks.db` = garbage. On start, stderr shows `recovery: skipping unusable export …app-20261201.json: JSONDecodeError…` and the server comes up. `/api/health.recovery` → `state "fresh"`, `export_restore.export = …app-20261130.json`, `skipped` lists the bad file. Chips on `aaaa…` line 6 → `(6,1,'Legacy Q1') (6,2,'Legacy Q2') (6,3,'post-legacy thread M1')`, and its run row is back. |
| M1 via `forks migrate` (same scenario) | **PASS** | exit **0**, the same warning on stderr, JSON `export_restore` from `app-20261130.json`. Afterwards the DB passes `quick_check`, `user_version 2`, 3 `app` forks, and the 3 prompts include "post-legacy thread M1". |
| M1 interrupted rebuild | **PASS** | Seven trials of `forks migrate` on the garbage-DB, no-backup scenario, killed with `kill -9` after 0.15 to 0.9 s. At 0.15 s the garbage file was still in place (not yet moved). At 0.25 s and 0.35 s `forks.db` was **absent** and `forks.db.rebuild` was left behind; no half-built database had been put in place. Runs that finished had all 3 app forks. In every case the next `forks migrate` recovered all 3 app threads and removed the leftover `forks.db.rebuild`. |
| **m1** terminal command | **PASS** | `POST /api/fork` (synthetic env, `CLAUDE_FORKS_CLAUDE_DIR` set) → `"command": "cd '$S/syn/proj' && CLAUDE_CONFIG_DIR='$S/syn/claude' claude --resume c8628386…"`. The assignment now comes after `cd … &&`, so it reaches `claude`. No terminal was launched. |
| **m2** unclosed `<system-reminder>` | **PASS** | Real data, pre-fix rows: the first scan on the new code reported `search_maintenance.recleaned: 1`. Afterwards there are 0 `search_doc` rows containing `system-reminder`; `search?q=system-reminder` → `[]`; `task-notification` → `[]`; the `b7d6a489…` transcript JSON contains no `system-reminder`, and the UI transcript text does not either. Synthetic new row `"Reviewing PR 42 <system-reminder>unclosed hidden dingoword"` → rendered as `Reviewing PR 42`, `search?q=dingoword` → `[]`. Note: the real message on line 53 consisted *only* of the unclosed reminder, so it no longer renders at all. That matches 04 ("an unclosed tag hides the rest of that text"). |
| **m3** slash-command first prompt | **PASS** | Synthetic session `9999…` (first prompt `/review` with args `PR 42 please check numbatword`) is listed with title `/review PR 42 please check numbatword`, `titleSource first_prompt`. `search?q=numbatword` and `q=review` each find it once as `kind: prompt`. Real data: the scan backfilled 28 commands. The `/clear`-only session `ea227933…` is now titled `/clear` but has 0 messages, so it stays unlisted, as 04 specifies. |
| **m4** `app_runs_cost_usd` | **PASS** | Fork `f7a4707b…`: the transcript's `cost-state` totals are 0.0003797, 0.00074508, 0.00223518 and 0.00334216, so the per-run deltas sum to 0.00334216. `/api/costs` → `app_runs_cost_usd 0.00334216`, which equals `cumulative_cost_usd` (it was 0.00112478 before the fix, at two runs). Session `8943635e…` (runs at 0.00471558 and then 0.00508898 cumulative) → `app_runs_cost_usd 0.00508898`. |
| **m5** `app.py --browser` SIGTERM | **PASS** | `BROWSER=true ./run.sh --browser` (pid 25403, port 51056), `kill -TERM` → the process exits, `app_instance.stopped_at = 2026-11-30T18:56:50.009Z`, and it is no longer listed among the live instances in `/api/health`. |
| n1 `user_version` | **PASS** (partly verifiable) | Pre-fix DB: 0 → **2** after the new code applied `0002.command-titles` (`health.migrations = ['0001.baseline','0002.command-titles']`). A fresh DB → 2. "1 after 0001 only" cannot be observed from outside: both migrations always run together. |
| n2 `index_tool_output` | **PASS** | Synthetic: `search?q=file1` (a tool result) → 0. `POST /api/settings {"index_tool_output":true}` → `search_maintenance.tool_output_added: 3`, and `q=file1` → 1 hit (`kind tool_output`, once although a fork copy holds it too). Setting it to `false` → `tool_output_removed: 3`, `q=file1` → 0, 0 `tool_output` docs, FTS `integrity-check` ok. |
| n3 long titles capped | **PASS** | Real `/api/sessions`: maximum title length 160, ending in `…`; maximum `firstPrompt` 300. The sidebar shows titles of 160 and 155 characters. |
| n4 "↑ Top" | **PASS** | UI, "GTM container ID lookup": scrollTop 21406 → **0** after "↑ Top", and 21537 after "↓ Latest". |
| n5 "Default (your settings)" on a resumed session | **PASS, with a note** | Synthetic (fake CLI), `/api/continue` with `model: ""` on a resumed session. The argv carries `--model <settings model>`, `run.model_requested` stays NULL. After changing `settings.json` to `claude-sonnet-5-5` and rescanning, the argv is `--model claude-sonnet-5-5`. **Note:** the settings model comes from the *ingested* settings. Before that rescan, the next run still passed the old `haiku`, so a change to `settings.json` takes effect only after the next sweep (≤ 60 s) or `POST /api/ingest`. The model of a real response was not checked: it would need a real non-haiku run, and the re-verification brief allowed haiku only. |

**Regression sanity (real data unless noted): all pass.**

- **Item 2.**
  - `/api/health` → `ok: true`, both FTS checks ok, 507 files ok, 0 duplicates, orphans or dangling parents.
  - `PRAGMA integrity_check` → ok; the CLI FTS integrity checks exit 0.
- **Item 3.** 99 sessions listed out of 100 files; the only unlisted one is the `/clear`-only `ea227933…`. `8c2944df` has depth 3.
- **Item 4.** `70eaa110` chips `(74,1) (74,2) (380,1) (441,1) (441,2) (469,1)`; the UI chips are still numbered `1 2 1 1 2 1`.
- **Item 9.** `NESTED-OK` → 2 hits; `GTM-53RWB5` → 4 distinct hits.
- **Costs.** `8c2944df` → $2.1529 cumulative, $2.0974 inherited, $0.0556 own.
- **Item 15.** 100 sessions, 0 mismatches.
- **Settings.** `GET /api/settings` works; an unknown key → 400.
- **Item 14 (synthetic, backup path).** `POST /api/backup`, garbage DB, start → `recovery.state "backup"`; all 3 threads back; `user_version 2`.
- The rest of the checklist was not re-run.

**New observations, none blocking:**
- n5 above: the settings model is read from the last ingested `settings.json`.
- A slash-command message still renders its raw `<command-message>/<command-name>/<command-args>` tags in the transcript. This is cosmetic; only titles and search clean them.

### Updated verdict

**Ready to merge.** Every finding from the first round (M1, m1 to m5) and every
re-tested note is fixed and verified black-box. No regressions were found in
recovery, search, session list, costs or settings, and there are no open blocker or
major findings. The only caveats are a settings-model staleness of up to one sweep
(≤ 60 s) and the items listed in §6 as not verifiable from outside.
