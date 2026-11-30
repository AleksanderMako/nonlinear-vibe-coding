# Feature: order sessions by "last interacted", inherited up the tree

Branch: `feat/data-model`. Builds on the drill-down sidebar (README "Navigating
sessions"). Shared spec for the implementer and the black-box tester.

## Definition

`last_interacted_at` of a session is the time of the **last prompt** on it, the
latest of:

1. the timestamp of its last own main-thread prompt in the transcript: a line the
   user typed or sent through the app (role `human`) or a slash command (role
   `command`); for a fork, lines copied from the parent do not count;
2. the start time of the app's last run on it that carried a prompt (fork,
   follow-up, continue, new session), so the session moves as soon as the
   prompt is sent, before the line is in the transcript.

Nothing else counts: not the assistant's replies, tool results or the end of a
run, and not opening the session or a thread in the app. Opening a chat must
not change the order. (Until migration 0004, views and any last message
counted; the `view_event` table is still written, for the record, and reported
as `last_view_at`.)

`effective_last_interacted_at` of a session is the maximum of its own
`last_interacted_at` and the `effective_last_interacted_at` of all its
descendants (forks, forks of forks, to any depth). A parent therefore sits
where its most recently prompted descendant would.

## Required behaviour

- `GET /api/sessions` returns both `last_interacted_at` and
  `effective_last_interacted_at` (epoch seconds, nullable only when nothing is
  known) on every session, and the list is sorted by
  `effective_last_interacted_at` descending (ties by `mtime` descending).
- The sidebar orders every level by `effective_last_interacted_at` descending:
  roots at the top level, children inside a session, and so on. The flat search
  results use the same order.
- Opening a session on the main screen, or opening a thread (chip, nested
  chip, breadcrumb, BACK), does **not** change the order, neither at once nor
  after a reload. A view is still recorded (`POST /api/view`) for the record.
- A headless run started from the app (fork, follow-up, continue, new session)
  moves the session, and every ancestor, to the top of its level as soon as
  the run starts. The end of the run does not move it again.
- New prompt lines ingested from outside the app (a prompt typed in the
  terminal) also move the session and its ancestors up after the next scan.
  Assistant replies and tool results ingested later do not.
- Nothing else about the list changes (titles, counts, drill-down, BACK,
  breadcrumbs, search).
- Views are stored in the data model (a table or columns in the schema via a
  new migration), not in browser storage; they are part of the JSON export and
  restored by recovery like other app data.
- Each session's own and effective timestamps are visible in the sidebar on
  hover (title attribute) or in a small secondary line, so a tester can check
  them.

## Acceptance checks (black-box)

1. Fresh list: for every session, `effective_last_interacted_at >=
   last_interacted_at`, and for every parent `effective >= max(effective of
   children)`; the list is sorted by effective desc.
2. Open a deep fork (depth 2) that is not at the top: the order of every level
   is unchanged, before and after a page reload. `POST /api/view` was sent and
   `last_view_at` moved, `last_interacted_at` did not.
3. Open a thread via a chip: same, no change in order.
4. Start a haiku follow-up on an old thread: its root moves to the top at once
   (the run's `started_at`); when the run ends the times do not change again
   except for the prompt line itself, which has the same time or so.
5. Append a user line to a session transcript in an isolated Claude dir (fake
   tree), trigger `POST /api/ingest`: that session's `last_interacted_at` equals
   the new line's timestamp and its ancestors' effective values follow. Append
   an assistant line with a later timestamp: nothing moves.
6. Views survive: restart the server, order unchanged. Delete the database with
   a valid backup/export present: order restored.
7. `GET /api/health` still `ok`; the test suite passes.

## Deviations (implementation)

Implemented on `feat/data-model` (migrations `0003.last-interacted` and
`0004.prompt-ordering`; interface in `docs/data-model/04-interface.md` → "Last
interacted"). Where the implementation had to choose or differs:

- **Views are recorded by an explicit `POST /api/view {"id","kind"}`**, which the UI
  sends when it opens a session (`main`) or a thread (`thread`), not as a side effect
  of `GET /api/session` / `GET /api/thread`. Since 0004 a view is only a record: it
  changes `last_view_at` in the response, not the order, and the UI no longer reloads
  the list after it.
- **What counts as a "prompt"**: main-thread entries with role `human` or `command`,
  own lines only. Hidden user-side lines (meta), assistant replies, tool results,
  system events, attachment/context lines and subagent transcripts do not count, so a
  session's `last_interacted_at` is usually earlier than its `mtime`.
- **Runs**: only runs with a prompt (`run.prompt_id` set) count, by `started_at`.
  "Open in terminal" creates a run without a prompt and does not count; prompts typed
  there count once ingested.
- **Displayed time**: the secondary line of a sidebar item now shows the effective
  time (it showed `mtime` before), plus `(own <time>)` when a descendant is newer, so
  the shown time matches the order. Exact values are in the hover tooltip and in the
  `data-last-interacted-at` / `data-effective-last-interacted-at` attributes.
- **Extra list refreshes**: besides after a run start, the list also reloads when a
  watched run ends (titles and counts) and when the window regains focus (picks up
  terminal use after the background scan). There is no timer.
- A session with nothing known (e.g. a thread created with launch `none` and never
  opened) has `null` for both fields and sorts after all others.
