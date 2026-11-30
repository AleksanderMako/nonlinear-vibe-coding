# Feature: order sessions by "last interacted", inherited up the tree

Branch: `feat/data-model`. Builds on the drill-down sidebar (README "Navigating
sessions"). Shared spec for the implementer and the black-box tester.

## Definition

`last_interacted_at` of a session is the latest of:

1. the timestamp of its last main-thread message in the transcript (own
   messages only; for a fork, messages copied from the parent do not count);
2. the start or end time of the app's last run on it (any status);
3. the last time the user opened it on the main screen or opened it as a
   thread in the app (a "view"). Views are recorded by the app in the database
   when a session or thread is opened; they survive restarts.

`effective_last_interacted_at` of a session is the maximum of its own
`last_interacted_at` and the `effective_last_interacted_at` of all its
descendants (forks, forks of forks, to any depth). A parent therefore sits
where its most recently touched descendant would.

## Required behaviour

- `GET /api/sessions` returns both `last_interacted_at` and
  `effective_last_interacted_at` (epoch seconds, nullable only when nothing is
  known) on every session, and the list is sorted by
  `effective_last_interacted_at` descending (ties by `mtime` descending).
- The sidebar orders every level by `effective_last_interacted_at` descending:
  roots at the top level, children inside a session, and so on. The flat search
  results use the same order.
- Opening a session on the main screen, or opening a thread (chip, nested
  chip, breadcrumb, BACK), records a view and moves that session, and every
  ancestor, to the top of its level on the next list render. The list is
  re-rendered after the view is recorded, so the effect is visible without a
  reload.
- A headless run started from the app (fork, follow-up, continue, new session)
  updates ordering as soon as the run starts.
- New transcript lines ingested from outside the app (a session used in the
  terminal) also move the session and its ancestors up after the next scan.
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
2. Open a deep fork (depth 2) that is not at the top: after opening, it is
   first among its siblings, its parent is first among its siblings, and the
   root is first among roots. Reload the page: the order persists.
3. Open a thread via a chip: same effect as opening the session.
4. Start a haiku follow-up on an old thread: its root moves to the top at once.
5. Append a user line to a session transcript in an isolated Claude dir (fake
   tree), trigger `POST /api/ingest`: that session's `last_interacted_at` equals
   the new line's timestamp and its ancestors' effective values follow.
6. Views survive: restart the server, order unchanged. Delete the database with
   a valid backup/export present: order restored.
7. `GET /api/health` still `ok`; the test suite passes.

## Deviations (implementation)

Implemented on `feat/data-model` (migration `0003.last-interacted`; interface in
`docs/data-model/04-interface.md` → "Last interacted"). Where the implementation
had to choose or differs:

- **Views are recorded by an explicit `POST /api/view {"id","kind"}`**, which the UI
  sends when it opens a session (`main`) or a thread (`thread`), not as a side effect
  of `GET /api/session` / `GET /api/thread`. Reason: the UI polls those GETs every
  1.5–2 s while a run is going, which would turn "opened" into "is open". A tester
  using curl only must call `POST /api/view` to simulate opening.
- **What counts as a "message"**: main-thread entries with role `human`, `assistant`,
  `tool_result`, `command`, `task_notification` or `compact_summary`. System events
  (hook summaries, turn durations), attachment/context lines, meta lines and subagent
  transcripts do not count, so a session's `last_interacted_at` can be earlier than its
  `mtime` (which includes those lines).
- **Displayed time**: the secondary line of a sidebar item now shows the effective
  time (it showed `mtime` before), plus `(own <time>)` when a descendant is newer, so
  the shown time matches the order. Exact values are in the hover tooltip and in the
  `data-last-interacted-at` / `data-effective-last-interacted-at` attributes.
- **Extra list refreshes**: besides after a view and a run start, the list also
  reloads when a watched run ends (its end time counts) and when the window regains
  focus (picks up terminal use after the background scan). There is no timer.
- A session with nothing known (e.g. a thread created with launch `none` and never
  opened) has `null` for both fields and sorts after all others.
