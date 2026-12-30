# 04 — Public interface (for black-box testing)

This document describes only what can be observed from outside: how to start the
app, its HTTP endpoints, its command line, where its files are, and how to exercise
every item of the acceptance checklist (03-design-final.md §11.6). The schema itself
(`docs/data-model/03-schema.sql`) is public too: every table and view named below
can be queried with `sqlite3`.

All paths below are relative to the repo, `/Users/aleksandermako/Desktop/nonlinear-vibe-coding`.

---

## 1. Starting the app

| Way | Command | Port |
|---|---|---|
| native window | `./run.sh` | random free port (internal) |
| default browser | `./run.sh --browser` | random free port, URL printed |
| server only | `.venv/bin/python server.py [--port N]` | 8765 unless `--port` |

- `run.sh` creates `.venv` and installs `requirements.txt` if needed. Manual install:
  `.venv/bin/python -m pip install -r requirements-dev.txt` (adds pytest, datasette).
- `server.py` and `app.py --browser` print `http://127.0.0.1:<port>` once listening.
  Stop them with Ctrl-C or `kill <pid>` (SIGTERM): a clean stop marks the instance as
  stopped (`app_instance.stopped_at`).
- Startup order: recovery check → migrations → instance registration → one-time
  legacy import → first use of the inbox (once: dismisses the `failed`, `denied` and
  `finished` items already there, then sets `inbox_started`) → HTTP server up →
  background scan of the Claude Code data (about 30 s on this machine the first time, < 1 s afterwards) → backup if the last one is
  older than 24 h. The UI is usable during the first scan; sessions appear as files
  are ingested.
- Several copies (window, `--browser`, `server.py`) may run at the same time on the
  same database.

### Environment variables

| Variable | Default | Effect |
|---|---|---|
| `CLAUDE_FORKS_HOME` | `~/Library/Application Support/claude-session-forks` | app data directory |
| `CLAUDE_FORKS_DB` | `$CLAUDE_FORKS_HOME/forks.db` | database file |
| `CLAUDE_FORKS_CLAUDE_DIR` | `~/.claude` | Claude Code data to read (point at a fixture copy). When set to anything else, the `claude` processes the app starts get `CLAUDE_CONFIG_DIR` set to it. |
| `CLAUDE_FORKS_LEGACY_DIR` | the repo directory | where the legacy `forks.json` / `forks.json.migrated` and `prompts/` are read from |

For fixture runs set all four (or at least HOME, CLAUDE_DIR and LEGACY_DIR); otherwise
the real legacy threads are imported into the fixture database.

### Files the app writes

| Path | Content |
|---|---|
| `$CLAUDE_FORKS_HOME/forks.db` (+ `-wal`, `-shm`) | the database (WAL mode) |
| `$CLAUDE_FORKS_HOME/backups/forks-YYYYMMDD.db` | daily backups, the 7 newest kept |
| `$CLAUDE_FORKS_HOME/export/app-YYYYMMDD.json` | daily JSON export of the app's own rows, 7 kept |
| `$CLAUDE_FORKS_HOME/runs/<run-uuid>.out` / `.err` / `.prompt.txt` | stdout (stream-json), stderr, terminal prompt of each run |
| `$CLAUDE_FORKS_HOME/forks.db.corrupt-<ts>` | a damaged database moved aside by recovery |
| `$CLAUDE_FORKS_HOME/forks.db.rebuild` | transient: a database being rebuilt by recovery, renamed to `forks.db` when complete |
| `<legacy dir>/forks.json.migrated` | `forks.json` renamed after the one-time import (`prompts/` is left as is) |
| `~/.claude/projects/<enc>/<new-id>.jsonl` | the forked transcript copy (as before); everything else under `~/.claude` is written only by `claude` itself |
| `~/.warp/launch_configurations/claude-fork-<id8>.yaml` | Warp launch (as before) |
| `$CLAUDE_FORKS_HOME/port` | the running app's port (written on every start, removed on a clean stop); read by the git hooks |
| `$CLAUDE_FORKS_HOME/git-hooks/post-commit`, `post-rewrite`, `previous` | written by `forks hook install` (`previous`: the earlier `core.hooksPath`) |
| `$CLAUDE_FORKS_HOME/commit-queue.jsonl` | hook deliveries made while the app was not reachable (one JSON object per line); drained into `commit_queue` by the next sweep, then emptied |

Ad-hoc writes with the macOS `sqlite3` CLI need `PRAGMA trusted_schema=ON;` first.

---

## 2. HTTP API

Base URL `http://127.0.0.1:<port>`. Bodies are JSON (`Content-Type: application/json`).
Errors are `{"error": "<text>"}` with status 400 (bad input), 403 (refused host or origin, below), 404 (unknown session /
thread / file), 409 (conflict), 500 (unexpected).

**Who may ask.** With `P` the port the server listens on, the allowed hosts are `127.0.0.1:P`,
`localhost:P` and `[::1]:P` (any case). This holds for every path, the UI's files included,
and is checked before the body is read; a refused request changes nothing.

- `Host` missing or not an allowed host: 403 `{"error": "host not allowed"}`.
- Method other than GET or HEAD with an `Origin` other than `http://<allowed host>` (`null`
  included): 403 `{"error": "cross-origin request refused"}`. Without `Origin` (curl, the git
  hooks) the request is accepted.
- No response carries `Access-Control-Allow-Origin`.

Permission presets (`perm`): `""` or `"settings"` (your settings), `"auto"`,
`"edits"`, `"tools"`, `"bypass"`. Models (`model`): empty for your settings, an alias
(`haiku`, `sonnet`, `opus`, `fable`) or a full id. Images: `[{"media_type":
"image/png|image/jpeg|image/gif|image/webp", "data": "<base64, ≤ 8 MB>"}]`, inline
answers only.

**Default model.** With an empty `model` ("Default (your settings)") an inline run is
given `--model <the model your Claude Code settings select>` explicitly: `ANTHROPIC_MODEL`,
else the `model` of the settings files by precedence (managed > `<cwd>/.claude/settings.local.json`
> `<cwd>/.claude/settings.json` > `~/.claude/settings.local.json` > `~/.claude/settings.json`).
Reason: `claude --resume` without `--model` keeps the model the session last used. When no
settings file names a model, no `--model` is passed. `run.model_requested` stays `null`
(= default); `argv` shows the model passed. Terminal launches pass no model.

### Shared shapes

**ForkInfo** (a thread / fork, or the app's record of a session it started):

```json
{"id": "<session id>", "root": false, "source": "<parent session id>", "path": "<transcript path>",
 "cwd": "<dir>", "line": 74, "uuid": "<message id at the cut>", "role": "assistant|user",
 "selection": "<highlighted text>", "offset": 565, "question": "<question>",
 "model": "haiku|null", "perm": "", "created": 1796044427.02, "createdBy": "app|detected|provider",
 "lean": {"pre_tokens": 121179, "predicted_tokens": 55948, "model": "claude-sonnet-5-5", "summarizer": "cc_headless_v1", "cost_usd": 0.13} | null}
```

**Merges** (`docs/features/merge-back.md`), on every Session row, Node and `GET /api/thread`:
`{"pending": <pending merges into this session>, "merged_into": "<parent id>" | null (this session's
latest merge, as a thread, was used), "merged_at": <epoch> | null}`.

**Permissions** (`docs/features/permission-approval.md`), on every Session row, Node, `GET /api/session` and
`GET /api/thread` (top level), always present: `{"pending": n, "timed_out": n, "denied": n}`. `pending`: tool
calls of the session waiting for an answer now; `timed_out` and `denied` (by the user): those of its latest
prompted app run.

**Request** (`docs/features/permission-approval.md`): `{"request_id","session_id","session_title","run_id","cwd": <of the run>,"tool_name","tool_use_id",
"input": {…},"suggested_prefix": <Bash: the prefix the UI offers for an "Always" rule>|null (always null for other tools; the
rules are in `docs/features/review-fixes.md` §4),"summary": <one line, ≤ 200 characters>,"status": "pending|allowed|denied|timed_out|cancelled",
"decided_by": "user|rule|timeout"|null,"rule_id"|null,"message"|null,"timeout_s","created_at","expires_at",
"answered_at"|null}` (times epoch s). **Rule**: `{"rule_id","scope": "session|project","session_id"|null,
"directory"|null,"tool_name","prefix"|null,"created_from_request_id"|null,"created_at"}`.

**What a rule allows.** The scope must match (`session`: the same session; `project`: the run's cwd equals `directory`,
subdirectories not included) and so must `tool_name`. With a `prefix`: the trimmed command equals it or starts with it plus a
space, and contains none of `;` `&` `|` `` ` `` `$` `(` `)` `<` `>` or a line break. Without one: every call of the tool, except
that a `file_path` or `notebook_path` in the input must be inside the run's cwd (`..` and symlinks resolved). No other key is
checked, so a rule on Grep (`path`) or on Bash without a prefix is not limited to the directory. `always` on a file outside the cwd
allows that request and creates the rule, but the next call outside is asked again.

**Outcome** (`docs/features/outcome-labels.md`), on every Session row, Node, `GET /api/session` and
`GET /api/thread` (top level): `"label": {"value": "adopted"|"dead_end", "note": <string|null>,
"set_by": "user"|"auto", "set_at": <epoch>} | null` (the latest event; `null` when there is none or it is
`open`), `"outcome": "open"|"adopted"|"dead_end"` (own label, else `dead_end` when any ancestor's own label
is `dead_end`, else `open`) and `"outcome_inherited": <bool>`. Session rows and Nodes also carry
`"thread_outcomes": {"open": n, "adopted": n, "dead_end": n}` over the direct children (fork rows) by
effective outcome. Chips (`forks` arrays) carry `"outcome"` only.

Sessions started from the app: `{"id", "root": true, "source": null, "line": -1, "selection": "",
"question", "model", "perm", "created", "path", "cwd"}`. External sessions with remembered
choices: `{"root": true, "external": true, "model", "perm", ...}`.

**Chip** = ForkInfo plus `{"line": <current line of the anchored message in the host
transcript, null if that message no longer exists>, "anchorLine": <line when anchored>,
"n": <chip number, 1-based, per anchored message, oldest first>, "running": bool,
"orphan": bool}`.

**Message**: `{"line": <0-based physical line in the transcript file>, "uuid", "role":
"user|assistant|tool", "model": "<model>|null", "ts": "<ISO time>", "inherited": bool,
"blocks": [Block]}` where Block is one of `{"type":"text","text"}`,
`{"type":"tool_use","name","summary"}`, `{"type":"tool_result","text" (≤ 600 chars),"isError"}`,
`{"type":"thinking","text" (≤ 600)}`, `{"type":"image","src": "/api/attachment/<sha256>" or
"/api/file?path=..."}`. `<system-reminder>` blocks are removed.

### GET endpoints

| Endpoint | Response |
|---|---|
| `GET /api/sessions` | `[Session]` sorted by `effective_last_interacted_at` descending, ties by `mtime` descending, sessions with nothing known (`null`) last (see "Last interacted" below). Session: `{"id","path","project","cwd","title","titleSource": "custom|fork_question|ai|provider_summary|first_prompt","firstPrompt","mtime": <epoch s of the last main-thread transcript line of any kind, including non-message lines such as system events, attachment/context and meta lines (so it can be later than `last_interacted_at`); the file mtime when there is none>,"size","messageCount","ownMessageCount","fork": ForkInfo|null,"depth": 0..n,"rootSessionId","origin": "external|fork|app_new","transcriptStatus": "ok|missing|error|pending","running","openInCli","last_interacted_at","effective_last_interacted_at","usage": Usage,"merges": Merges,"permissions": Permissions,"commit_count": <commits linked to the session>,"label","outcome","outcome_inherited","thread_outcomes"}` (Outcome, above). Usage (`docs/features/context-usage.md`): `{"context_tokens": <input + cache read + cache write tokens of the last main-thread reply that carried usage>|null,"context_window": <tokens the model accepts, from Claude Code's model table (the installed binary, parsed and cached in `app_setting.cc_model_table`; a built-in snapshot without one) unless the `context_windows` setting overrides it>|null,"context_window_source": "setting|Claude Code <version>|Claude Code <version> (built-in table)|setting (default)|default"|null,"context_pct": <round(100 · tokens / window)>|null,"context_model","context_at": <epoch s>,"compactions": <compact_boundary lines in the transcript, prefix included>,"responses","input_tokens","output_tokens","cache_read_tokens","cache_write_tokens" (the session's own main-thread replies; a fork's copied prefix and subagents excluded),"reported_cost_usd": <Claude Code's last cumulative cost figure>|null}`. Only sessions with a title (or first prompt) and at least one message. Titles are capped at 160 characters (ending in `…`), `firstPrompt` at 300. A session whose prompts are only slash commands is titled by its first command and arguments (e.g. `/review PR 42`, `titleSource: "first_prompt"`). Fork titles are prefixed with `↳ ` per depth level. A response (several transcript lines) counts as one message; `ownMessageCount` excludes a fork's copied prefix. |
| `GET /api/session?path=<transcript path>` or `?id=<session id>` | `{"id","path","meta": {"cwd","sessionId","gitBranch","title"},"messages": [Message],"running","error": "<text>|null","openInCli","lastRunStatus","deniedCount","deniedSample","permissions": Permissions,"transcriptStatus","forks": [Chip],"usage": Usage,"commit_count","commits": [{"short_sha","subject"}]}` (`meta` also carries `commit_count`). `deniedCount` = tool results of the latest prompted app run that are permission denials (`requires approval`, `was blocked. For security`, `haven't granted it yet`, `Claude requested permissions`: calls Claude Code denied without asking the app; a deny or timeout in the app is in `permissions` instead), `deniedSample` the first one (≤ 200 chars) or null; the UI shows them as a warning under the composer once the run has ended. New lines of the transcript are ingested before answering. 400 for a path outside the Claude projects dir, 404 for an unknown id. |
| `GET /api/thread?id=<session id>` | `{"fork": ForkInfo,"messages": [Message] (for a fork: only the messages after the cut),"forks": [Chip] (threads anchored inside this thread),"crumbs": [{"id","title"}] root first,"running","error","openInCli","lastRunStatus","deniedCount","deniedSample","permissions": Permissions,"usage": Usage,"merges": Merges,"label","outcome","outcome_inherited"}` (the last three as in `GET /api/session`; Outcome above). 404 `{"error":"unknown fork"}`. |
| `GET /api/tree?id=<any session id in the family>` | `{"root_id","id": <the id asked for>,"nodes": [Node]}`: the whole fork family of that session (root and every fork, forks of forks, to any depth), each session exactly once, depth-first from the root (the root is `nodes[0]`), siblings ordered by `effective_last_interacted_at` descending (ties: last message time, then id). Node: `{"id","parent_id": null for the root,"title" (no `↳ ` prefix),"last_interacted_at","effective_last_interacted_at" (as in `/api/sessions`),"last_model": <model of the last assistant reply>|null,"selection": <the anchored passage of a fork, whitespace-collapsed, ≤ 280 chars>|null for the root,"last_message_preview": <last prompt or reply text (markdown source, whitespace collapsed), ≤ 280 chars, a thread's quoting preamble removed>|null,"last_message_role": "user|assistant"|null,"message_count","own_message_count" (as in `/api/sessions`),"running": bool,"last_run_status": <run status of the latest app run>|null,"last_run_failed": bool (latest run `failed`/`lost`/`killed`/`launch_failed` and none active),"cut_line": <the fork's cut line in its parent>|null,"depth","children": [ids in display order],"last_message_at","usage": Usage (as in `/api/sessions`),"merges": Merges,"permissions": Permissions,"commit_count","commits": [{"short_sha","subject"}] (newest first, ≤ 20; the chip's hover),"label","outcome","outcome_inherited","thread_outcomes"}`. Transcripts of running nodes, and of nodes not ingested yet (a fork just created), are read before answering. 400 without `id`; 404 for an unknown session. Feature spec: `docs/features/tree-view.md`. |
| `GET /api/file?path=<image path>` | image bytes; only images under the Claude scratch dirs (`/private/tmp/claude-<uid>`) or the Claude dir; 404 otherwise |
| `GET /api/attachment/<sha256>` | the stored bytes with their media type (images pasted in the app or found in transcripts); 404 if unknown |
| `GET /api/search?q=<words>&limit=50[&family=<session id>][&sort=rank\|oldest\|newest][&kinds=prompt,reply][&log=0]` | `[{"session_id","uuid","line","role","ts","kind": "prompt|reply|thinking|tool_output","snippet": "…[hit]…","matched","words","all","title","project","asked","asked_line","search_id"}]`; each message once (not once per fork copy, subagents excluded). `family` keeps only hits in that session's fork family (its root and every fork below), which the tree view's find box uses; 400 when it is not a session id or the sort is unknown. Words are stemmed, stop words dropped, a trailing `*` makes a prefix search; hits are tiered by how many words they hold (`matched` of `words`, a reply counting its prompt's words), full matches first, the sort inside a tier; `kinds` keeps only those kinds; `asked` is the prompt a reply answered. The search is recorded in `search_event` (`search_id` on each hit) unless `log=0`; `docs/features/search-recall.md`. Indexed: typed prompts, slash commands with their arguments, replies, thinking; tool output only while the setting `index_tool_output` is true. `<system-reminder>` text is never indexed or shown (an unclosed tag hides the rest of that text). |
| `GET /api/health[?full=1]` | `{"ok": bool,"db_path","integrity": "ok","integrity_mode": "quick_check|integrity_check","journal_mode": "wal","foreign_key_violations": 0,"fts": {"search_fts": "ok","history_fts": "ok"},"dangling_parents","branch_points","duplicate_entries","orphan_anchors": [{"anchor_id","session_id","entry_native_id","seq","selection"}],"orphan_forks": [{"session_id","parent_session_id","cut_native_id","cut_seq","created_by"}],"files": {"ok": n, "missing": n, ...},"file_errors","counts": {...},"runs": {"<status>": n},"instances": [{"instance_id","pid","entrypoint","port","started_at","heartbeat_at","alive"}],"last_scan","last_backup","legacy_import","recovery","migrations","instance_id","scheduler_error","startup"}`. `ok` = integrity ok, no FK violations, both FTS checks ok, no duplicate entries. Also `"commits": {"commits","links","edits_checked","edits_unshipped","queue_pending"}` (`docs/features/commit-link.md`) and `"providers": {"loaded": [keys], "errors": [{"module","error"}]}` (`docs/features/provider-interface.md`). |
| `GET /api/commits?session=<session id>` | `{"commits": [Commit + {"method": "agent_commit\|content\|files","matched_files","matched_edits","edits": {"total","survived","lost"}}]}` newest first; `edits` counts the session's edit calls whose `edit_outcome` points at that commit. Commit = `{"sha","short_sha","branch","subject","committed_at","discovered_via": "bash_output\|hook\|scan","repo": {"slug","common_dir"},"files": [path…]}` plus `commit_id`, `body`, `author_name`, `author_email`, `authored_at`, `parents`, `enriched`, `discovered_at`, `file_changes: [{"path","change","old_path","additions","deletions"}]`. 404 unknown session. Feature spec: `docs/features/commit-link.md`. |
| `GET /api/commits?sha=<sha or prefix ≥ 7>` | `{"commit": Commit,"sessions": [{"session_id","title","method","matched_edits","matched_files"}]}`. 400 not 7-40 hex; 404 no match; 409 `{"error","candidates": [shas]}` when the prefix matches several commits (one sha known in several clones is not ambiguous). |
| `GET /api/commits?unshipped=<session id>` | `{"edits": [{"tool_call_id","tool","file_path","called_at"}]}`: the session's Edit / Write / MultiEdit / NotebookEdit calls whose outcome has no commit yet. 404 unknown session. |
| `GET /api/label?id=<session id>` | `{"id","label","outcome","outcome_inherited","inherited_from": <nearest dead-end ancestor>\|null,"history": [{"event_id","label","note","set_by","reason","merge_id","set_at"}] newest first}`. 400 `id is required`, 404 `unknown session`. |
| `GET /api/merges?id=<session id>` | `{"id","pending": [Merge],"used": [Merge],"dismissed": [Merge]}`: merges **into** that session (as parent), each list newest first; `Merge` = `{"merge_id","thread_id","thread_title","parent_id","mode": "verbatim\|summary","status","text","words","created_at","used_at","dismissed_at","used_prompt_id","summarizer","model","cost_usd"}` (times epoch s). Failed and summarising rows are not listed. 404 unknown session. |
| `GET /api/permissions` | `{"pending": [Request]}`: every tool call waiting for an answer, oldest first. Feature spec: `docs/features/permission-approval.md`. |
| `GET /api/permissions?session=<session id>` | `{"id","pending": [Request] oldest first,"history": [Request] (not pending, newest first, ≤ 100)}`. 400 malformed id, 404 unknown session. |
| `GET /api/permission/rules[?session=<session id>]` | `{"rules": [Rule]}` newest first; with `session` the rules that apply to it (its own, and the project rules of its cwd). 404 unknown session. |
| `GET /api/inbox` | `{"count","counts": {"approval","failed","denied","merge","finished","unshipped"},"items": [Item]}`: what needs the user, at most 200 items; the counts are of all. `unshipped` counts only edits to files inside a git work tree (the file's directory or one above it contains `.git`); `GET /api/commits?unshipped=` lists the others too. `Item` = `{"kind","session_id","root_id","parent_id"\|null,"title","project","at": <epoch s>,"count","detail","dismissable","files": [paths]}`. Feature spec: `docs/features/attention-inbox.md`. |
| `GET /api/costs?id=<session id>` | `{"session_id","by_model": [{"model","responses","input_tokens","output_tokens","cache_write_tokens","cache_read_tokens","list_cost_usd"}],"cumulative_cost_usd","inherited_cost_usd","own_cost_usd","app_runs_cost_usd"}`. `app_runs_cost_usd` = what the app's runs added: Claude Code reports a session's cumulative cost on `--resume`, so each run counts its increase over the previous run's figure (the first run over the last `cost-state` line before it in the transcript; a lower figure counts whole). `null` when no run reported a cost. |
| `GET /api/runs?session_id=<id>` or `?run_id=<n>` | `[Run]` newest first: every column of the `run` table (`run_id, run_uuid, status, mode, launch_target, model_requested, permission_preset, executable, shell_command, stdin_format, stdin_payload, output_format, owner_instance_id, pid, started_at, ended_at, exit_code, signal, stdout, stderr, stdout_path, stderr_path, transcript_start_offset, transcript_end_offset, reported_native_session_id, reported_model, reported_cli_version, result_status, result_is_error, result_cost_usd, result_duration_ms, result_duration_api_ms, result_num_turns, ...`) plus `"argv": [...]` and `"entries": [{"entry_id","native_id","role","timestamp"}]` (the transcript entries the run produced). |
| `GET /api/settings` | `{"<key>": <value>}` (e.g. `default_model`, `default_preset`, `legacy_import_done`, `last_scan`, `last_backup`, `inbox_started`: when the inbox was first used, an ISO time, not settable, `cc_model_table`: Claude Code's model table as last read from the installed binary, `{"path","size","mtime_ns","version","models": {"<model id>": {"window",…}},"read_at"}`) |
| `GET /api/directories` | known working directories that still exist |
| `GET /` | the UI |

### POST endpoints

| Endpoint | Body | Response |
|---|---|---|
| `POST /api/fork` | `{"path": "<parent transcript>" or "session_id", "line": <message line>, "uuid": "<message uuid at that line>" (recommended), "selection", "offset", "question", "role", "launch": "inline|warp|terminal|none", "model", "perm", "images", "lean": <bool>, "focus": "<keep-in-detail hint>"}` | `{"id","path","command","cwd","prompt","launched": "inline|warp|terminal|null","run_id"}`, plus `"lean": {"pre_tokens","predicted_tokens","summarizer","model","cost_usd","duration_ms","tail_lines"}` for a lean fork (`docs/features/lean-fork.md`: the history up to the cut summarised by one headless call, the transcript written as after a compaction). 400 missing question/line or bad input, a lean request below the offer threshold ("too small for a lean fork"), or a failed summariser ("summarising failed: …", nothing written); 404 parent or line not found; **409** when `uuid` is not the message at `line`. |
| `GET /api/fork/estimate?id=<parent>&line=<cut>` | `{"inherits": <context at the last reply at or before the cut>,"floor": <first reply's context less the first prompt>,"first_reply_context","summary_allowance","lean_start": floor + allowance,"offer_lean": inherits ≥ 2 × lean_start,"default_lean": inherits ≥ 5 × lean_start,"parent_compactions","summarizer","summarizer_label","summary_model"}`; 404 unknown session. |
| `POST /api/new` | `{"cwd","prompt","model","launch": "inline|warp|terminal","perm","images"}` | `{"id","path","cwd","launched","command","run_id"}`; 400 if `cwd` is not a directory. The session shows in `/api/sessions` once Claude Code wrote its first message. Accepts `"provider"` (a registered key; default: the default provider; 400 `unknown provider`); the answer carries `"provider"` (`docs/features/provider-interface.md`). |
| `POST /api/continue` | `{"path" or "id","question","model","perm","images"}` | `{"ok": true,"id","run_id","merged": [merge ids]}`; every pending merge into the session is sent ahead of the question (oldest first) and becomes `used`; `merged` is `[]` when none. **409** while a run for that session is active (nothing consumed) |
| `POST /api/thread/ask` | `{"id","question","model","perm","images"}` | same; 404 unknown session; **409** while a run is active |
| `POST /api/merge` | `{"id": "<thread session id>","mode": "verbatim\|summary"}` (default `verbatim`) | `{"merge_id","thread_id","parent_id","mode","status": "pending","text","words","summarizer","model","cost_usd","replaced_merge_id"}` (`docs/features/merge-back.md`: the thread's last own reply, or a summary through the lean-fork summariser registry, queued for the parent's next prompt; a pending merge of the same thread is replaced). 404 unknown session; 400 `not a thread: it has no parent`, `the thread is still running`, `nothing to merge yet`, `summarising failed: …` (the row stays `failed`), unknown mode. |
| `POST /api/merge/dismiss` | `{"merge_id"}` | `{"ok": true,"merge_id","status": "dismissed"}`; 404 unknown; 400 `merge is <status>` when not pending. |
| `POST /api/label` | `{"id": "<session id>","label": "adopted\|dead_end\|open","note": <string ≤ 500 after stripping, optional>}` | `{"ok": true,"id","label","outcome","outcome_inherited","previous": <outcome before>,"event_id","dismissed_merges": [merge ids]}` (`docs/features/outcome-labels.md`: one `session_label_event`, `set_by` `user`; `dead_end` dismisses the session's pending merges as a thread in the same transaction; the note is dropped with `open`). 400 `id is required` (missing / not a UUID), 404 `unknown session`, 400 `label must be one of adopted, dead_end, open`, 400 `note must be a string of at most 500 characters`; nothing written on an error. |
| `POST /api/permission/answer` | `{"request_id","decision": "allow\|deny\|always","message"? (deny),"scope"?: "session\|project" (always; default `session`),"prefix"? (always, Bash)}` | `{"ok": true,"request": Request,"rule": Rule\|null,"also_allowed": [request ids the new rule allowed]}`. 404 unknown request; 409 `request is <status>` when it is not pending; 400 unknown decision or scope, an empty prefix, `prefix applies to Bash only`, `prefix does not match this command` (the rule would not cover the request itself; the request stays pending). |
| `POST /api/permission/rule/delete` | `{"rule_id"}` | `{"ok": true,"rule_id"}`; 404 unknown. |
| `POST /api/inbox/dismiss` | `{"session_id","kind": "failed\|denied\|finished\|unshipped"}` or `{"all": true}` | `{"ok": true,"count": <items left in the inbox>}`; 400 `kind cannot be dismissed` for `approval` and `merge`, 400 other kinds or a malformed id, 404 unknown session (`docs/features/attention-inbox.md`). |
| `POST /api/thread/open` | `{"id","launch": "warp|terminal"}` | `{"launched": "warp|terminal|null","command","run_id"}` (opens a terminal running `claude --resume <id>` in the session's directory) |
| `GET /api/providers` | `[{"key","label","vendor","capabilities": [...], "default": bool, "installed": bool}]` in registry order (`docs/features/provider-interface.md`). |
| `POST /api/search/pick` `{search_id, session_id, uuid?, rank?}` | `{"ok": true|false}`: records which hit of a recorded search was opened (`search_event.picked_*`); 400 without `search_id` or `session_id`, `ok: false` for an unknown search. |
| `POST /api/view` | `{"id": "<session id>", "kind": "main\|thread"}` (`kind` defaults to `main` when absent) | `{"ok": true,"id","kind","viewed_at","last_prompt_at","last_run_at","last_view_at","last_interacted_at","effective_last_interacted_at"}` (epoch seconds; the last five are the session's values after the view). Appends a `view_event` row for the record; since migration 0004 a view does not change `last_interacted_at` or the order. 400 when `id` is missing or `kind` is anything else (including `""` and `null`); 404 for an unknown session. The UI calls it whenever a session is opened on the main screen (`main`: sidebar item, sidebar breadcrumb, sidebar BACK, a new session) or a thread is opened in the thread panel (`thread`: chip, nested chip, inline mark, thread BACK, a new fork), and when the run of an open session ends while the page is visible and focused, else when the user comes back to the page (not while the tree covers the main screen). `GET /api/session` and `GET /api/thread` do **not** record views (the UI polls them while a run is going). |
| `POST /api/ingest` | `{}` | `{"ok": true,"stats": {...}}` — a full scan now (also drains the hook queue; the commit scan itself runs in the 60 s sweep) |
| `POST /api/commits` | `{"sha","common_dir" and/or "toplevel","branch"?,"hook"?,"time"?}` (what the git hook sends) | `{"commit": Commit,"linked": <sessions linked to it>,"queued": false}`: recorded (`hook` unless already known), enriched, linked; idempotent. 400 no / non-hex sha or no directory; 404 a directory that is neither a known repository nor on disk; `queued: true` when enrichment or linking failed (the row is recorded; the next sweep retries). |
| `POST /api/commits/scan` | `{}` | `{"repos","scanned","new_commits","linked"}`: drains the hook queue, then `git log --all` on every repository on disk now. |
| `POST /api/backup` | `{}` | `{"ok": true,"at","backup","export","bytes","seconds"}` |
| `POST /api/settings` | any of `default_model`, `default_preset`, `default_launch`, `ui_defaults_migrated`, `index_tool_output`, `context_windows`, `lean_summarizer` (a key of the summariser registry, or null for the default `cc_headless_v1`), `lean_summary_model` (a model name, or null for `sonnet`), `permission_prompts` (`true` / `false`, default `true`: ask in the app), `permission_timeout_s` (integer 1 to 3600, default 300), `inbox_notify` (`true` / `false`, default `false`) | `{"ok": true}`; 400 for other keys. `context_windows` is `{"<model name or substring>": <tokens>, "default": <tokens>}` (exact name first, then substring, then Claude Code's model table, then `default`, then 200k) or `null` for Claude Code's table alone; 400 unless every value is a positive integer. Setting `index_tool_output` also returns `"search_maintenance": {...}`: turning it on indexes the tool output already ingested (backfill), turning it off removes it from the index. |

### Last interacted (ordering of the session list)

Feature spec: `docs/features/last-interacted-ordering.md`. Both fields are epoch seconds,
`null` only when nothing is known.

- `last_interacted_at` = the time of the last prompt, the latest of
  1. the session's last own main-thread prompt: entries with `thread_key = ''` and role
     `human` or `command` (assistant replies, tool results, system events,
     attachment/context lines, meta lines and subagent transcripts do not count); for a
     fork only entries with `seq >= fork.inherited_until_seq` (the copied prefix does not
     count);
  2. the `started_at` of the app's latest run on it that carried a prompt
     (`run.prompt_id IS NOT NULL`: fork, follow-up, continue, new session; not "open in
     terminal"), any status. The end of a run does not count.
  Views (`POST /api/view`, `view_event`) are recorded and reported as `last_view_at` but do
  **not** count (migration `0004.prompt-ordering`; before it, views and any message did).
- `effective_last_interacted_at` = max of the session's own value and that of every
  descendant along `fork.parent_session_id`, to any depth.

SQL: views `v_session_interaction` (`session_id, last_prompt_at, last_run_at, last_view_at,
last_interacted_at`, ISO strings) and `v_session_effective` (`session_id, last_interacted_at,
effective_last_interacted_at`; a recursive CTE over `fork`). Table `view_event (view_id,
session_id, kind 'main'|'thread', viewed_at, instance_id)`; it is an app table (in
`v_app_tables`), so it is in the JSON export and restored by recovery. Nothing is cached: a run
row or a newly ingested prompt line changes the values on the next query, so a session
prompted in a terminal moves up after the next scan (`POST /api/ingest`, the 60 s sweep,
or opening it).

UI: every sidebar level (roots, a session's threads, flat search results) is ordered by
`effective_last_interacted_at` descending, ties by `mtime`. Each item carries
`data-id`, `data-last-interacted-at` and `data-effective-last-interacted-at` (epoch seconds,
empty when unknown) and a hover tooltip (`title`) `last interacted: <local time>` /
`effective (incl. threads): <local time>`. The secondary line shows the effective time and, when
a descendant is newer, `(own <time>)`. The list is reloaded after a run is started (fork,
follow-up, continue, new session), when a watched run ends, and when the window regains focus;
opening a session or a thread does not change the order.

Working directories of a run: every inline or terminal launch of an existing session (continue,
follow-up, fork, open in terminal) passes `--add-dir <dir>` for each directory the session has
already worked in besides its cwd (`actions.session_dirs`): the cwd of its entries and the targets
of `cd` in its Bash commands (absolute or `~` paths that exist; at most 8). Without this, reads and
commands in a directory the session used earlier would need approval again or be denied ("was blocked.
For security, ..."). The directories are visible in the run's `argv` (`GET /api/runs`). A new session has no history and gets none.

Permission prompts (`docs/features/permission-approval.md`): an inline Claude Code run whose preset is not `bypass` gets
`--mcp-config <json> --permission-prompt-tool mcp__forks_permissions__approve` in its `argv` while
`permission_prompts` is true. `claude` starts `python -m forks.providers.claude_code.permission_shim` from it, which writes each
tool call that needs approval to `permission_request` and waits there for the answer (`permission_rule`: the
"Always" rules). Both tables are app tables (exported and restored).

Shutdown: a clean stop (window closed, SIGTERM, Ctrl-C, `atexit`) terminates every run the
instance owns, SIGTERM then after 3 s SIGKILL to the child's process group (`claude -p` and the
MCP servers it started), records them `killed` (signal 15) and marks the instance stopped. The
app has no other background processes: its scan, heartbeat and run watchers are daemon threads of
the one Python process (plus, in window mode, the WebKit processes macOS runs for the window,
which end with it). After a `kill -9` of the app nothing can run: a `claude -p` child then finishes
its reply on its own and exits; the next instance adopts its row (`orphaned` → `succeeded`/`lost`).

Run statuses (table `run`, `GET /api/runs`): `starting`, `running`, `orphaned` (the app
instance that started it died; another instance watches it), `succeeded`, `failed`,
`killed`, `lost` (ended while unobserved; exit code unknown), `launched` (handed to a
terminal), `launch_failed`.

---

## 3. Command line

`.venv/bin/python -m forks <command>` (honours the environment variables above):

| Command | Does | Output / exit |
|---|---|---|
| `migrate` | recovery check + pending migrations | JSON |
| `ingest` (alias `rescan`) | full incremental scan, legacy import (once), fork detection | JSON with counts and seconds |
| `health [--full]` | as `GET /api/health` (`--full`: `PRAGMA integrity_check`) | JSON; exit 1 when not ok |
| `backup` | backup + export now | JSON |
| `search WORDS [--limit N] [--sort rank\|oldest\|newest] [--kinds K,K] [--family SESSION]` | as `GET /api/search` (not recorded) | JSON |
| `providers` | as `GET /api/providers`; exit 1 when a provider module failed to load (`docs/features/provider-interface.md`) | JSON |
| `export PATH` | write the app-rows export to PATH | prints PATH |
| `purge [--yes]` | list (or with `--yes` delete) archived rows of deleted transcripts that no thread, anchor, prompt or run refers to | JSON |
| `paths` | print the directories and database in use | JSON |
| `commits scan` | as `POST /api/commits/scan` | JSON |
| `commits link` | method 1 over every stored Bash call (backfill), enrichment, attribution and edit outcomes over everything; idempotent | JSON counts |
| `commits list SESSION` | the session's commits: `{"session_id","commits": [{"sha","short_sha","branch","subject","committed_at","method","discovered_via","edits","files"}]}` | JSON; exit 1 unknown session |
| `commits show SHA` | as `GET /api/commits?sha=` | JSON; exit 1 when unknown or ambiguous |
| `hook install` / `uninstall` / `status` | the global post-commit / post-rewrite hooks (`git config --global core.hooksPath`; honours `GIT_CONFIG_GLOBAL`) | JSON `{"installed","hooks_path_set","core_hooks_path","hooks_dir","previous","queue","ok"}` (`uninstall` adds `restored`) |

Tests: `.venv/bin/python -m pytest tests`.

---

## 4. Backup and recovery behaviour

- Backup: at start when the newest `backups/forks-*.db` is older than 24 h, then
  checked hourly and taken daily while the app runs; also on demand (`backup`, `POST
  /api/backup`). Each backup writes `backups/forks-YYYYMMDD.db` (a compacted copy;
  same day overwrites) and `export/app-YYYYMMDD.json`; the 7 newest of each are kept.
- Recovery at start: if `forks.db` fails `PRAGMA quick_check` (or is not a database) it
  is renamed `forks.db.corrupt-<YYYYmmddTHHMMSS>` (with its `-wal`/`-shm`). If the
  database is then missing, the newest backup that passes `quick_check` is copied in
  place. Without a backup a new database is built under `forks.db.rebuild` and filled
  from the newest **readable** export (app rows): exports are tried newest first, and
  an unreadable or invalid one is skipped with a warning on stderr (`recovery: skipping
  unusable export …`) and listed in `recovery.export_restore.skipped`. Only when no
  export is usable are the legacy `forks.json`/`forks.json.migrated` and `prompts/`
  imported. The rebuilt file is renamed to `forks.db` only when complete, so a crash
  during recovery leaves no half-built database (the next start recovers again). A full
  scan follows in every case. The app always starts; `forks migrate` behaves the same.
  What happened is in `GET /api/health` → `recovery` / `startup`.
- `PRAGMA user_version` is the number of the latest applied migration (currently 13:
  `0001.baseline`, `0002.command-titles`, `0003.last-interacted`, `0004.prompt-ordering`,
  `0005.machine-identity`, `0006.context-usage`, `0007.lean-fork`, `0008.merge-back`,
  `0009.commit-link`, `0010.outcome-labels`, `0011.search-recall`, `0012.permission-approval`,
  `0013.attention-inbox`).

---

## 5. Acceptance checklist (03-design-final.md §11.6) and how to exercise it

Notation: `DB` = the database path (`.venv/bin/python -m forks paths` prints it);
`B` = the base URL; "fixture env" = a copy of `tests/fixtures/claude` with
`CLAUDE_FORKS_HOME`, `CLAUDE_FORKS_CLAUDE_DIR`, `CLAUDE_FORKS_LEGACY_DIR` set, e.g.

```sh
T=$(mktemp -d); cp -R tests/fixtures/claude $T/claude; mkdir $T/legacy
export CLAUDE_FORKS_HOME=$T/home CLAUDE_FORKS_CLAUDE_DIR=$T/claude CLAUDE_FORKS_LEGACY_DIR=$T/legacy
.venv/bin/python server.py --port 8790 &      # B=http://127.0.0.1:8790
```

(The fixture sessions' working directory `/tmp/forks-fixture-proj` does not exist, so
runs on them fail by design; use the fixture env for items 10–12.) To make runs slow
or failing without spending tokens, `tests/bin/claude` is a fake CLI: put
`tests/bin` first on `PATH` and set `FAKE_CLAUDE_SLEEP=<seconds>`,
`FAKE_CLAUDE_EXIT=<code>` or `FAKE_CLAUDE_COST=<usd>` in the app's environment.

| # | Item | How to exercise |
|---|---|---|
| 1 | Location | start the app with no overrides; `ls "$HOME/Library/Application Support/claude-session-forks/forks.db"`; `sqlite3 "$DB" "PRAGMA journal_mode"` → `wal`; `git ls-files '*.db'` → empty; `grep -E '^\*\.db' .gitignore` lists `*.db`, `*.db-wal`, `*.db-shm`. With `CLAUDE_FORKS_DB=/some/file.db` the database is created there instead. |
| 2 | Integrity | `sqlite3 "$DB" "PRAGMA integrity_check"` → `ok`; `sqlite3 "$DB" "PRAGMA trusted_schema=ON; INSERT INTO search_fts(search_fts, rank) VALUES('integrity-check', 1)"` and the same with `history_fts` exit 0; `curl -s $B/api/health` → `"fts": {"search_fts": "ok", "history_fts": "ok"}`, `"ok": true` (or `python -m forks health --full`). |
| 3 | Session list | `curl -s $B/api/sessions` → one entry per `~/.claude/projects/*/*.jsonl` with a title or prompt; forks have `depth ≥ 1`, nested forks deeper (e.g. `8c2944df…` depth 3); root sessions with an AI title show it (`titleSource: "ai"`). |
| 4 | Legacy migration | after the first start: `ls forks.json.migrated prompts/` (and no `forks.json`); `curl -s "$B/api/session?id=70eaa110-bc58-421a-9c55-bee6aff25f17"` → `forks` has the threads with `[(line, n)]` = `(74,1) (74,2) (380,1) (441,1) (441,2) (469,1)`; `curl -s "$B/api/thread?id=c0f7b233-f2dd-436f-8dbc-6854122f3ccd"` → `messages` start after the cut (first message is the thread's own prompt). All 11 legacy threads: `sqlite3 "$DB" "SELECT count(*) FROM fork WHERE created_by='app'"` ≥ 11. |
| 5 | Fork flow | `curl -s -X POST $B/api/fork -H 'Content-Type: application/json' -d '{"path":"<transcript>","line":<line>,"uuid":"<uuid>","selection":"…","question":"Reply with exactly: OK","model":"haiku"}'` → `{"id": …, "launched": "inline"}`; poll `GET /api/thread?id=<id>` → `running: true`, then a reply; `curl -s "$B/api/runs?session_id=<id>"` → `status: "succeeded"`, `exit_code: 0`, `result_cost_usd` set, `reported_native_session_id == <id>`, `entries` non-empty (or `sqlite3 "$DB" "SELECT * FROM v_run_entry WHERE run_id=<n>"`). Line/uuid pairs come from `GET /api/session` messages. |
| 6 | One run at a time | while item 5's thread is running: `POST /api/thread/ask {"id":"<id>","question":"x"}` → 409; after it finished → 200. |
| 7 | Owner crash | start a slow run (long prompt, or the fake CLI with `FAKE_CLAUDE_SLEEP=60`), `kill -9` the app process, start it again; `GET /api/runs?session_id=<id>` shows `running` until the dead instance's heartbeat is > 30 s old, then `orphaned` while the child lives, then `lost` (or `succeeded`); `GET /api/thread` shows the reply; a new `POST /api/thread/ask` is accepted. |
| 8 | Two instances | `.venv/bin/python server.py` and `./run.sh --browser` together; `GET /api/sessions` on both ports return the same list; `sqlite3 "$DB" "SELECT count(*) - count(DISTINCT session_id||thread_key||native_id) FROM entry"` → `0`; `GET /api/health` lists two `alive` instances. |
| 9 | Search | `curl -s "$B/api/search?q=<word from a thread answer>"` → the message once (not once per fork copy); no result text contains `system-reminder`. |
| 10 | Incremental tail (fixture env) | append half a JSON line to `$T/claude/projects/-tmp-forks-fixture-proj/11111111-1111-4111-8111-111111111111.jsonl` (`printf '{"type":"user","uuid":"x1","timestamp":"2026-11-02T00:00:00.000Z","message":{"role":"user","content":"hello tail"}' >> …`); `GET /api/session?id=11111111-…` → no error, no new message; complete it (`printf '}\n' >> …`) → the message appears (immediately on that request, or within one 2 s poll / 60 s sweep); append `{"type":"never-seen","a":1}` + newline → still no error (`GET /api/health` ok). |
| 11 | Archive (fixture env) | `rm $T/claude/projects/-tmp-forks-fixture-proj/22222222-2222-4222-8222-222222222222.jsonl`; `POST /api/ingest` (or wait 60 s); `GET /api/sessions` still lists `22222222-…` with `transcriptStatus: "missing"`; `GET /api/session?id=22222222-…` still renders its messages. |
| 12 | Rewrite (fixture env, with `CLAUDE_FORKS_LEGACY_DIR` pointing at a copy of `tests/fixtures/legacy`, which holds two threads on line 6 of session `11111111-…`) | `head -n 3` the parent transcript into itself (truncate below line 6); `POST /api/ingest`; `GET /api/health` → `orphan_anchors` / `orphan_forks` list those threads, `ok` stays true; append a new complete line → it appears in `GET /api/session`. |
| 13 | Backup | after start: `ls "$CLAUDE_FORKS_HOME"/backups/forks-*.db "$CLAUDE_FORKS_HOME"/export/app-*.json`; at most 7 `forks-*.db` (create older dummy `forks-2026010N.db` files and `POST /api/backup` to see pruning). |
| 14 | Recovery | stop the app; `echo garbage > "$DB"; rm -f "$DB-wal" "$DB-shm"`; start; `ls "$DB".corrupt-*`; `GET /api/health` → `recovery.state: "backup"` (or `"fresh"` with an export / legacy restore); the threads and chips of item 4 are back. Variant: move `backups/` away, write `{not json` to a newer `export/app-29991231.json`, garbage the DB, start → the app starts, `recovery.export_restore.export` is the older valid export, `skipped` lists the broken one, and threads created after the legacy import are back. |
| 15 | Usage | for a session: `sqlite3 "$DB" "SELECT sum(output_tokens) FROM model_response WHERE session_id='<id>' AND subagent_id IS NULL"` equals the sum of `message.usage.output_tokens` over the **last** line of each `message.id` in the main transcript file: `python3 -c "import json,sys; d={}; [d.__setitem__(o['message']['id'], o['message']['usage']['output_tokens']) for o in map(json.loads, open(sys.argv[1])) if o.get('type')=='assistant']; print(sum(d.values()))" <transcript>`. (Without `subagent_id IS NULL` the database sum also includes the session's subagent transcripts, which live in other files.) |
| 16 | Images | paste an image into a thread follow-up (or `POST /api/thread/ask` with `images`); after the reply the user message has an image block with `src: "/api/attachment/<sha256>"`; `curl -o /dev/null -w '%{http_code}' $B/api/attachment/<sha256>` → 200, also after deleting `/private/tmp/claude-<uid>/<enc>/<session>/images`. |
| 17 | Packages | `cat requirements.txt` pins `yoyo-migrations==9.0.0`, `PyYAML==6.0.4`, `psutil==7.2.2`, `pywebview==6.2.1`; `.venv/bin/pip check` → "No broken requirements found." |
