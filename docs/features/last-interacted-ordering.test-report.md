# Test report: order sessions by "last interacted" (black-box)

Spec: `docs/features/last-interacted-ordering.md` (incl. Deviations). Branch `feat/data-model`
(verified with `git branch --show-current`). Tester read only the spec, `docs/data-model/00-brief.md`,
`docs/data-model/04-interface.md`, `README.md`, `run.sh`. No source, tests, static files or git history read.
Date: 2026-11-30.

## Environment

| Instance | How | Data |
|---|---|---|
| real, read-only | `.venv/bin/python server.py --port 8801` | real DB `~/Library/Application Support/claude-session-forks/forks.db`, real `~/.claude`; only GETs were made |
| scratch | `server.py --port 8802` with `CLAUDE_FORKS_HOME`, `CLAUDE_FORKS_CLAUDE_DIR`, `CLAUDE_FORKS_LEGACY_DIR` in the scratchpad (`.../scratchpad/tester-a/{home,fakeclaude,legacy}`) | hand-built fake Claude dir: 4 roots R1..R4 (Nov 1/10/15/20), cwd `.../tester-a/fwork` |
| browser | Playwright (Chromium, 1280x720) against 8802 | |

Scratch tree built through the app: forks A and A2 of R1 (`POST /api/fork`, `launch: "none"`), B1 and B2 of A
(depth 2), fork E of R2 (inherited-only), plus an external prefix copy of R3 (detected fork). Own lines were
appended to the fork transcripts with chosen timestamps, then `POST /api/ingest`.

`claude` in the scratch env runs with `CLAUDE_CONFIG_DIR=<fake dir>` and is therefore "Not logged in": runs
there start, record a run row and fail within ~0.6 s (no cost). No real haiku run was made (see "Could not verify").

## Results per acceptance check

| # | Check | Result | Evidence (summary) |
|---|---|---|---|
| 1 | Fresh list invariants | PASS | Real list (99 sessions, depths 0-3): all have both fields; 0 nulls; 0 violations of effective >= own, parent effective >= max child effective, effective == max(own, children effective), sort by effective desc / mtime desc. Same script on the scratch list after every step: 0 violations. |
| 2 | Open depth-2 fork not at top; reload persists | PASS | Before: B1 2nd under A (B2 first), A 2nd under R1 (A2 first), R1 4th of roots. Opened B1 via filter search in the UI → `POST /api/view {B1, main}` then `GET /api/sessions`. BACK: A level shows B1 first; BACK: R1 level shows A first; BACK: roots show R1 first. Page reload: same order. |
| 3 | Open thread via chip | PASS | On R1 main screen, A2 below A. Click chip "Fork A2 question" → `view_event (A2, thread)`, sidebar re-rendered without reload: A2 first. Nested chip "Fork B2 deep" inside thread A → `(B2, thread)`; API: B2 first under A, A first under R1, R1 first of roots. Thread BACK → `(A, thread)`. |
| 4 | Run start updates ordering at once | PASS (with failing runs; real haiku run not done) | `POST /api/thread/ask` on the old thread "Root three" (child of 4th root): response returned, the immediately following `GET /api/sessions` showed the thread's own = run `started_at` (1796066891.086) and its root moved from 4th to 2nd root (the only root above it carried a deliberately future-dated line). After the run ended its end time (…891.671) was used. UI: Send in the main composer issued `/api/continue` followed by `/api/sessions`. |
| 5 | Terminal line + ingest | PASS | Appended a user line `2026-11-30T21:00:00Z` to depth-2 fork B2, `POST /api/ingest` → B2 own = 1796072400.0 (exact), A and R1 effective = 1796072400.0. Earlier: appended lines to A (own = last line 1793880010.0) with R1 effective following. Then appended a `system` (turn_duration), an `isMeta` user line and an `attachment` line with later timestamps → own unchanged (mtime moved, as the Deviations say). Rewriting B2's file to drop those lines → re-ingested, values fell back. |
| 6 | Views survive restart / recovery | PASS | SIGTERM + restart: list identical (diff). Deleted `forks.db*` with backup present → `recovery.state: "backup"`, 17/17 `view_event` rows, list identical. Backups moved aside, DB deleted, export only → `recovery.state: "fresh"` with `export_restore`, 17/17 `view_event` rows, list identical. Export JSON `tables.view_event` has 17 rows. |
| 7 | Health ok; test suite passes | PARTIAL | `GET /api/health` → `ok: true`, integrity ok, both FTS ok, 0 FK violations (scratch and real). Test suite: NOT RUN (execution was blocked by the session's permission classifier). |

Extra checks:

| Check | Result | Evidence |
|---|---|---|
| Inherited-only fork (null own, sorts last) | PASS | Forks A, A2, E right after `launch: "none"`: `last_interacted_at`/`effective` `null`, listed after all others (and after older sessions with values). After a view, E got own = view time and its parent R2 followed. |
| Session with no runs or views | PASS | R3/R4: own = timestamp of last assistant line (e.g. 2026-11-20T10:02:30Z = 1795168950.0). |
| `GET /api/session` / `GET /api/thread` do not record views | PASS | After both GETs on A: no `view_event`, values still `null`. |
| `POST /api/view` bad kind | PASS | `{"kind":"bogus"}` → 400 `kind must be 'main' or 'thread'`. |
| `POST /api/view` unknown id | PASS | → 404 `unknown session`. Invalid JSON → 400. `GET /api/view` → 404. |
| Response shape of `POST /api/view` | PASS | returns `ok,id,kind,viewed_at,last_message_at,last_run_at,last_view_at,last_interacted_at,effective_last_interacted_at` as documented. |
| UI breadcrumb (sidebar) | PASS | From B1 level, R1 pushed to 3rd root by API views on R4/R2; clicking crumb "Root one oldest" → `(R1, main)`; BACK to roots: R1 first. |
| UI BACK (sidebar) | PASS | Each BACK into a session level records `(session, main)` (A, R1); BACK to the roots level records nothing. |
| Hover tooltip / attributes | PASS | Items carry `data-id`, `data-last-interacted-at`, `data-effective-last-interacted-at`; `title` = `last interacted: <local time>\neffective (incl. threads): <local time>`; secondary line `15 Nov 11:02 (own 15 Nov 11:01)` when a descendant is newer. |
| Flat search order | PASS | Filter "Fork": A2, B2, A, B1 = effective desc, B2 before A on the effective tie by mtime. Selecting a result clears the filter and drills down. |
| Regressions: drill-down, BACK, breadcrumbs, thread crumbs, chips, search API, health | PASS | Thread crumbs `[Root one oldest, Fork A question]`; chips `(5,1),(5,2)`; `/api/search` works; health ok. |

## Findings

**BLOCKER**: none.

**MAJOR**: none.

**MINOR**

1. *Thread-panel BACK button covered by the main header at 1280 px width with a long cwd.* Repro: scratch
   env (cwd ~140 chars), open R1, open chip A, nested chip B2, click the thread panel's "◂ BACK". Observed: Playwright
   reports `<div class="m" id="meta">… intercepts pointer events`; the screenshot shows the path in the main header
   running over the thread panel's header (over BACK and "THREAD"). Expected: path truncated within the main column.
   Probably pre-existing (not part of this feature); only a long path triggers it. A JS `click()` on `#threadBack` works and records the view.
2. *"(own …)" shown with the same text as the effective time.* After opening A then B2 within the same minute the
   secondary line reads `20:26 (own 20:26)`. Values differ by seconds, display precision is minutes. Expected: suppress
   when the formatted times are equal, or show seconds.
3. *`POST /api/view` without `id` returns 404 "unknown session"* rather than 400 (bad input). `kind: ""` and
   `kind: null` are accepted as `main` (consistent with "defaults to main", but `""` arguably is bad input).

**NOTE**

- Fork detection of an external copy that is a strict *prefix* of another session (`head -n 4` of R3 under a
  new id) made the copy the root and R3 the depth-1 fork. Pre-existing fork detection, not this feature;
  invariants held anyway.
- `mtime` now includes non-message lines (attachment line moved B2's `mtime` past its `last_interacted_at`). This
  matches the Deviations, but 04-interface still describes `mtime` as "epoch s of last main-thread message".
- The real DB had 0 `view_event` rows at test time: the user's app window was presumably started before the
  migration / is running older UI code, so it records no views until restarted. Not verified.
- UI list does not refresh when views are recorded by another client (expected: refresh only on own view/run/focus).

## Could not verify

- **Test suite** (`.venv/bin/python -m pytest tests`): the command was blocked by the session's permission
  classifier; not run.
- **Real haiku runs** (check 4 with a real reply): starting runs against the real DB (`POST /api/new` on 8801) and a
  second run in the scratch env were blocked by the permission classifier. Run-start ordering was verified only with
  runs that fail immediately (not logged in in the fake Claude dir). The ordering rule counts any status, so the
  observed behaviour covers the requirement, but a long-running successful run was not observed (e.g. ordering
  while `running`, then on end).
- **Window-focus refresh** (Deviations): not exercised.
- UI checks against the real list (clicking would write views to the user's database): only API invariants on real data.

## Verdict

**PASS with minor findings.** Checks 1-6 pass; check 7 partially (health ok, test suite not run). Ordering,
inheritance to any depth, view recording from search, sidebar items, chips, nested chips, sidebar breadcrumb and both
BACK buttons, immediate re-render, persistence across restart and recovery (backup and export-only) all behave as specified.
Before merging, run the test suite and one real haiku follow-up on an old thread.
