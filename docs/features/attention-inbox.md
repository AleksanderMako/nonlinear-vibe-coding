# Attention inbox

Later changes are in `docs/features/review-fixes.md`; where the two disagree, that file wins.

Status: implemented (2026-12-29); implementation notes at the end. Roadmap item 2.
Builds on runs (`run`), views (`POST /api/view`, `view_event`), permission approval
(`docs/features/permission-approval.md`), merge back (`docs/features/merge-back.md`) and the
commit link (`docs/features/commit-link.md`).

## Problem

What needs the user is spread over every family: a reply that finished in a thread nobody is
looking at, a run waiting for an approval, a failed run, a merge queued on a parent, edits
that never reached a commit. Each is visible only on its own session.

## Feature

One list across all sessions, a count in the sidebar header, and optionally a system
notification. Every entry opens its session.

## Items

At most one item per session and kind. `now` is the time of the request.
"The latest prompted run" of a session is its newest `run` row with a `prompt_id`; it has
"ended" when its status is `succeeded`, `failed`, `lost`, `killed` or `launch_failed`.
"Seen" means a `view_event` of the session (either kind) at or after the run's `ended_at`.

| kind | the session has an item when | `at` | `count` | `detail` |
|---|---|---|---|---|
| `approval` | it has pending permission requests (after settling, as `GET /api/permissions` does) | `created_at` of the oldest | pending requests | `<tool_name>: <summary>` of the oldest |
| `failed` | its latest prompted run ended as `failed`, `lost`, `killed` or `launch_failed`, with `result_status` other than `success`; not seen | the run's `ended_at` | 1 | the `error` text `GET /api/session` reports, at most 200 characters |
| `denied` | its latest prompted run ended, is not a `failed` item, and `deniedCount` + `permissions.timed_out` > 0; not seen | the run's `ended_at` | that sum | `<d> denied, <t> timed out` |
| `finished` | its latest prompted run ended and is neither a `failed` nor a `denied` item; not seen | the run's `ended_at` | 1 | the last reply's preview (the tree node's `last_message_preview`), or `""` |
| `merge` | it has pending merges into it (`merges.pending` > 0) | `created_at` of the newest | pending merges | the merged threads' titles, newest first, joined with `, `, at most 200 characters |
| `unshipped` | `GET /api/commits?unshipped=<id>` lists edits to files inside a git work tree (only those count here), no run is active on it, and its own outcome label is not `dead_end` | the newest `called_at` of those edits | those edits | `<n> edits in <k> files not in any commit` (`1 edit in 1 file …` in the singular) |

A session's run gives exactly one of `failed`, `denied`, `finished`. A user's own deny
(`permissions.denied`) does not make a `denied` item.

Limits and hiding:

- `failed`, `denied`, `finished`, `unshipped`: only when `at` is within the last 14 days.
- `failed`, `denied`, `finished`, `unshipped` are hidden while a dismissal of that session and
  kind exists with `dismissed_at` ≥ the item's `at`. A newer run, or a newer unshipped edit,
  brings the item back.
- `approval` and `merge` describe a state: they end when the state ends and cannot be
  dismissed.
- A run still active (`starting`, `running`, `orphaned`) gives no `failed` / `denied` /
  `finished` item: the session's item for the previous run is gone once a new run started.

Order: by kind in the order `approval`, `failed`, `denied`, `merge`, `finished`,
`unshipped`; inside a kind `at` descending, ties by session id. At most 200 items are
returned; `count` and `counts` are of all items.

## Data

Migration `0013.attention-inbox` (depends on `0012.permission-approval`;
`PRAGMA user_version = 13`). One new STRICT table, app data (in the export and its restore):

`inbox_dismissal (session_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('failed',
'denied', 'finished', 'unshipped')), dismissed_at TEXT NOT NULL, PRIMARY KEY (session_id,
kind))`. A new dismissal of the same session and kind replaces the row.

## Settings

| key | values | default |
|---|---|---|
| `inbox_notify` | `true` / `false` | `false` |

Through `POST /api/settings`; 400 for other types.

## Interface

`Item` = `{"kind", "session_id", "root_id", "parent_id"|null, "title", "project", "at",
"count", "detail", "dismissable": bool, "files": [paths]}`. `at` is epoch seconds. `title`
and `project` as on the session's `GET /api/sessions` row. `root_id` is the root of the
session's fork family. `files` is `[]` except for `unshipped`: the distinct `file_path`s of
the counted edits, newest edit first, at most 5.

| call | request | response |
|---|---|---|
| `GET /api/inbox` | | `{"count": n, "counts": {"approval": n, "failed": n, "denied": n, "merge": n, "finished": n, "unshipped": n}, "items": [Item]}`. All six keys are always present. |
| `POST /api/inbox/dismiss` | `{"session_id", "kind"}` | `{"ok": true, "count": <inbox count afterwards>}`. Records the dismissal at `now` whether or not such an item exists. 400 `"kind cannot be dismissed"` for `approval` and `merge`; 400 for an unknown or missing kind; 400 for a malformed or missing session id; 404 for an unknown session. |
| `POST /api/inbox/dismiss` | `{"all": true}` | the same response; dismisses every dismissable item currently in the inbox. |
| `POST /api/view` | unchanged | unchanged. A view of a session is what marks its run as seen. |

## UI

- Sidebar header: an **Inbox** control with the count (hidden at 0). It opens a panel listing
  the items grouped by kind, each with the session title, project, detail, age, and a ×
  on dismissable items; "Dismiss all" at the top.
- Clicking an item opens that session on the main screen like a sidebar click (which posts
  the view), scrolled to its end, where the reply, the error, the approval box or the
  composer's merge strip is. For `unshipped` the item shows its files.
- A session that is open when its run ends is seen if the page is visible
  (`document.visibilityState`) and focused (`document.hasFocus()`): the UI then posts
  `POST /api/view` for it. Otherwise it posts the view when the user comes back to the page
  with the session still open. While the tree covers the main screen a session does not
  count as open.
- The inbox is read at least every 5 s while the page is visible.
- With `inbox_notify` on: when an `approval`, `failed`, `denied` or `finished` item appears
  that the page had not seen before and the page is hidden or not focused, a system notification
  (Web Notifications; asked for on turning the setting on) with the session title and the
  detail. Where notifications are unavailable nothing happens. The toggle is in the panel.

## Acceptance

1. An empty state gives `count` 0, all six `counts` at 0 and no items.
2. A prompted run that succeeds gives a `finished` item with the fields above; `POST
   /api/view` of the session removes it; a later run brings a new one.
3. A run that exits with an error gives `failed` (not `finished`) with the error text.
4. A finished run with CLI denials or timed-out approvals gives `denied` with the right
   `count` and `detail`; a user's own deny alone gives `finished`.
5. While a run waits on an approval the session has an `approval` item and no run item;
   answering removes it.
6. A pending merge gives a `merge` item on the parent; using or dismissing the merge
   removes it; `POST /api/inbox/dismiss` on it is 400.
7. A session with unshipped edits gives an `unshipped` item matching the edits of
   `GET /api/commits?unshipped=` that are inside a git work tree; not while a run is active on it; not when it is labelled
   `dead_end`.
8. Dismissal hides `failed`, `denied`, `finished` and `unshipped`; a newer run or a newer
   unshipped edit brings the item back; `{"all": true}` empties everything dismissable.
9. Items older than 14 days of the four limited kinds are not listed.
10. Order and the 200 cap hold; `count` equals the sum of `counts`.
11. Every documented status code is returned.
12. The existing test suite passes; the only edits to it are the values that pin the latest
    migration.

## Implementation notes

- `forks/inbox.py` computes everything on read from the existing functions: `permissions.pending` / `count`,
  `merge.pending`, `repo.denials`, `repo.run_error` and `repo.last_message` (split out of `activity` and `tree`),
  `commits.unshipped`. It holds no provider-specific code.
- Cost: only sessions with an entry in the last 14 days are examined for edits (`commits.unshipped_since`), only unseen
  runs of that window for denials, and previews and files are read only for the items returned.
- A run is marked ended just before its last transcript lines are ingested, so runs that ended in the last 10 s are
  tailed first; otherwise a `denied` run could show as `finished` for a moment.
- `failed` takes its text from the latest prompted run. `GET /api/session` reads the latest run of any kind, so the two
  differ when the session was opened in a terminal after the failure.
- `detail` of `failed` and `merge` is cut at 200 characters without an ellipsis.
- `finished` shows the tree's preview as it is: when the run left no reply, that is the prompt.
- A session without a transcript yet is named by its first prompt (then its short id), its project is its run's cwd.
- `{"all": true}` also covers items beyond the 200 returned.
- UI: the panel takes the place of the session list. Seen on run end covers the main screen and the thread panel,
  not cards of the tree. Items present at page load do not notify. While the page is hidden the inbox is read only
  when notifications are on.
