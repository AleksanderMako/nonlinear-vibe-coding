# Permission approval in the app

Later changes are in `docs/features/review-fixes.md`; where the two disagree, that file wins.

Status: implemented (2026-12-29); implementation notes at the end. Roadmap item 1.
Builds on headless runs and permission presets (README "Threads"), `forks/runs.py`,
`forks/actions.py::_launch`.

## Problem

A headless run (`claude -p`) cannot show a permission prompt. Today the user picks a preset
before the run and learns about denials after it ended. A tool call the preset does not cover
is lost, and the only fix is a wider preset and a new prompt.

## Feature

While an inline run waits on a tool call that needs approval, the app shows the call with
**Allow / Deny / Always**. The run continues with the answer. A request nobody answers is
denied after a timeout, and the request row records which of these happened.

## Mechanism (verified against claude 2.1.358 on 2026-12-29)

`claude -p --mcp-config <json> --permission-prompt-tool mcp__<server>__<tool>` sends every
tool call that would prompt to that MCP tool and waits for its result. Verified: an allow, a
deny, and a deny returned after 75 s all work; `--permission-prompt-tool` is not in `--help`
but is accepted.

The app ships a small MCP server over stdio, the **shim**. The CLI starts it; the app never
does. The shim and the app talk only through the database: the shim inserts a request row and
polls it, the app's HTTP API answers it. So the app's port is not needed, several app
instances work, and a request still times out when the app is closed.

### What the app passes

Every **inline** run of the Claude Code provider whose preset is not `bypass` gets, in its
argv (and so in `run.argv_json` and `GET /api/runs` → `argv`):

    --mcp-config <one JSON string> --permission-prompt-tool mcp__forks_permissions__approve

The JSON string is `{"mcpServers": {"forks_permissions": {"command": "<executable>",
"args": [...], "env": {...}}}}`. `--mcp-config` is variadic in the CLI: it must be followed by
another flag or `--`, never directly by the prompt. Not passed: preset `bypass`, terminal
launches, summariser calls, and every run when the setting `permission_prompts` is false.
The user's own MCP servers stay loaded (no `--strict-mcp-config`).

### What the CLI does with it (the contract a test double must follow)

1. Starts `command` with `args`, with `env` added to its own environment, in its own cwd.
2. Speaks JSON-RPC 2.0 over the child's stdin/stdout, one JSON object per line:
   `initialize` (request) → result; `notifications/initialized` (notification, no reply);
   `tools/list` (request) → result whose `tools` holds a tool named `approve`.
3. For each tool call that needs approval: `tools/call` with
   `params = {"name": "approve", "arguments": {"tool_name": "<Bash|Edit|…>", "input": {…the tool's input…}, "tool_use_id": "<toolu_…>"}}`
   (the CLI also sends `_meta`; ignore it). It waits for the result with no timeout of its own
   that matters here (75 s verified).
4. The result is `{"content": [{"type": "text", "text": "<JSON>"}]}` where the JSON is
   `{"behavior": "allow", "updatedInput": {…}}` or `{"behavior": "deny", "message": "<text>"}`.
   On deny the CLI gives the model a tool result with exactly `message`, `is_error: true`.
5. Closes the child's stdin when the run ends. The shim exits on EOF.

The shim answers unknown requests that carry an `id` with an empty result and never writes
anything but JSON-RPC lines to stdout.

### What the shim does per `tools/call`

1. Finds the run it belongs to (how is an implementation detail carried in `args` / `env`),
   and from it the session and the run's cwd. It uses the same database as the app that
   launched the run (`CLAUDE_FORKS_HOME` / `CLAUDE_FORKS_DB` as that app resolved them).
2. If an allow rule matches (see Rules): inserts the request as `allowed`, `decided_by =
   'rule'`, and returns allow at once.
3. Otherwise inserts the request as `pending` with `expires_at = now + permission_timeout_s`
   and polls the row. The answer reaches the CLI within 1 s of being given.
4. When `expires_at` passes with the row still `pending`: sets it `timed_out`,
   `decided_by = 'timeout'`, returns deny.

Results: allow → `{"behavior": "allow", "updatedInput": <the input unchanged>}`. Deny →
`{"behavior": "deny", "message": M}` with M:

| case | M |
|---|---|
| user denied, no message | `Denied in the app.` |
| user denied with a message | `Denied in the app: <message>` |
| timeout | `No answer in the app within <N> s: denied.` (N = the timeout that applied) |

## Data

Migration `0012.permission-approval` (depends on `0011.search-recall`;
`PRAGMA user_version = 12`). New tables only, both STRICT; no `ALTER TABLE` on existing
STRICT tables. Both are the app's own data: they belong in the JSON export and its restore.

`permission_request`:

| column | meaning |
|---|---|
| `request_id` INTEGER PK | |
| `run_id` INTEGER NOT NULL | soft ref `run` |
| `session_id` TEXT NOT NULL | soft ref `session` |
| `tool_name` TEXT NOT NULL | |
| `tool_use_id` TEXT | |
| `input_json` TEXT NOT NULL | the tool's input, a JSON object |
| `status` TEXT NOT NULL | `pending`, `allowed`, `denied`, `timed_out`, `cancelled` |
| `decided_by` TEXT | `user`, `rule`, `timeout`, or NULL (pending, cancelled) |
| `rule_id` INTEGER | the rule that allowed it, or the rule an "always" answer created |
| `message` TEXT | the user's deny message |
| `timeout_s` INTEGER NOT NULL | the timeout that applied |
| `created_at` TEXT NOT NULL, `expires_at` TEXT NOT NULL, `answered_at` TEXT | ISO, like other tables |

`permission_rule`:

| column | meaning |
|---|---|
| `rule_id` INTEGER PK | |
| `scope` TEXT NOT NULL | `session` or `project` |
| `session_id` TEXT | set when scope = `session` |
| `directory` TEXT | set when scope = `project`: the cwd of the run that asked |
| `tool_name` TEXT NOT NULL | |
| `prefix` TEXT | Bash only; NULL = every call of the tool |
| `created_from_request_id` INTEGER | |
| `created_at` TEXT NOT NULL | |

## Rules ("Always")

A rule allows future requests without asking. It applies to a request when the scope matches
(`session`: same session id; `project`: the run's cwd equals `directory`) and the call
matches:

- `prefix` NULL: `tool_name` is equal and, when the input has a `file_path` or
  `notebook_path`, that path is inside the run's cwd.
- `prefix` set (Bash only): `tool_name` is `Bash`, and the command, with leading and trailing
  whitespace removed, equals `prefix` or starts with `prefix` + one space, **and** contains
  none of `;` `&` `|` `` ` `` `$` `(` `)` `<` `>` or a newline. So `git status -s` matches
  the prefix `git status`; `git status && rm -rf x` and `git statusx` do not.

A fork does not inherit its parent's session rules. Creating a rule equal to an existing one
(same scope, target, tool, prefix) returns the existing rule.

When an "always" answer creates a rule, every other request still `pending` that the rule
applies to becomes `allowed`, `decided_by = 'rule'`, with that `rule_id`.

## Request lifecycle

`pending` → `allowed` | `denied` (user), `allowed` (a rule created meanwhile), `timed_out`
(nobody answered), `cancelled` (the run stopped being active — status not `starting`,
`running` or `orphaned` — while the request was pending, or the shim failed while waiting). Nothing leaves a final status.

The API never reports a request as `pending` after its `expires_at` or after its run ended:
a read that finds such a row first settles it (`timed_out` with `decided_by = 'timeout'`,
or `cancelled`). When both apply, `cancelled` wins.

## Settings

| key | values | default |
|---|---|---|
| `permission_prompts` | `true` / `false` | `true` |
| `permission_timeout_s` | integer 1 … 3600 | 300 |

Through `POST /api/settings`; 400 for other types or out of range. The timeout is read when a
request is created.

## Interface

`Request` = `{"request_id", "session_id", "session_title", "run_id", "cwd", "tool_name",
"tool_use_id", "input": {…}, "suggested_prefix"|null, "summary", "status", "decided_by"|null, "rule_id"|null,
"message"|null, "timeout_s", "created_at", "expires_at", "answered_at"|null}`; times are
epoch seconds. `summary` is one line, at most 200 characters, cut with `…`: the `command`
for Bash, else the input's `file_path` when it has one, else the input as compact JSON.

`Rule` = `{"rule_id", "scope", "session_id"|null, "directory"|null, "tool_name",
"prefix"|null, "created_from_request_id"|null, "created_at"}`.

| call | request | response |
|---|---|---|
| `GET /api/permissions` | | `{"pending": [Request]}`: every pending request, oldest first. |
| `GET /api/permissions?session=<id>` | | `{"id", "pending": [Request] (oldest first), "history": [Request] (not pending, newest first, at most 100)}`. 400 for a malformed id, 404 for an unknown session. |
| `POST /api/permission/answer` | `{"request_id", "decision": "allow"|"deny"|"always", "message"?: str (deny only), "scope"?: "session"|"project" (always only; default "session"), "prefix"?: str (always only, Bash only)}` | `{"ok": true, "request": Request, "rule": Rule|null, "also_allowed": [request ids the new rule allowed]}`. `always` allows the request and creates the rule. 404 unknown request; 409 `"request is <status>"` when it is not pending (after settling, see lifecycle); 400 unknown decision or scope; 400 `"prefix applies to Bash only"`; 400 for an empty or whitespace-only prefix; 400 `"prefix does not match this command"`. A prefix is stored trimmed. |
| `GET /api/permission/rules` | optional `?session=<id>` | `{"rules": [Rule]}` newest first. With `session`: the rules that apply to that session (its session rules, and project rules for its cwd); 404 unknown session. |
| `POST /api/permission/rule/delete` | `{"rule_id"}` | `{"ok": true, "rule_id"}`; 404 unknown. Requests already allowed keep their `rule_id`. |
| `GET /api/session`, `GET /api/thread`, `GET /api/sessions` rows, `GET /api/tree` nodes | | plus `"permissions": {"pending": n, "timed_out": n, "denied": n}`, always present. `pending`: pending requests of the session now. `timed_out` and `denied`: requests of the session's latest prompted app run with that status. |

`running` stays true while a run waits. `deniedCount` / `deniedSample` keep their meaning
(tool results matching the CLI's own refusal texts); a user's deny and a timeout are not
counted there, they are in `permissions`.

## UI

- Where a session's running state is shown (main screen above the composer, thread panel,
  tree card): one box per pending request with the tool name, the whole command (Bash) or the
  summary with the full input behind a toggle (other tools), the time left, and **Allow**,
  **Deny**, **Always ▾**. "Always" offers "for this thread" and "for this project", which asks
  for confirmation; for Bash it shows an editable prefix, prefilled with `suggested_prefix`,
  and "any command".
- After the run: when `permissions.timed_out > 0`, a line "N tool calls timed out waiting for
  approval"; when `permissions.denied > 0`, "N denied by you".
- Sidebar row and tree card: a tag "needs approval" while `permissions.pending > 0`.
- The lists refresh on the existing 2 s polls.
- A session's rules are listed where its preset is chosen, each with a remove control.

## Acceptance

1. An inline run with preset `settings`, `auto`, `edits` or `tools` has both flags in its
   argv, with a config JSON of the shape above; `bypass` has neither; with
   `permission_prompts` false no preset has them.
2. A tool call that needs approval appears in `GET /api/permissions` as `pending` with the
   tool name, input and summary, and the session reports `running` and `permissions.pending
   = 1`.
3. Answering `allow` gives the CLI `{"behavior": "allow", "updatedInput": <input>}` within
   1 s; the request is `allowed`, `decided_by = 'user'`.
4. Answering `deny` gives the CLI the deny message from the table, with and without a user
   message; the request is `denied`.
5. With `permission_timeout_s` = 2 and no answer, the CLI gets the timeout message after
   about 2 s and the request is `timed_out`, `decided_by = 'timeout'`; the session's
   `permissions.timed_out` is 1 after the run.
6. `always` with scope `session`: the request is allowed, a rule exists, and the next
   matching request of the same session (same run or a later one) is allowed without ever
   being pending, `decided_by = 'rule'`. A request of another session is still asked.
7. `always` with scope `project`: a request from another session whose run has the same cwd
   is allowed by the rule.
8. Prefix rules follow the matching rule above, including the three examples.
9. A second answer to the same request is 409; so is an answer after the timeout.
10. A run killed while a request is pending leaves the request `cancelled`, and it is no
    longer listed as pending.
11. Two requests pending at once (two sessions) are both listed, oldest first, and answered
    independently; an "always" for the project allows the other one (`also_allowed`).
12. Deleting a rule makes the next matching request pending again.
13. The existing test suite passes; the only edits to it are the values that pin the latest
    migration (`user_version`, migration id lists, table and index counts).

## Implementation notes

- `forks/permissions.py` (core) holds requests, rules, lifecycle and the API and knows nothing of MCP. The flags, the
  config JSON (`runner.permission_argv`) and the MCP server (`permission_shim.py`) are in `forks/providers/claude_code/`.
  `actions._launch` appends the provider's `permission_argv` to the preset's argv, so `build_argv` is unchanged and a
  provider without one (codex) gets no flags. Another provider supplies its own argv and an adapter process that calls
  `permissions.decide()`.
- The shim is started as `python -P -m forks.providers.claude_code.permission_shim --session <id>`: `-P` and `PYTHONPATH` (the repo) keep
  Python from importing modules out of the run's cwd. It finds its run at startup as the session's one active run
  (`run_one_active_per_session`) and keeps it, so it never speaks for a later run of the session. Without an active run
  it denies and writes no request.
- `settle()` gives pending rows their final status; every read, every answer and the shim's poll (0.2 s) call it. The
  shim answers a cancelled request with a deny, `The run ended before the request was answered.`
- `answered_at` is set by a user's answer or a rule, and stays NULL for `timed_out` and `cancelled`.
- `rule_id` is AUTOINCREMENT: requests keep the id of a deleted rule, so ids are not reused.
- Fields that do not belong to the decision (`message` without `deny`, `scope` / `prefix` without `always`) are
  ignored. A blank `message` counts as none.
- `deniedCount` skips tool results starting with `Denied in the app`, since a user's message can contain the CLI's wording.
- UI: sessions that are not open have no poll of their own, so while any listed session runs, `GET /api/permissions`
  is read every 2 s and the sidebar reloads when a count changed.
