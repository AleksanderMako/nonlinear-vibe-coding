# Permission approval: blind test plan

Written from `docs/features/permission-approval.md`, the public docs and the test harness only; the
implementation was not read. Suite: `tests/test_permission_approval_blind.py` (86 tests, 19 of them for fix 3, 19 for fix 4 and 3 for fix 5 of `review-fixes.md`, see `review-fixes.test-plan.md`). Everything goes
through the HTTP API of an in-process server, two real `server.py` processes in one test, and the fake
`claude` in `tests/bin`. The two tables are read directly only for the columns the spec names.

## The fake CLI

`tests/bin/claude` plays the CLI's side of the MCP contract when `FAKE_CLAUDE_TOOLS` is set **and** its
argv has both flags; otherwise it behaves as before.

- `FAKE_CLAUDE_TOOLS`: a JSON list of steps for every run, or the path of a JSON file
  `{"<text in the prompt>": [steps]}`, read when a run starts. The test puts a unique marker in each
  prompt, so runs going at the same time get their own steps.
- Steps, in order: `{"name", "input", "id"?}` asks for approval and waits; `{"method", "params"?}` sends
  any other request; `{"sleep": s}`.
- `FAKE_CLAUDE_TOOLS_LOG`: a JSONL file every run appends to. Each line has `event`, `session_id`, `pid`,
  `at`. Events: `start` (argv, prompt, cwd), `server_started` (server_pid), `handshake`, `call`, `result`
  (reply, decision), `reply`, `noise` (a stdout line that is not the awaited reply), `server_died`,
  `server_exit` (exit_code, null when it had to be killed). `start` is logged for every run.
- Each tool call and its result also go to the transcript as `tool_use` / `tool_result`; a deny has
  `is_error: true` and the exact message.

## Coverage

| Spec | Tests |
|---|---|
| Acceptance 1, "What the app passes" | `test_a1_*` (each preset, bypass, setting off, continue / new / fork / images, terminal, summariser) |
| "What the CLI does with it", stdout, EOF | `test_mcp_protocol`, `test_runs_in_a_project_with_clashing_modules`, `test_relative_database_path` |
| Acceptance 2, `Request`, `summary`, `permissions` | `test_a2_pending_request`, `test_permissions_object_always_present`, `test_summary_rule` |
| Acceptance 3, 4, message table | `test_a3_allow`, `test_a4_deny`, `test_counts_are_of_the_latest_run` |
| Acceptance 5, settling on read | `test_a5_timeout`, `test_timeout_is_read_when_the_request_is_created`, `test_a_read_settles_an_expired_request` |
| Acceptance 6, 7, `Rule`, fork inheritance | `test_a6_*`, `test_a7_*`, `test_fork_does_not_inherit_session_rules` |
| Acceptance 8, duplicates | `test_a8_prefix_rule_matching`, `test_always_without_prefix_*`, `test_duplicate_rule_*` |
| Acceptance 9 | `test_a9_second_answer_is_409`, `test_a5_timeout` |
| Acceptance 10, `cancelled` wins | `test_a10_killed_run_cancels`, `test_cancelled_wins_over_timed_out` |
| Acceptance 11, `also_allowed` | `test_a11_*`, `test_session_always_leaves_other_sessions_waiting` |
| Acceptance 12 | `test_a12_deleted_rule_asks_again` |
| Interface errors, order, cap | `test_answer_validation`, `test_get_errors`, `test_history_order_and_cap` |
| Settings | `test_settings_validation_and_defaults` |
| Data, export, restore | `test_tables_and_rows`, `test_export_and_restore` |
| Several instances, app closed | `test_two_instances_and_a_closed_app` |

Not covered: Acceptance 13 (the existing suite), the UI section, the real `claude` binary.

## Ambiguities and gaps in the spec

1. **Acceptance 13 contradicts the Data section.** Migration 0012 cannot leave the existing suite
   unchanged: these tests pin 0011 as the latest migration or count the schema's objects:
   `test_fixes.py::test_user_version`, `test_labels_blind.py::test_a9_health_migrations`, and assertions in
   `test_machine_identity.py` (line 69), `test_merge.py` (line 255), `test_migrations.py` (lines 18-26).
   Reading: only those pins may change.
2. **Trailing newline in a command.** Whitespace is trimmed and a newline is forbidden. Reading: the
   forbidden characters are looked for after trimming, so `git status\n` matches.
3. **Multi-line Bash command in `summary`.** "One line", but how is not said. Reading: no newline in it, and
   it starts with the first line.
4. **Length of a cut summary.** Reading: at most 200 characters including `…`, and at least 190.
5. **`always` with a prefix its own request does not match.** Settled by fix 4 of `review-fixes.md`: 400, nothing
   changed.
6. **`session_title` of a fork.** Sidebar titles may carry a `↳ ` that tree titles lack. Either is accepted.
7. **Defaults in `GET /api/settings`.** Not said whether unset keys are listed. Reading: absent or the default.
8. **`null` for the two settings.** Other settings take null as "default". Reading: 400 ("other types").
9. **Missing `request_id`.** Reading: 400 or 404.
10. **`inputSchema` of the listed tool.** MCP requires it, the spec does not mention it. The test requires it.
11. **Not tested, because the spec gives no answer:** an empty or whitespace-only deny message; `message`,
    `scope` or `prefix` with a decision they do not belong to; a malformed `session` on
    `GET /api/permission/rules`; a malformed `rule_id`; `expires_at` of a request allowed by a rule; a Bash
    input without `command`; several `tools/call` in flight on one shim; turning `permission_prompts` off
    while a run waits; a prefix that itself holds a forbidden character (such a rule can never match).
