# Attention inbox: blind test plan

Written from `docs/features/attention-inbox.md`, the public docs and the test harness only; the implementation
was not read. Suite: `tests/test_attention_inbox_blind.py` (76 tests, 10 of them for fix 1, 8 for fix 7). Everything goes through the HTTP API of
an in-process server and the fake `claude` in `tests/bin`, which needed no change.

Every `GET /api/inbox` in the suite also checks what holds for any answer: the three keys and six `counts`,
`count` = their sum, the order, one item per session and kind, one of failed / denied / finished per session,
`dismissable` by kind, `files` empty except for `unshipped`, at most 200 items.

Direct database writes, only on documented tables: `run` (age, status), `view_event` and `inbox_dismissal`
(boundary times), `merge` and `permission_request` (age; one copied row for a second pending request, since the
fake CLI asks one call at a time).

## Coverage

| Spec | Tests |
|---|---|
| Acceptance 1 | `test_a1_empty_state` |
| Acceptance 2, `finished`, `Item`, "Seen" | `test_a2_*`, `test_new_session_run_*`, `test_seen_*`, `test_reading_*`, `test_view_before_*`, `test_view_at_exactly_*` |
| Acceptance 3, `failed`, "latest prompted run" | `test_a3_failed_item`, `test_failed_detail_*`, `test_killed_run_*`, `test_every_ended_status`, `test_only_the_latest_*`, `test_launched_*` |
| Acceptance 4, `denied`, precedence | `test_a4_*`, `test_failed_wins_over_denied`, `test_denials_of_an_earlier_run_*` |
| Acceptance 5, `approval`, active runs | `test_a5_approval_item`, `test_approval_*`, `test_active_run_*` |
| Acceptance 6, `merge` | `test_a6_merge_item`, `test_merge_*` |
| Acceptance 7, `unshipped` | `test_a7_unshipped_item`, `test_unshipped_*`, `test_inherited_dead_end_*` |
| Acceptance 8, dismissal | `test_a8_*`, `test_dismissal_*`, `test_new_dismissal_*`, `test_dismiss_all_*` |
| Acceptance 9, limits | `test_a9_*`, `test_no_age_limit_*` |
| Acceptance 10 | `test_a10_order`, `test_a10_cap_of_200` (204 sessions with one unshipped edit each) |
| Acceptance 11 | `test_a11_dismiss_errors`, `test_a6_merge_item`, `test_view_is_unchanged` |
| Settings | `test_inbox_notify_setting` |
| Data, export, restore | `test_dismissal_table`, `test_export_and_restore` |

Not covered: Acceptance 12 (the existing suite), the UI section (including the view posted when a visible run
ends, and notifications).

## Ambiguities and gaps in the spec

1. **`finished` detail.** "The last reply's preview" and "the tree node's `last_message_preview`" differ when the
   last message is a prompt: the node's field is the last prompt *or* reply. Reading: the node's field. The test
   has a reply last, so both readings pass.
2. **Cutting at 200 characters** (`failed`, `merge`). Whether `…` is added is not said. Reading: at most 200
   including it, at least 190, a prefix of the full text.
3. **`failed` without an `error` text.** Reading: `detail` is `""`.
4. **"`result_status` other than `success`"** when it is NULL. Reading: NULL is other than `success`.
5. **A prompted run in status `launched`** (opened in a terminal) is neither ended nor active. Reading: no run item.
6. **Merge titles.** Reading: `thread_title` of `GET /api/merges`, without `↳ `.
7. **`2 edits in 1 file`.** Only the all-singular form is given. Reading: each noun follows its own number.
8. **"Newest edit first" in `files`** when a file was edited twice. Reading: its place is that of its newest edit.
9. **`{"all": true}` and the cap.** Reading: it also dismisses the items past the 200 that are returned.
10. **`{"all": false}`.** Reading: 400, as a request without a session id.
11. **`null` for `inbox_notify`.** Reading: 400 ("other types").
12. **Not tested, because the spec gives no answer:** which error wins when several apply (an unknown session with
    kind `approval`); `all` together with `session_id`; `title` and `project` of a session that has no
    `GET /api/sessions` row; an `at` in the future; whether `GET /api/inbox` reads new transcript lines first
    (the tests ingest before they look).

## Fix 1

Written from "1. `unshipped` counts only edits inside a git repository" of `docs/features/review-fixes.md`.

| Point | Tests |
|---|---|
| (a) no item; `?unshipped=` unchanged; missing outside paths; `{"all": true}` records nothing | `test_fix1_a_only_outside_edits_give_no_item` |
| (b) `count`, `detail`, `files`, `at` of the inside edits only | `test_fix1_b_one_inside_one_outside`, `test_fix1_outside_files_take_no_place_in_files` |
| (c) nearest existing ancestor | `test_fix1_c_missing_file_inside_counts` (3 paths) |
| `.git` as a file; the file decides, not the session's cwd | `test_fix1_linked_worktree_counts`, `test_fix1_the_file_decides_not_the_sessions_directory` |
| Dismissal ends at the next counted edit | `test_fix1_dismissal_ends_at_the_next_counted_edit` |
| (d) other rules | `test_fix1_14_days_run_from_the_newest_counted_edit` and the existing `unshipped` tests |

No existing test made an item from a file outside a repository, so none changed. The helper
`assert_unshipped_matches` takes the outside files as an argument and leaves them out.

Not covered: a repository created or deleted after the edit (the spec excludes it); the UI.

Ambiguities:

1. **"Work tree" and "contains `.git`"** differ for a file inside `.git` itself (`.git/hooks/pre-commit`) and for
   an empty or broken `.git`. Not tested. Reading: the literal test, any `.git` entry counts.
2. **Linked work trees and submodules**, where `.git` is a file. Reading: they count; tested for a work tree.
3. **Symlinks** from outside into a repository, or the reverse. The spec does not say whether the path is resolved.
   Not tested.
