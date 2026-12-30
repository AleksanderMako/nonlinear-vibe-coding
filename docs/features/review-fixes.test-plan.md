# Review fixes: test plan

Blind tests, written from `review-fixes.md` and the two feature specs without reading the implementation.

## Browser harness (`tests/test_ui_blind.py`)

- `app` (from `test_attention_inbox_blind.py`) is a started server with the fake CLI; `load(focused=True)` opens the
  page in a fresh browser profile and returns a `UI`. Requests to other hosts (web fonts) are
  blocked. The module is skipped without Playwright or Chrome.
- `ui.hook(name, session=…)` finds a `data-testid`; `ui.open_session(sid)` clicks a sidebar row and waits for its view.
- `ui.attention(focused, visible)` sets what the page reads, `ui.fire("focus")` sends the event, `ui.notes()` lists the
  notifications, `ui.views` the ids posted to `/api/view`.
- Wait with `ui.wait` (it lets Playwright deliver events; `time.sleep` does not). Before asserting that something did
  not happen, call `ui.settle()`: two more inbox reads by the page and at least 5 s.

## Fix 2

| test | covers |
|---|---|
| `test_fix2_a_attending_run_end_is_seen` | (a), and no notification |
| `test_fix2_bc_visible_but_unfocused[finished]`, `[failed]` | (b), (c); title and body of the one notification |
| `test_fix2_focused_but_hidden` | `attending` needs visibility too; the view on `visibilitychange` |
| `test_fix2_d_focus_posts_the_view` | (d); a `focus` event with `hasFocus()` false posts nothing |
| `test_fix2_focus_after_leaving_the_session` | bullet 2: only for the session still open |
| `test_fix2_e_notify_off` | (e) |
| `test_fix2_first_read_does_not_notify` | bullet 4; a later item of a session not open notifies |
| `test_fix2_approval_and_denied_notify` | bullet 3: the other two kinds |
| `test_fix2_merge_does_not_notify` | bullet 3: `merge` is not in the list |
| `test_fix2_attending_never_notifies` | bullet 3: silent while attending, for a session not open |

Not covered: `unshipped` not notifying; the thread panel (attention-inbox notes say it also counts as seen, no hook
exists); the notifications toggle and the permission question; browsers without `Notification`; real window focus and
real system notifications; several pages open at once.

Ambiguities and the reading chosen:

- "New" item: one the page had not read before (attention-inbox). An item first read while attending does not notify
  when focus is lost later.
- "The inbox stays empty" in (a): empty once the view is posted. Between the run's end and the UI's next poll the API
  may list the item for a moment.
- Opening a session by a click posts its view whether or not the page is attending.
- Bullet 2 with the page open on another session: nothing is posted for the session that was left.

## Fix 3

API tests are in `tests/test_permission_approval_blind.py`, browser tests in `tests/test_ui_blind.py`. The fixture `layout`
builds a project with links and holds the lists of `inside` and `outside` paths.

| test | covers |
|---|---|
| `test_fix3_abcd_rule_applies_only_inside_the_cwd` | (a) to (d): `Write`, `Edit` and a `notebook_path` input, both scopes, 8 inside and 12 outside paths |
| `test_fix3_run_started_through_a_symlink` | the cwd is a link: its link path and its real path are both inside |
| `test_fix3_always_on_an_outside_path` | the answered request is allowed, the same path is asked again |
| `test_fix3_requests_without_a_path_match_as_before` | `WebFetch`, a `path` key, a `file_path` that is not a string, Bash; both scopes |
| `test_fix3_e_also_allowed_skips_outside_paths` | (e): absolute, `../x` and link paths stay pending, the inside one is allowed |
| `test_fix3_f_no_project_rule_until_confirmed` | (f): tool, "every call", directory; still there after at least 5 s; the rule on yes |
| `test_fix3_f_declined` | (f): no rule, request pending, box usable again |
| `test_fix3_f_confirmation_names_the_prefix` | the edited Bash prefix in the step and in the rule |
| `test_fix3_thread_rule_needs_no_confirmation` | "for this thread" has no step |

Changed: `test_a6_*`, `test_a7_*`, `test_fork_does_not_inherit_session_rules`,
`test_session_always_leaves_other_sessions_waiting`, `test_a12_*` and `test_history_order_and_cap` used `/a`, `/b`, … with
whole-tool rules. Those paths are outside the cwd; they are now relative, so inside.

Not covered: `also_allowed` with scope `session` (the fake CLI has one request at a time per session, so no second one can
wait); `perm-always-any`; the box in the thread panel and on the tree card; links changed between the check and the write;
upper and lower case on a case-insensitive disk.

Ambiguities and the reading chosen:

- `linkdir/../x`: the link is followed before `..`, as the file system does, so it is outside.
- A dangling link below the cwd that points outside is outside.
- The cwd's own symlinks are resolved too.
- "Always" on a request with an outside path still allows that request and creates the rule.
- "every call" is looked for in any letter case; the directory must be the full path.
- Not tested, no answer in the spec: an empty path, `~/x`, an input with both keys.

## Fix 4

API tests are in `tests/test_permission_approval_blind.py`, browser tests in `tests/test_ui_blind.py`. `SUGGESTIONS` is the table
of commands and expected suggestions, by rule.

| test | covers |
|---|---|
| `test_fix4_ab_suggested_prefix` | (a), (b), rules 1 to 5: every forbidden character and a newline, every listed name, names with a directory or a version, assignments, names that are not listed, extra whitespace; on both reads, the answer and the history |
| `test_fix4_b_other_tools_have_no_suggestion` | (b): `Write`, and another tool with a `command` in its input |
| `test_fix4_every_suggestion_is_accepted` | rule 5: "always" with the suggestion works for every command of the table that has one |
| `test_fix4_cd_prefix_that_does_not_match_is_refused` | (c), (d): the 400 in both scopes; request pending, no rule, no other waiting request allowed |
| `test_fix4_matching_prefix_still_works` | the suggestion and other matching prefixes, also for a command without a suggestion |
| `test_fix4_e_prefilled_with_the_suggestion` | (e): the prefill, and the rule it creates |
| `test_fix4_e_no_suggestion` | (e): empty field, disabled buttons, `perm-always-any` on and off, the rule without prefix |
| `test_fix4_e_typed_prefix` | (e): typing enables, clearing disables; the text is kept for at least 5 s, focused and not focused |
| `test_fix4_other_tools_are_not_disabled` | the disabled state is for Bash only |

Changed:

- `test_duplicate_rule_returns_the_existing_one` answered "always" with prefixes that did not match the request, now a 400. It
  now makes the duplicate with a path outside the cwd. Its checks on scope, prefix and order moved to the new
  `test_rules_differ_by_scope_and_prefix`.
- `REQUEST_KEYS` has `suggested_prefix`; `test_tables_and_rows` leaves it out of the columns (no fix adds a migration).

This replaces reading 5 in `permission-approval.test-plan.md`.

Not covered: a duplicate rule with a prefix (a request it covers is never pending, so the API cannot reach it); the box in the
thread panel and on the tree card; a 400 shown in the page.

Ambiguities and the reading chosen:

- Rule 5 also covers whitespace after the second word: `git status<tab>-s` gives null, `git status  -s` (two spaces) gives
  `git status`, since the prefix rule wants one space after the prefix.
- Rule 2: only digits and dots may follow a listed name, so `python3.12x` and `python3-config` get a suggestion; `=` counts in the
  first word only, so `make A=1` does too.
- `perm-always-any` is a checkbox used with the two scope buttons; while it is checked they are enabled.
- Not tested, no clear answer in the spec: a newline only at the end of a command (rule 1 reads as null, the matching rule trims
  first); a prefix field with only spaces; a Bash input without a `command`.

## Fix 5

API tests in `tests/test_permission_approval_blind.py`. `hold_write_lock` holds `BEGIN IMMEDIATE` from a second connection;
`assert_denied_is_not_pending` reads the table itself, because a read through the API would settle a row left `pending`.
The first two tests take about 35 s each.

| test | covers |
|---|---|
| `test_fix5_ac_timeout_while_the_database_is_busy` | (a), (c): locked from before `expires_at` for 35 s; the exact timeout text, `timed_out` by `timeout` |
| `test_fix5_b_allow_after_the_database_was_busy` | (b): no answer during the lock, still pending after it, then `allow` |
| `test_fix5_c_other_error_cancels_before_the_deny` | bullet 2, (c): the request table is renamed away for 3 s, so the adapter gets "no such table"; the row is `cancelled` and the CLI gets a deny |

Not covered: an error that lasts longer than the 10 s of retries; errors other than a missing table; a lock while the
adapter inserts the request or while a rule allows it; a lock that starts after `expires_at`; several locks in a row.

Ambiguities and the reading chosen:

- "The existing failure text" is not written in the specs. The test asks for a deny with some message.
- "never left `pending`" is checked after the lock or the error is gone, not during it.
- When the error outlasts the 10 s, the adapter cannot set the row and still answers deny, so the row stays `pending` until
  a read settles it. That contradicts (c) read strictly; not tested.
- (b) has no time limit for the answer after the lock; the test waits up to 15 s, not the 1 s of the lifecycle.

## Fix 6

Browser tests in `tests/test_ui_blind.py`. `WATCH` records in the page, on every DOM change and every 20 ms, how many of a box's three
buttons are disabled; `wait_guard_over` judges those samples by the page's own clock, so a slow machine does not fail them.

| test | covers |
|---|---|
| `test_fix6_a_long_command_is_shown_whole` | (a): 600 characters, one line break: exact `textContent`, `white-space`, the last character can be scrolled into view |
| `test_fix6_a_height_is_limited_and_scrolls` | bullet 1: 60 lines: height below half of the content, `overflow-y`, the last line reachable |
| `test_fix6_a_command_is_literal[markup]`, `[whitespace]` | bullet 1: tags and entities shown literally; leading and trailing line breaks, tab, spaces kept |
| `test_fix6_a_other_tools_keep_the_summary` | bullet 1: the summary of a `Write` |
| `test_fix6_b_guard_after_an_answer[…]` | (b), for allow, deny and "for this thread": all three buttons of the second box disabled in the task of the click, enabled before 700 ms, a click then answers |
| `test_fix6_b_guard_when_a_box_appears` | bullet 2: disabled when the box appears, enabled within 1 s, still enabled after at least 5 s of re-reads |

One run asks one thing at a time, so the first of the two requests in (b) is a row inserted into `permission_request` (as in the inbox
suite); the fake CLI really waits on the second.

Not covered: the toggle with the full input of other tools (no hook); the box in the thread panel and on the tree card; the
guard after "for this project", and on the scope and confirmation buttons; the scroll position after a re-read; two boxes that
appear at different times.

Ambiguities and the reading chosen:

- "The buttons of a box" are `perm-allow`, `perm-deny` and `perm-always`.
- "After any answer is sent" starts at the click, not at the server's reply.
- 500 ms is accepted from 450 ms, because the page's timers and the recorder do not start at the same instant.
- "First appears" is once per request while its session stays open. Whether leaving and reopening the session starts the guard
  again is not said, and not tested.

## Fix 7

API tests in `tests/test_attention_inbox_blind.py`. `app.restart(monkeypatch, while_stopped)` stops the server and starts one on the
same home; `app.forget_start` deletes the key in between.

| test | covers |
|---|---|
| `test_fix7_a_first_start_dismisses_old_run_items` | (a), with a denied run too: only `unshipped` left, the three dismissals and their times, the key and its value |
| `test_fix7_only_items_the_inbox_would_show` | a seen run and one older than 14 days get no dismissal; an existing dismissal keeps its time |
| `test_fix7_items_past_the_cap_are_dismissed_too` | 205 finished runs, more than the 200 one answer lists |
| `test_fix7_bc_later_runs_and_a_second_restart` | (b), a dismissed session's newer run and another session's failed run; (c), items, dismissals and key unchanged |
| `test_fix7_approval_and_merge_survive` | `approval` and `merge` stay while a finished run is dismissed |
| `test_fix7_fresh_database` | the key after the first start of a new database, no dismissals |
| `test_fix7_d_key_is_not_settable` | (d), for four values |
| `test_fix7_export_and_restore` | the key in the export and after a restore; the unseen items stay |

A clean stop kills the runs of the app, and with them a pending approval. The approval test therefore runs `server.py` as a process and
kills it with SIGKILL; the fake CLI keeps waiting. The 205 runs are copied `run` rows with their own `app_prompt` rows.

Changed: no existing test. The `app` fixture now stops the server that a test started last.

Not covered: a start that fails between the dismissals and the key; two instances starting at once; a run still active at the first start
that ends after it; an export written before the key existed; whether a request can be answered before the dismissals are recorded.

Ambiguities and the reading chosen:

- "Every item the inbox would show" includes the items past the 200 returned.
- An item already dismissed is not shown, so its dismissal keeps its time.
- (d) holds for any value, `null` included.
- Whether `GET /api/settings` lists the key is not said, and not tested.

## Fix 8

Browser tests in `tests/test_ui_blind.py`. `make_rules` makes a session rule, a Bash prefix rule and a project rule through the API.

| test | covers |
|---|---|
| `test_fix8_panel_opens_with_a_hint_and_no_rules` | hidden before `settings-open`, visible after; "wait" in the panel's text; no `rule-row` without rules |
| `test_fix8_a_prompts_toggle[True]`, `[False]` | (a): the stored value is shown, a click stores the other one, still so after at least 5 s |
| `test_fix8_b_timeout_is_shown_and_saved` | (b): the stored value; 60, 1 and 3600 saved without an error |
| `test_fix8_b_invalid_timeout[0]`, `[4000]`, `[1.5]`, `[empty]` | (b): the error, the stored value unchanged after at least 5 s; 60 is then saved and the error hidden |
| `test_fix8_c_rules_are_listed` | (c): ids, newest first; tool, prefix or "every call", thread title or directory |
| `test_fix8_c_delete_removes_one_rule` | (c): one rule goes from the API's list and the panel, the others stay |
| `test_fix8_c_prefix_is_literal` | `<b>x</b>` in a prefix is shown as text |

The API refuses a prefix with `<` or `>` (fix 4: it could never match), so the last test edits the prefix in `permission_rule`.

Not covered: closing the panel (no hook); settings or rules that change while the panel is open; the wording of the hint beyond "wait",
its place, and its second half (no other prompt meanwhile); the scope's wording in a row; markup in a title, directory or tool name;
a failed save or delete; whether a changed setting affects the next run (the API suite has that).

Ambiguities and the reading chosen:

- "Reflects": the value stored when the panel opens, also when it changed after the page loaded.
- "Keeps the stored value" is about the setting. Whether the field keeps the bad entry or goes back is not said, and not tested.
- "Saves nothing": the stored value stays. A request that the server refuses is not looked for.
- The thread title may carry the sidebar's `↳ ` or not. The directory must be the full path.
- `rule-delete` works at once, without a confirmation.

## Fix 9

API tests in `tests/test_origin_blind.py`; `send` writes `Host` and `Origin` exactly as given and checks on every response that
`Access-Control-Allow-Origin` is absent. The `calls` fixture gives the three POSTs of the acceptance list, on a real pending request.

| test | covers |
|---|---|
| `test_fix9_ab_foreign_origin_is_refused` (8 origins) | (a), (b): 403, the error, and request, rules, setting and dismissals unchanged |
| `test_fix9_c_own_origin_is_accepted` (3 origins) | (c), `http://[::1]:P` too: all three POSTs take effect |
| `test_fix9_d_no_origin_is_accepted` (3 hosts) | (d), under each allowed host |
| `test_fix9_every_other_method_is_refused` | PUT, PATCH, DELETE, OPTIONS with a foreign origin |
| `test_fix9_get_ignores_the_origin` | GET answered, HEAD not 403, with a foreign origin and with `null` |
| `test_fix9_e_bad_host_is_refused` (4 hosts) | (e): GET and HEAD of `/api/inbox` and `/`; the three POSTs without an origin, with an allowed and with a bad one |
| `test_fix9_e_allowed_host_is_answered` (3 hosts) | (e): `/api/inbox` and `/` |
| `test_fix9_preflight_gets_no_allow_origin` | OPTIONS as a browser's preflight, foreign and own origin |
| `test_fix9_body_of_a_refused_request_is_not_run` | a refused request whose body is an acceptable request does not get that one run |
| `test_fix9_f_the_page_can_post[127.0.0.1]`, `[localhost]` (`tests/test_ui_blind.py`) | (f): the page opens a session, answers a request and saves a setting; its POSTs carry its own origin and get 200 |

`load` takes `host=` for the page's address. The `localhost` case is skipped when that name does not reach the server.

Changed: no existing test.

Not covered: a request without `Host`, or with two `Host` or `Origin` headers; an empty `Origin`; upper case in either header; port 80,
where a browser leaves the port out; a real connection over `::1` (the header is sent over 127.0.0.1); a foreign page in a real browser;
the other POST endpoints; the git hook's own request.

Ambiguities and the reading chosen:

- With both headers bad, either error text is accepted.
- `Origin` need not name the same host as `Host`: any allowed one passes.
- "Any request with a method other than GET or HEAD" includes methods the API does not have: 403, not 404, 405 or 501.
- What an OPTIONS request with an accepted origin gets is not said; only the missing header is tested. The same for the status of HEAD.

## Fix 10

`README.md` audited against the running app, sentence by sentence. "New" tests have the prefix `test_fix10_`; their docstrings quote the
README. Files: inbox = `tests/test_attention_inbox_blind.py`, perm = `tests/test_permission_approval_blind.py`, origin =
`tests/test_origin_blind.py`, ui = `tests/test_ui_blind.py`. Result "ok": the tests pass.

| # | claim | checked by | result |
|---|---|---|---|
| | **Who may ask** | | |
| 1 | the app listens on this machine only | new, origin: `only_this_machine_can_connect` | ok |
| 2 | 403 for a `Host` other than its own address with its port | origin: `test_fix9_e_*` | ok |
| 3 | 403 for a POST with another `Origin`; a foreign page cannot answer or change a setting | origin: `test_fix9_ab_*`, `test_fix9_c_*` | ok |
| 4 | a request without `Origin` is accepted | origin: `test_fix9_d_*` | ok |
| | **Inbox: what is listed** | | |
| 5 | in the sidebar header, with a count, across sessions | new, ui: `inbox_count` | ok |
| 6 | tool calls waiting for approval | inbox: `test_a5_approval_item` | ok |
| 7 | failed runs | inbox: `test_a3_failed_item`, `test_every_ended_status` | ok |
| 8 | runs with a denial by Claude Code or a timeout; your own deny does not count | inbox: `test_a4_*` | ok |
| 9 | merges waiting on a parent | inbox: `test_a6_merge_item` | ok |
| 10 | finished replies not looked at | inbox: `test_a2_*` | ok |
| 11 | uncommitted edits, only inside a git work tree | inbox: `test_a7_*`, `test_unshipped_ends_with_the_commit`, `test_fix1_*` | ok |
| 12 | only edits by edit tools, not by shell commands | new, inbox: `shell_changes_do_not_count` | ok |
| 13 | left out while a run is active or when itself labelled `dead end` | inbox: `test_unshipped_not_while_a_run_is_active`, `test_unshipped_and_labels`, `test_inherited_dead_end_*` | ok |
| 14 | only the latest run started in the app counts, not terminal runs | inbox: `test_only_the_latest_prompted_run_counts`, `test_a1_empty_state` | ok |
| 15 | edits in a git work tree count whether the session ran in the app or in a terminal | inbox: `test_a7_unshipped_item` (terminal), `test_unshipped_not_while_a_run_is_active` (app) | ok |
| 16 | a click on an entry opens the session at its end | new, ui: `entry_opens_the_session_at_its_end` (also when already open and scrolled up) | ok |
| | **Inbox: seen** | | |
| 17 | seen by opening the session on the main screen after the run ended, not before | inbox: `test_seen_by_either_view_kind`, `test_view_before_*`; ui: the test of 16 | ok |
| 18 | seen by opening it in the thread panel | new, ui: `opening_the_thread_panel_is_seen` | ok |
| 19 | open when the run ends, window visible and focused: seen | ui: `test_fix2_a_*`; thread panel: new, `run_ends_in_the_open_thread_panel[True]` | ok |
| 20 | hidden or unfocused: seen on coming back | ui: `test_fix2_d_*`, `test_fix2_focused_but_hidden`; thread panel: new, `…[False]` | ok |
| 21 | behind the tree view a session is not open; the run stays until the session is opened again or the user comes back | new, ui: `tree_covers_the_session` | ok |
| | **Inbox: hiding** | | |
| 22 | × hides one entry, "Dismiss all" every entry with a × | new, ui: `dismiss_controls` | ok |
| 23 | a newer run gives a new run entry, a newer edit brings back the edits entry but no run | inbox: `test_a8_*`; new: `newer_edit_does_not_bring_back_a_run` | ok |
| 24 | approvals and merges have no ×; an approval goes when answered, timed out or its run ends; a merge when sent or dismissed | inbox: `test_a5_*`, `test_approval_is_settled_on_read`, `test_a6_*`, `test_merge_removed_*`; new: `approval_goes_when_its_run_ends`; no ×: the test of 22 | ok |
| 25 | runs and edits older than 14 days are not listed | inbox: `test_a9_*` | ok |
| 26 | the first start dismisses the old failed, denied and finished runs, once | inbox: `test_fix7_a_*`, `test_fix7_bc_*` | ok |
| | **Inbox: notifications** | | |
| 27 | "notify me" is in the inbox, sets `inbox_notify`, off by default | inbox: `test_inbox_notify_setting`; new, ui: `notify_toggle` | ok |
| 28 | for a new approval, failed, denied, finished run, only when hidden or unfocused | ui: `test_fix2_bc_*`, `test_fix2_approval_and_denied_notify`, `test_fix2_attending_never_notifies`, `test_fix2_focused_but_hidden` | ok |
| 29 | merges and uncommitted edits never notify | ui: `test_fix2_merge_does_not_notify`; new: `uncommitted_edits_do_not_notify` | ok |
| 30 | nothing already in the inbox at page load notifies | ui: `test_fix2_first_read_does_not_notify` | ok |
| 31 | a second approval in a session with one waiting does not notify | new, ui: `second_approval_does_not_notify` | ok |
| 32 | the page must stay open; the browser must support and allow notifications | not checkable: needs a real desktop | |
| | **The approval box** | | |
| 33 | above the composer, in the thread panel, on the tree card; Allow, Deny, Always, time left; sidebar tag | new, ui: `box_in_all_three_places` | ok |
| 34 | Bash: the whole command, scrolls | ui: `test_fix6_a_*` | ok |
| 35 | other tools: one line, the rest behind "full input" | new, ui: `full_input` | ok |
| 36 | the buttons do nothing for half a second, at first and after any answer | ui: `test_fix6_b_*` | ok |
| | **"Always" rules** | | |
| 37 | allows the call and writes a rule; later calls do not ask | perm: `test_a6_*` | ok |
| 38 | "for this thread": this session, not its forks | perm: `test_a6_*`, `test_fork_does_not_inherit_session_rules` | ok |
| 39 | "for this project": sessions run in exactly the same directory; asks to confirm | perm: `test_a7_*`; ui: `test_fix3_f_*` | ok |
| 40 | a prefix covers the prefix itself, or the prefix and a space | perm: `test_a8_prefix_rule_matching` | ok |
| 41 | spaces and line breaks at both ends are ignored; a command with a listed character or a line break inside never matches | perm: `test_a8_prefix_rule_matching` | ok |
| 42 | the app suggests the first two words, or the only word | perm: `test_fix4_ab_*` | ok |
| 43 | it suggests nothing in the five cases listed, and for any line break | perm: `test_fix4_ab_*`; line break at an end: new, `no_suggestion_with_a_line_break_at_an_end` | ok |
| 44 | `make` and `npm` are not on the list | perm: `test_fix4_ab_*` (`make A=1`, `npm run build`) | ok |
| 45 | a typed prefix is possible; one that does not match is refused | perm: `test_fix4_cd_*`; ui: `test_fix4_e_typed_prefix` | ok |
| 46 | "any command" covers every shell command | perm: `test_always_without_prefix_*`, `test_fix3_requests_without_a_path_*`; ui: `test_fix4_e_no_suggestion` | ok |
| 47 | tools that name a file: only inside the run's directory, `..` and symlinks followed | perm: `test_fix3_abcd_*`; "and others": new, `other_tools_that_name_a_file` | ok |
| 48 | a file outside asks each time; "Always" there allows that call only | perm: `test_fix3_always_on_an_outside_path` | ok |
| 49 | any other tool: every call, Grep outside the directory too | perm: `test_fix3_requests_without_a_path_*` | ok |
| 50 | the rules of a session are near its prompt box, on a tree card after Send, each with an × | new, ui: `rules_near_the_prompt_box`, `rules_on_the_tree_card` | ok |
| | **Timeout and settings** | | |
| 51 | denied after 5 minutes; `permission_timeout_s`, 1 to 3600 | perm: `test_a5_timeout`, `test_settings_validation_and_defaults` | ok |
| 52 | the run goes on; the app says so once it has ended | new, ui: `timeout_is_reported_after_the_run` | ok |
| 53 | the thread takes no other prompt while the run waits | new, perm: `no_other_prompt_while_waiting` | ok |
| 54 | a new timeout applies to later requests only | perm: `test_timeout_is_read_when_the_request_is_created` | ok |
| 55 | `permission_prompts` false: runs started from then on do not ask | perm: `test_a1_setting_off_*`; new: `prompts_off_leaves_a_started_run_alone` | ok |
| 56 | with it off, calls that need approval are denied | not checkable: the real `claude` decides | |
| 57 | Settings in the sidebar header: both settings, all rules, each removable | ui: `test_fix8_*` | ok |
| | **Perms picker and denials** | | |
| 58 | what each preset passes; every preset but bypass also passes the two approval flags while prompts are on | perm: `test_a1_*`; the tool list: new, `tools_preset` | ok |
| 59 | what each preset then asks or allows; an allow list in `.claude/settings.json` applies to every run | not checkable: the real `claude` decides | |
| 60 | the choice is remembered per thread and as the default, in the database | new, ui: `the_perms_choice_is_remembered` | ok |
| 61 | a denial by Claude Code itself is reported after the run, with the text of the first refusal, under the main composer and in the thread panel | new, ui: `denied_by_claude_code_is_reported[main]`, `[thread]` | ok |
| 62 | on a tree card only when it is expanded or the message was sent from it | new, ui: `denied_by_claude_code_on_the_tree_card`, `denied_by_claude_code_is_reported[expanded card]` | ok |
| 63 | runs on an existing session pass `--add-dir` for its earlier directories | `tests/test_permissions.py` | ok |
| 65 | when the run failed, the error shows instead of that note | new, ui: `error_instead_of_the_denial_note` | ok |
| 66 | the timed-out / denied-by-you line shows in all three places, on a card without expanding | new, ui: `timed_out_and_denied_line_everywhere` | ok |
| 64 | so a resume keeps running there without asking | not checkable: the real `claude` decides | |

Second audit: the README was corrected after the first one, which found two contradicted sentences (then 41 and 62) and several inexact
ones. The table is of the corrected text; 65 and 66 are new claims.

Beyond the documented hooks these tests use visible text ("full input", "Dismiss all", "always allowed:"), the composer's placeholder and
the key T, all as a reader of the README or the page sees them.
