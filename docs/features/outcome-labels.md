# Outcome labels

Status: implemented (2026-12-05). Builds on forks (README "Navigating sessions"), the tree view
(`docs/features/tree-view.md`) and merge back (`docs/features/merge-back.md`).

## Problem

A tree of threads grows faster than it is pruned. A session with six threads has several
that went nowhere, one whose answer was taken, and one or two still worth returning to, and
nothing in the sidebar or the tree tells them apart: every card has the same weight, dead
ends share titles with live threads, and the only way to know is to open each one. The
same is true of a Linear board without a status column or a repository with no branch
cleanup: the structure is right, the state is missing.

## Feature

An **outcome label** on any session (threads are the common case, roots are allowed):

| label      | meaning                                                            |
|------------|--------------------------------------------------------------------|
| `open`     | the default: no judgment yet                                       |
| `adopted`  | its result was taken (into the parent, into the code, into a plan) |
| `dead_end` | it went nowhere; keep it, but it is finished                       |

One click sets it, with an optional short note (why). Dead ends are **dimmed** in the
sidebar, in the tree and among a transcript's thread chips, and a **hide dead ends** toggle
removes them from the sidebar and the tree entirely. Adopted threads carry an `adopted`
tag. A dead end's descendants are dead ends too, unless they carry their own label.

Merging ties in both ways:

- when a merge **is used** (the parent's next prompt carries it; see merge-back "Delivery"),
  the thread it came from becomes `adopted` automatically, unless the user already labelled
  that thread themselves; an automatic label never overrides a user's label;
- labelling a thread `dead_end` **dismisses its pending merges** (nothing of a dead end is
  sent to the parent later), in the same transaction, and the reply says which.

### Rules (normative)

1. **State is an append-only history.** Every change is one event; the current label of a
   session is its latest event; a session with no event, or whose latest event is `open`,
   has **no label** (`label` is `null` in the API, `outcome` is `"open"`). Setting the
   label to its current value again appends another event (the note may differ).
2. **Effective outcome.** `outcome` of a session is its own label when it has one; else
   `"dead_end"` when any ancestor (parent, grandparent, … via `fork.parent_session_id`)
   has the label `dead_end`; else `"open"`. `adopted` does not propagate. An own label
   always wins over inheritance (an `adopted` thread under a dead-end parent is `adopted`).
   `outcome_inherited` is true exactly when the outcome comes from an ancestor.
3. **Note.** Optional; a string of at most 500 characters, stored only with `adopted` /
   `dead_end` (with `open` it is ignored and stored as null); leading and trailing
   whitespace stripped; an empty string is null.
4. **Who set it.** Events made through the API are `set_by = 'user'`. The merge hook makes
   `set_by = 'auto'` events with `reason = 'merge_used'` and the merge's id. An auto event
   is made only when the thread's latest event is absent, `open`, or itself `auto`. A later
   user event replaces it like any other (history keeps both).
5. **Dead end dismisses merges.** `POST /api/label` with `dead_end` dismisses every
   `pending` merge whose `thread_session_id` is the labelled session (`status = 'dismissed'`,
   `dismissed_at` set), in the same transaction as the event, and returns their ids in
   `dismissed_merges` (empty list when none). Merges in other states are untouched. `adopted`
   and `open` dismiss nothing. The thread's `merges` object (merge-back) reflects the
   dismissal immediately.
6. **No other side effects.** A label changes no ordering (last-interacted, tree sibling
   order, sidebar order), no title, no run, no transcript, and nothing in `~/.claude`.
7. **Any session.** Roots and threads alike; a session the app only detected (no fork
   row) too. Unknown session ids are 404.

### Data

Migration `forks/migrations/0010.outcome-labels.sql` (`PRAGMA user_version = 10`), a new
table only (no `ALTER TABLE` on existing STRICT tables, see lean-fork's note):

```
session_label_event
    event_id    INTEGER PRIMARY KEY
    session_id  TEXT NOT NULL                       -- soft ref session(session_id), like merge
    label       TEXT NOT NULL CHECK (label IN ('open', 'adopted', 'dead_end'))
    note        TEXT CHECK (note IS NULL OR length(note) <= 500)
    set_by      TEXT NOT NULL CHECK (set_by IN ('user', 'auto'))
    reason      TEXT                                -- auto only: 'merge_used'
    merge_id    INTEGER                             -- auto only: soft ref merge(merge_id)
    set_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    CHECK (label <> 'open' OR note IS NULL)
    CHECK ((set_by = 'auto') = (reason IS NOT NULL))
STRICT; index session_label_event_session ON (session_id, event_id)
```

View `v_session_label`: one row per session that has at least one event, with the latest
event's `event_id, session_id, label, note, set_by, reason, merge_id, set_at`.

`v_app_tables` is redefined to include `session_label_event` (as `0009.commit-link.sql` did
for its tables), so export, purge and health keep covering app data.

### Interface

Shared shape, the **label object**:
`{"value": "adopted"|"dead_end", "note": <string|null>, "set_by": "user"|"auto", "set_at": <epoch seconds>}`
or `null` (no label). Beside it, always: `"outcome": "open"|"adopted"|"dead_end"` and
`"outcome_inherited": <bool>`.

- `POST /api/label` body `{"id": <session id>, "label": "adopted"|"dead_end"|"open", "note": <string, optional>}`.
  200: `{"ok": true, "id", "label", "outcome", "outcome_inherited", "previous": <outcome before the call>,
  "event_id", "dismissed_merges": [<merge_id>, …]}`.
  400 `"id is required"` when `id` is missing or not a session id (UUID shape);
  404 `"unknown session"`; 400 `"label must be one of adopted, dead_end, open"` for a
  missing or other value; 400 `"note must be a string of at most 500 characters"` when
  `note` is present and not a string, or longer than 500 characters after stripping.
  Nothing is written on any error.
- `GET /api/label?id=<session id>` → `{"id", "label", "outcome", "outcome_inherited",
  "inherited_from": <ancestor session id|null>, "history": [<event>, …]}` where an event is
  `{"event_id", "label", "note", "set_by", "reason", "merge_id", "set_at"}`, newest first;
  `inherited_from` is the nearest dead-end ancestor when `outcome_inherited`, else null.
  400 / 404 as above.
- **Where the label appears** (every object below carries `label`, `outcome` and
  `outcome_inherited`):
  - `GET /api/sessions` rows;
  - tree nodes of `GET /api/tree`;
  - `GET /api/thread` (top level, beside `fork`, `merges`, `usage`);
  - `GET /api/session` (top level);
  - the thread chips (`forks` arrays of `/api/session` and `/api/thread`) carry `outcome` only.
- **Counts for parents.** `/api/sessions` rows and tree nodes also carry
  `"thread_outcomes": {"open": n, "adopted": n, "dead_end": n}` over the session's **direct**
  children by their effective outcome (zeros when it has none).
- **Merge hook.** After `POST /api/continue` or `POST /api/thread/ask` on a parent consumes
  pending merges (merge-back "Delivery"), each consumed merge's thread gets its auto
  `adopted` event under rule 4, in the same transaction as the prompt. `GET /api/label` on
  the thread then shows `set_by: "auto"`, `reason: "merge_used"`, `merge_id`.
- `GET /api/health` keeps working; the `migrations` list ends with `0010.outcome-labels`.
- Export (`python -m forks export`) includes `session_label_event`; purge still runs.

### UI (`static/index.html`)

- **Tags** next to the lean / merge tags on sidebar rows, tree cards and the main header:
  `adopted` (acid outline) and `dead end` (muted outline, with `↑` and a hover naming the
  ancestor when inherited); hover shows the note, who set it (`you` / `auto · merged`) and
  when. The far-mode card (`.tc-big`) shows the dead-end dot.
- **Dimming**: `dead_end` outcome dims the sidebar row and the tree card (opacity about
  .4, full on hover) and the transcript's thread chips of that thread.
- **Label control**: `Label ▾` in the thread panel header beside `Merge ▾`, and in every
  tree card's action row (roots included); the menu offers `adopted` / `dead end` / `open`,
  an optional note field, and reports the result on the card status / the thread note line
  (`✓ adopted`, `✓ dead end · 1 pending merge dismissed`, `✓ open`). After `adopted` on a
  thread with no merge yet, the report adds `· merge it into the parent?` with the Merge
  control still beside it (no automatic merge).
- **Hide dead ends**: a toggle in the sidebar header and in the tree toolbar, one shared
  setting in `localStorage` (`hideDeadEnds`), default off. When on, sessions whose
  `outcome` is `dead_end` are not listed in the sidebar (their children neither, since
  they inherit) and not drawn in the tree (the parent's card shows `n hidden` in its
  meta). The sidebar's `N threads ›` count counts the visible ones and the parent's row
  shows the dead-end count as `(2 dead)` when there are any.
- The sidebar's search still finds dead ends (flat search is unaffected by the toggle).

## Acceptance

1. **Set and read.** On the fixture (A root; C and D app forks of A at line 6; B a detected
   fork of A), `POST /api/label {id: C, label: "dead_end", note: " dup of D "}` → 200 with
   `previous: "open"`, `label.value "dead_end"`, `label.note "dup of D"`, `set_by "user"`,
   `outcome "dead_end"`, `outcome_inherited false`, `dismissed_merges []`; `/api/sessions`
   row C, tree node C, `/api/thread?id=C` and `/api/session?id=C` all carry the same label
   and outcome; A's row and node carry `thread_outcomes {open: 2, adopted: 0, dead_end: 1}`
   (B, D open; C dead); `GET /api/label?id=C` history has one event; a second
   `POST` with `adopted` appends a second event (history length 2, newest first), and
   `previous` is `"dead_end"`.
2. **Open clears.** `POST {id: C, label: "open", note: "x"}` → `label null`, `outcome "open"`,
   the event stored with `note null`; `/api/sessions` row C has `label null`.
3. **Inheritance.** Fork a thread from C (a grandchild of A); label C `dead_end`: the
   grandchild's `outcome` is `dead_end` with `outcome_inherited true` and
   `GET /api/label` says `inherited_from: C`, while its `label` is null; label the
   grandchild `adopted`: its outcome is `adopted`, not inherited; set it back to `open`:
   inherited `dead_end` again; set C to `open`: the grandchild is `open`. Labels on A
   (a root) work the same way and propagate to C, D and the grandchild.
4. **Dead end dismisses merges.** Create a verbatim merge of thread C into A (merge-back
   `POST /api/merge`), then label C `dead_end`: the reply's `dismissed_merges` holds that
   merge id, `GET /api/merges?id=A` shows it `dismissed` with `dismissed_at`, A's
   `merges.pending` is 0, and the next `POST /api/continue` on A sends the user's text
   unchanged (no merged block). A merge already `used` is untouched by a later `dead_end`.
5. **Merge adopts.** Create a merge of C into A and send a prompt on A: C's label becomes
   `adopted` with `set_by "auto"`, `reason "merge_used"`, `merge_id` = that merge, in
   `/api/sessions`, the tree and `GET /api/label`. If C was labelled `dead_end` by the user
   first, the merge is dismissed by rule 5 and nothing is sent, so nothing changes. If the
   user labels C `adopted` with a note before the merge is used, the auto event is **not**
   written (history length stays 1, the note survives). If C had an earlier auto `adopted`
   and a new merge is used, a second auto event is written.
6. **Validation.** Missing id → 400 "id is required"; a UUID that is no session → 404
   "unknown session"; label missing or `"parked"` → 400 "label must be one of adopted,
   dead_end, open"; note of 501 characters, or a number → 400 "note must be a string of at
   most 500 characters"; a 500-character note is accepted; after every error the history is
   unchanged and no merge was dismissed. A body that is not a JSON object → 400.
7. **No side effects.** Labelling does not change `effective_last_interacted_at`,
   `last_interacted_at`, the sidebar order, titles, the tree's `children` order, the
   transcript file's size, or any `run` row.
8. **Schema.** `PRAGMA user_version` is 10; `session_label_event` is STRICT with the columns
   above; the CHECK constraints reject `open` with a note and `auto` without a reason;
   `v_session_label` shows the latest event per session; `SELECT name FROM v_app_tables`
   includes `session_label_event`; `python -m forks export` output includes the table.
9. **Health.** `/api/health` reports the migrations list ending in `0010.outcome-labels`.
10. Suite passes.

## Implementation

Files:

- `forks/migrations/0010.outcome-labels.sql`: `session_label_event` (STRICT, the columns and CHECKs above),
  the `session_label_event_session` index, `v_session_label` (the row whose `event_id` is the session's
  max), `v_app_tables` redefined with `session_label_event` appended (DROP VIEW + CREATE VIEW as in 0009),
  `PRAGMA user_version = 10`, `-- depends: 0009.commit-link`. A new table only.
- `forks/labels.py`: everything label-specific. `set_label` (`POST /api/label`: validation, the event,
  rule 5's dismissal in the same `db.write`), `detail` (`GET /api/label`), `Outcomes` (loads
  `v_session_label` and the `fork` parents once: `of(sid)` gives `label` / `outcome` /
  `outcome_inherited`, `dead_ancestor(sid)` the nearest ancestor whose own label is `dead_end`,
  `thread_outcomes(sid)` the direct-children counts), `auto_adopt` (rule 4).
- `forks/actions.py` (`ask`): `labels.auto_adopt(conn, merged)` right after `merge.mark_used`, inside the
  prompt's transaction; a failure before or inside it writes nothing.
- `forks/repo.py`: one `Outcomes` per call in `list_sessions`, `tree`, `chips`, `session_view`,
  `thread_view` (two queries regardless of the number of sessions); the fields as in "Interface".
- `forks/db.py`: the export also collects session ids from `session_label_event`, and
  `session_label_event` is restored (after `view_event`) like the other app tables.
- `server.py`: `GET /api/label`, `POST /api/label`; errors through the usual mapping.
- `static/index.html`: `outcomeTag` (sidebar rows, tree card meta, main header `#usage`, thread panel usage
  line), `.dead` dimming (rows, cards, chips; opacity .4, 1 on hover), `labelCtl` (thread panel header
  `#threadLabel` beside `Merge ▾`, every tree card's action row), `hideDead` / `setHideDead` (localStorage
  `hideDeadEnds` = `"1"` / `"0"`, buttons `#sideHideDead` and `#tvHideDead`), `treeVisible` (filters the
  tree's nodes before layout).
- Tests: only pinned numbers changed (the migration lists in `test_migrations.py`,
  `test_machine_identity.py` and the health check in `test_merge.py`; object counts +1 table, view and
  index; `user_version` 10 in `test_migrations.py` and `test_fixes.py`).

Choices where the spec left room:

- `id` validation: anything that is not a string matching the lowercase UUID pattern
  (`paths.UUID_RE`) is 400 `id is required`, checked before the 404 and before `label` / `note`
  (the errors are checked in the spec's order: id, existence, label, note).
- `note: null` counts as present and not a string (400), as rule text reads; omit the key for no note.
  A note longer than 500 characters before stripping but not after is accepted.
- `previous` is the effective outcome just before the event (so an inherited dead end reports
  `"dead_end"`).
- `dismissed_merges` are ordered by `merge_id`; dismissal uses the event's transaction and `db.now_iso()`.
- Rule 4 is decided per used merge, in `merge_id` order, inside the transaction: the auto event is skipped
  when the thread's latest event is a `user` event other than `open`.
- `thread_outcomes` counts every fork row whose `parent_session_id` is the session (detected forks
  included), also children that are not listed in the sidebar (no title / no messages yet).
- Export / restore: `session_label_event` rows are restored with their ids; `merge_id` stays a soft
  reference (merges are not exported, as decided in merge back).
- UI, sidebar: the `(n dead)` count and the visible-only `N threads ›` apply while dead ends are hidden;
  with the toggle off dead ends are listed (dimmed) and counted. A dead end opened anyway (from search)
  lists all its threads as a level, since they would otherwise all be hidden by inheritance.
- UI, tree: the root is always drawn, even when it is a dead end (otherwise nothing could be laid out);
  a hidden node hides its whole subtree (an `adopted` grandchild of a hidden dead end is not drawn: its
  parent is missing). Children arrays only reference drawn nodes; the parent's meta shows `n hidden`, the
  toolbar count adds `· n dead ends hidden`. Toggling neither flashes cards nor reloads the sidebar.
- UI, inherited tag: the hover names the nearest dead-end ancestor found in the sidebar rows / tree nodes
  (list rows do not carry `inherited_from`).
- UI, `· merge it into the parent?` is added when the thread has no `pending` or `used` merge into its
  parent (`GET /api/merges` on the parent); dismissed merges do not count.
- UI, after a label the sidebar, the tree, the main transcript (its refresh key now includes the chips'
  outcomes and the session's label) and the thread panel are refreshed.

## Verification

- `.venv/bin/python -m pytest -q --ignore=tests/test_labels_blind.py`: 207 passed (no new tests by the
  implementer; `tests/test_labels_blind.py` is written separately from this spec).
- Scratch server (copy of the test fixtures, port 8798): acceptance 1 by curl (C `dead_end` with
  `" dup of D "` → note `"dup of D"`, `previous "open"`; A's row `thread_outcomes {open: 2, adopted: 0,
  dead_end: 1}`; chips of A carry `outcome`); the four validation messages; a verbatim merge of C into A
  dismissed by `dead_end` (`dismissed_merges [1]`, `dismissed_at` set); a merge of D used by
  `POST /api/continue` → D `adopted`, `set_by auto`, `reason merge_used`, `merge_id 2`; health ends in
  `0010.outcome-labels`; `python -m forks export` includes the table.
- Browser: sidebar tags (`dead end` / `adopted` with hovers), dimmed row, `Hide dead ends` removing C,
  `2 threads` and `(1 dead)` on A's row; tree with the toggle on (C not drawn, A's meta `1 hidden`,
  toolbar `· 1 dead end hidden`) and off (C dimmed, 3 links); the root card's `Label ▾` → note → `dead end`
  (`✓ dead end`, children dimmed, `↑ dead end` naming the root, far-mode dot); the thread panel's
  `Label ▾` (`✓ adopted`, and `✓ adopted · merge it into the parent?` for a thread without a merge); the
  main header tag; chips undimmed after relabelling; no console errors.
