# Provider interface

Status: implemented (2026-12-11). Builds on the design's adapter boundary (`docs/data-model/03-design-final.md`
§4, §11.2, §12), the run machinery (`forks/runs.py`), forks (README "Navigating sessions"), lean forks
(`docs/features/lean-fork.md`) and the summariser registry (`forks/summarize.py`).

## Problem

The design promised one adapter per coding tool. In practice the app core imports the Claude Code
package directly in eleven modules (`forks/actions.py`, `server.py`, `forks/repo.py`, `forks/runs.py`,
`forks/legacy.py`, `forks/merge.py`, `forks/commits.py`, `forks/labels.py`, `forks/present.py`,
`forks/summarize.py`, `forks/__main__.py`): session ids are validated with its regex, transcripts are
located with its path helpers, runs are built with its argv builder, forks are made with its prefix
copier, and the literal `'claude_code'` is written into `session` rows. Adding Codex CLI (whose
sessions, CLI and fork semantics are all different) would mean editing every one of those places.
Nothing proves that a second tool could be plugged in at all.

## Feature

A **provider** is one object that gives the app everything it needs from one coding tool. The core
depends only on the provider interface and a registry that hands out providers; the Claude Code
provider is the first implementation. A second provider, written from this document alone, must make
the app list, open, search, run, continue and fork that tool's sessions without any change to the
core. A test double standing in for such a provider is the proof.

### Rules (normative)

1. **No core module imports a provider package.** Outside `forks/providers/<key>/` (and `tests/`),
   no module under `forks/`, nor `server.py` or `app.py`, imports from or names
   `forks.providers.claude_code` (or any other `forks.providers.<key>`); the registry module
   `forks/providers/__init__.py` is the only exception, and only to load the built-in provider.
2. **The registry is the only way to a provider.** A call site that works on an existing session
   asks `providers.for_session(conn, session_id)`; one that creates a session uses the provider
   named in the request, else `providers.default()`. The provider's `key` is what is stored in
   `session.provider`, `run.provider` and `source_file.provider`; no core module writes the literal
   `'claude_code'`.
3. **Discovery.** At startup (after migrations, before any ingest or request) the registry loads, in
   this order: the built-in providers (`claude_code`, then read-only `codex`); every `provider` row whose `adapter_module` names an
   importable module other than the built-in; every module named in the environment variable
   `CLAUDE_FORKS_PROVIDERS` (comma-separated module paths). A module provides the object
   `PROVIDER` (an instance of the interface). A module that fails to import, or whose `PROVIDER` is
   missing or whose `key` is already registered, is reported (log line, and `/api/health
   providers.errors`) and skipped; the app starts anyway.
4. **Self-install.** After loading, the registry calls each provider's `install(conn)`, which makes
   the rows the schema needs idempotently: its `provider` row (key, label, vendor, data_location,
   storage_format, has_ingester, has_runner, adapter_module), its `file_kind` rows, and one
   `permission_preset_args` row per permission preset it supports (`auto`, `bypass`, `edits`,
   `settings`, `tools`; a preset without a row is not offered for that provider and is a 400 on use).
   `install` runs on every start and must leave existing rows as they are.
5. **Capabilities gate features.** `capabilities` is a frozenset drawn from `headless` (runs through
   `build_argv`), `interactive` (terminal targets), `images` (image attachments in prompts),
   `prefix_fork` (`copy_prefix`), `lean_fork` (`write_lean`). A request that needs a capability the
   session's provider lacks is a 400 whose `error` names the provider and the capability (for
   example `provider fake cannot prefix_fork`). Nothing in the core assumes a capability.
6. **Session ids stay the app's.** Every session, whatever its provider, has a 36-character UUID
   `session_id`; the provider's own id is `session.native_session_id`. Validation of a session id
   is a core function (`forks.ids.is_session_id`), not a provider one.
7. **Core helpers are not provider code.** Git inspection, terminal launching, shell quoting and the
   fork opening prompt (`fork_quote_v1`) are provider-neutral and live in the core, so a provider
   never has to reimplement them; a provider may still override how a terminal is opened
   (`interactive_command`).
8. **Claude Code behaviour is unchanged.** Every existing test passes; argv, transcripts, forks,
   lean forks, summaries, runs and terminal commands for Claude Code are byte-for-byte what they
   were.
9. **A provider written from this document works.** The acceptance suite registers a second
   provider through `CLAUDE_FORKS_PROVIDERS` whose code sees nothing but this document and the
   public interface, and drives it through the HTTP API end to end.

### Interface (Python)

Module `forks.providers` (the registry):

| name | contract |
|---|---|
| `register(provider)` | adds `provider` under `provider.key`; `ValueError` when the key is taken by a different object (re-registering the same object is a no-op). |
| `get(key)` | the provider, or `KeyError`. |
| `keys()` | registered keys, built-in first, then in load order. |
| `default()` | the provider named by `app_setting` `default_provider`, else `claude_code`. |
| `for_session(conn, session_id)` | the provider of `session.provider` for that session; `LookupError` when the session is unknown, `KeyError` when its provider is not registered. |
| `load(conn)` | Rule 3 then Rule 4; returns `{"loaded": [keys], "errors": [{"module", "error"}]}`; safe to call twice. Called by `service.prepare_database()` (so the CLI and the server both see every provider) and again by `Service.start`. |
| `errors()` | the error list of the last `load`. |

Module `forks.providers.base` defines `class Provider` (a concrete base class with the attributes and
method signatures below; abstract methods raise `NotImplementedError`; a provider subclasses it or
duck-types it). All paths are absolute strings. `conn` is the app's SQLite connection (autocommit, row
factory `sqlite3.Row`).

Identity

| member | contract |
|---|---|
| `key` | `[a-z][a-z0-9_]*`, the `provider.provider_key`. |
| `label`, `vendor`, `data_location`, `storage_format` | the `provider` row's columns (`storage_format` in `jsonl`, `json`, `sqlite`, `markdown`, `other`). |
| `output_format` | the string stored in `run.output_format` for its headless runs (claude: `stream-json`). |
| `capabilities` | Rule 5. |
| `install(conn)` | Rule 4. |
| `executable()` | path of the tool's CLI; `FileNotFoundError` when it is not installed. |

Sessions and files

| member | contract |
|---|---|
| `register_session(conn, session_id, cwd)` | makes the `session` row (`provider = key`, `native_session_id` chosen by the provider, for claude equal to `session_id`) and any extension rows, for a session the app is about to start in `cwd`; idempotent. |
| `transcript_path(cwd, session_id)` | where the tool will write the main transcript of a new session started in `cwd`; the file need not exist. |
| `find_transcript(session_id)` | the main transcript of an existing session on disk, by scanning the tool's data, or `None`. |
| `session_file_path(conn, session_id)` | the main transcript's path, from `source_file` when ingested, else `find_transcript`; `None` when neither. |
| `is_transcript_path(path)` | `True` only for a path that is a main transcript of this provider inside its data directory (used to reject `path=` request parameters). |
| `servable_image(path)` | the media type (`image/png`, ...) when `path` is an image the tool left that the app may serve, else `None`. |

Ingest

| member | contract |
|---|---|
| `full_scan(conn)` | discover and ingest everything of this provider on this machine, incrementally (files already ingested are not re-read); returns a stats dict (any keys). |
| `ingest_session_file(conn, path)` | ingest one main transcript (new lines only when it grew, everything when it was rewritten); returns the `source_file.status` after the call (`ok`, `missing`, `error`, `pending`). |
| `tail_sessions(conn, session_ids)` | cheaply pick up new lines of these sessions' transcripts (called every 2 s while they run). |
| `maintain_search_docs(conn)` | re-derive this provider's `search_doc` rows after a setting change (`index_tool_output`); returns a dict. |

Runs

| member | contract |
|---|---|
| `check_model(model)` | the validated model string, `None` for `None`; `ValueError` for an unacceptable one. |
| `clean_images(images)` | request `images` (list of `{media_type, data}` base64) to the provider's image blocks; `[]` for `None`; `ValueError` for a bad one; `ValueError` when `images` is non-empty and `images` is not in `capabilities`. |
| `build_argv(mode, session_id, prompt, model, preset_argv, image_blocks, add_dirs=())` | `mode` in `new`, `resume`; returns `(argv, stdin_format, stdin_payload)`: the command to run headlessly in the session's cwd, and what to feed on stdin (`None, None` when nothing). The run's stdout goes to a file the app owns. |
| `permission_argv(session_id, adapter_env)` | optional (default `[]`: the provider cannot ask): the argv that makes a headless run ask the app before a tool call its preset does not cover. The provider's CLI must reach an adapter process of the provider's own, started with `adapter_env`, that calls `forks.permissions.active_run` and `decide(conn, run, tool_name, tool_input, tool_use_id)`, which returns `(allowed, deny message)`. Appended to `preset_argv` (`docs/features/permission-approval.md`). |
| `child_env(executable)` | the environment dict for the child process (base: `os.environ`). |
| `parse_output(path, max_bytes=None)` | reads the stdout file and returns the keys the `run` row stores when present: `reported_native_session_id`, `reported_cli_version`, `reported_model`, `result_status`, `result_is_error` (0/1), `result_cost_usd`, `result_duration_ms`, `result_duration_api_ms`, `result_num_turns`, and `result_text` (the final reply as text); missing keys absent. |
| `interactive_command(cwd, mode, session_id, model, preset_argv, add_dirs=(), prompt_file=None)` | one shell command line that opens the session interactively in a terminal (`cd` into `cwd` included); `interactive` capability. |
| `resume_command(cwd, session_id)` | the shortest shell command line to resume the session interactively (shown to the user). |

Forks

| member | contract |
|---|---|
| `copy_prefix(parent_path, cut_line, new_id)` | writes a new transcript under `new_id` holding the parent's history up to and including line `cut_line` (0-based line of the main transcript, as `entry.seq`); returns `{"path", "inherited_until_seq", "dropped_call_ids", "cwd", "cut_type"}`; `ValueError` when `cut_line` is out of range. `prefix_fork` capability. |
| `write_lean(parent_path, cut_line, new_id, summary_text, pre_tokens)` | the same, but the new transcript starts from `summary_text` instead of the copied history; same return keys. `lean_fork` capability. |

Models

| member | contract |
|---|---|
| `model_table(conn)` | `{model_name: {"context_window": int, ...}}` for the models the tool knows (may be empty). |
| `context_window(model, table)` | the window for `model` from `table`, or `None`. |
| `summarizer_key` | the `forks.summarize` registry key of the summariser this provider registers (`None` when it has none; then lean forks and merge back use the default summariser). |

Module `forks.providers.writer` (a core helper so an ingester need not know the schema):

| name | contract |
|---|---|
| `TranscriptWriter(conn, provider_key, path, session_id, cwd, native_session_id=None)` | opens (or re-opens) the `source_file` row for `path` (kind `<key>_transcript`, which `install` registered) and the `session` row (provider, native id defaulting to `session_id`); `cwd` becomes the session's launch directory. |
| `.message(native_id, parent_native_id, role, text, timestamp, *, native_type=None, model=None, usage=None, thinking=None)` | appends one entry with one text block (and a thinking block when `thinking` is given); `role` in `human`, `assistant`; `timestamp` ISO-8601 UTC; `model` (name) and `usage` (`{input_tokens, output_tokens}`) create the assistant entry's `model_response`. A `native_id` already stored for this session is a no-op (re-ingesting a grown file appends only the new messages). The text is indexed for search (`prompt` for human, `reply` for assistant, `thinking`). |
| `.finish(size_bytes=None, lines=None)` | marks the file `ok` with its offset bookkeeping; returns `ok`. |

After `finish`, `GET /api/session?id=` renders the messages in `seq` order with `ui_role` `user` / `assistant`,
`GET /api/search` finds their text, the session is listed by `GET /api/sessions` with its `provider`, and
`GET /api/tree?id=` draws it.

Core modules that take over provider-neutral code (Rule 7): `forks.ids` (`is_session_id`, the UUID
regex), `forks.terminal` (`sh_quote`, `launch_warp`, `launch_terminal`), `forks.prompts`
(`build_prompt(selection, question, role)` for the `fork_quote_v1` template), `forks.ingest.git`
(`git_info`, `upsert_git_repo`, `check_directory`).

### Interface (HTTP and CLI)

| call | contract |
|---|---|
| `GET /api/providers` | `[{"key", "label", "vendor", "capabilities": [sorted], "default": bool, "installed": bool}]` in registry order; `installed` is whether `executable()` resolves. |
| `GET /api/health` | gains `"providers": {"loaded": [keys], "errors": [{"module", "error"}]}`. |
| `GET /api/sessions`, `GET /api/session`, `GET /api/thread`, `GET /api/tree` | every session object / tree node carries `"provider": key`. |
| `POST /api/new` | accepts `"provider"` (default: the default provider); 400 `unknown provider` otherwise; the run row's `provider` is that key and its argv comes from that provider's `build_argv("new", ...)`. |
| `POST /api/continue`, `POST /api/thread/ask`, `POST /api/fork`, `POST /api/thread/open`, `POST /api/fork/estimate`, `POST /api/merge` | use the session's provider (Rule 2); capability errors per Rule 5. |
| `GET /api/runs` | each run carries `"provider"`. |
| `python -m forks providers` | the same list as `GET /api/providers`, JSON; exit 1 when `load` reported errors. |
| `python -m forks ingest` | runs `full_scan` of every registered provider; its output has one entry per provider key. |

Settings: `default_provider` (app_setting, string key) selects `providers.default()`; `POST
/api/settings {"default_provider": key}` validates it against the registry (400 when unknown).

### Data

No schema migration. The `provider` row of a new provider is made by `install` (Rule 4). `session.provider`,
`run.provider`, `source_file.provider` and `file_kind.provider` are the existing columns; a provider's file
kinds are named `<key>_<name>` (claude: `cc_transcript` and friends stay as they are).

## Acceptance

1. Rule 1 holds: a scan of `forks/**/*.py` (excluding `forks/providers/claude_code/` and
   `forks/providers/__init__.py`), `server.py` and `app.py` finds no `providers.claude_code` import or
   string, and no literal `'claude_code'`.
2. Registry: `get("claude_code")` works after `load`; `get("nope")` is `KeyError`; `register` of a second
   object under a taken key is `ValueError`; `default()` is `claude_code` unless `default_provider` says
   otherwise; `for_session` raises `LookupError` for an unknown session.
3. A module named in `CLAUDE_FORKS_PROVIDERS` is loaded: it appears in `GET /api/providers`, in `/api/health
   providers.loaded` and in `python -m forks providers`; its `provider`, `file_kind` and
   `permission_preset_args` rows exist after startup, and a second start changes nothing. A module that does
   not import appears in `providers.errors` and the server still answers.
4. Its sessions are ingested: after it writes a transcript in its own format and `POST /api/ingest` (or the
   startup sweep) runs, `GET /api/sessions` lists the session with `provider` = its key, `GET /api/session?id=`
   renders its messages in order, `GET /api/search?q=` finds a word from one of them, `GET /api/tree?id=`
   returns it as root.
5. `POST /api/new {"provider": key, "cwd", "question", "model", "perm"}` launches exactly the argv that the
   provider's `build_argv("new", ...)` returns (visible as `run.argv_json`), in `cwd`, with
   `run.provider` = key and `run.output_format` = its `output_format`; when its CLI (a script the suite
   provides) writes the transcript and exits, the session is ingested (the new messages are in `GET
   /api/session`) and the run row carries the fields of `parse_output`.
6. `POST /api/continue {"id"}` on such a session runs `build_argv("resume", ...)` of that provider.
7. `POST /api/fork` on such a session at a line calls its `copy_prefix(parent_path, line, new_id)` and the
   new session has `inherited_until_seq` from the returned dict, `provider` = key, and the opening run's
   argv from its `build_argv`; when the provider lacks `prefix_fork`, the fork is a 400 naming the provider
   and `prefix_fork`, and nothing is written.
8. `POST /api/new` or `/api/continue` with `images` for a provider without `images` is a 400 naming the
   provider and `images`.
9. `POST /api/thread/open` (terminal) for a provider without `interactive` is a 400 naming the provider and
   `interactive`.
10. Claude Code sessions, runs, forks, lean forks and summaries behave as before: the whole existing test
    suite passes unchanged (except for new fields in responses).
11. `TranscriptWriter` used twice on the same grown file stores each message once.

## Implementation

- `forks/providers/__init__.py`: the registry (`register`, `get`, `keys`, `providers`, `default`, `default_for(conn)`,
  `for_session`, `load`, `errors`, `builtin`, `describe`) plus three fan-out helpers the core uses so it never
  loops over providers itself: `tail(conn, ids)` (each session's provider tails its own), `find_transcript(id)`
  (a session not in the database yet) and `servable_image(path)`.
- `forks/providers/base.py`: `Provider`, `ProviderError` (a `ValueError`, so a provider's refusal is a 400),
  `CAPABILITIES`, `PRESETS`, `RUN_FIELDS`.
- `forks/providers/writer.py`: `TranscriptWriter`.
- `forks/providers/claude_code/provider.py`: `ClaudeCode` over the unchanged adapter modules; the package's
  `PROVIDER` is now that object (it was the key string).
- Core modules per rule 7: `forks/ids.py`, `forks/terminal.py`, `forks/prompts.py`, `forks/ingest/git.py`; the
  Claude runner and ingester re-export the moved names for their own callers and the existing tests.
- Rewired: `forks/actions.py` (`provider_for_path`, `session_provider`, `need`; every launch takes the provider),
  `server.py`, `forks/repo.py` (`file_path`, usage per session provider), `forks/runs.py` (`preset_argv` and
  `insert_run` require the provider key), `forks/ingest/scheduler.py` (`full_scan` over every provider),
  `forks/legacy.py`, `forks/merge.py`, `forks/commits.py`, `forks/labels.py`, `forks/present.py`,
  `forks/summarize.py`, `forks/service.py`, `forks/__main__.py`.

Deviations and additions:

- `Provider.default_model(conn, cwd)` (optional, default `None`): the model the tool's own settings select, which
  Claude Code reads from its settings files. It was `actions.settings_model`, which now delegates.
- `Provider.live_session_ids(conn)` (optional, default `[]`): sessions open in one of the tool's own processes,
  tailed like running ones (Claude Code: `cc_process`). The scheduler needed it to lose its Claude table query.
- `Provider.interactive_argv(...)` is Claude-only (what the run row records for a terminal launch); the core
  falls back to `[key, mode, session_id]` for a provider without it.
- `model_table` / `context_window`: the Claude provider returns its own table shape (`{"version", "models",
  "source"}`) and reads it itself; the base class reads the spec's flat shape. The core passes the table through.
- The full scan's stats keep their old top-level shape (the first provider's) and add `"providers": {key: stats}`;
  `POST /api/settings {"index_tool_output"}` likewise returns the first provider's maintenance stats plus
  `"by_provider"`.
- `POST /api/new` answers with `"provider"` too.
- Two existing tests changed only their monkeypatch target (`forks.terminal` instead of the Claude runner) because
  terminal launching moved to the core: `tests/test_app.py::test_terminal_launch_records_run`,
  `tests/test_fixes.py::test_terminal_command_sets_config_dir_for_claude`.

## Verification

    .venv/bin/python -m pytest tests -q                       # everything, including the blind suite
    .venv/bin/python -m pytest tests/test_provider_blind.py -q
    grep -rn "claude_code" forks/*.py forks/ingest server.py app.py   # Rule 1: no output
    .venv/bin/python -m forks providers
