# Test report: Explore as tree (black-box)

Spec: `docs/features/tree-view.md` (including Deviations). Tester: black-box agent (tester B), 2026-11-30.

## Environment

- Repo `/Users/aleksandermako/Desktop/nonlinear-vibe-coding`, branch `feat/data-model` (checked with
  `git branch --show-current`; working tree clean before and after).
- Sources read: only the spec, `last-interacted-ordering.md`, `docs/data-model/04-interface.md`,
  `docs/data-model/00-brief.md`, `README.md`, `run.sh`. No server/app/forks/tests/static code, no git history.
- Scratch server: `.venv/bin/python server.py --port 8871` with
  `CLAUDE_FORKS_HOME`, `CLAUDE_FORKS_CLAUDE_DIR`, `CLAUDE_FORKS_LEGACY_DIR` all pointing into
  `/private/tmp/claude-502/-Users-aleksandermako-Desktop-jw-app/bff928b7-e546-459d-90fb-7c46a97587e1/scratchpad/tester-b/`
  (fake `~/.claude` built by hand in the 00-brief format; DB `.../tester-b/home/forks.db`).
  The real database and `~/.claude` were never touched; the user's app on 8765 was not touched.
- `claude` on PATH: a tester-written wrapper `tester-b/bin/claude` placed before `tests/bin/claude`.
  It sleeps 10 s when the prompt contains `SLOW`, exits 3 with stderr when it contains `FAILME`,
  otherwise execs the repo's fake `tests/bin/claude` (not read; it was only observed to append
  `FAKE REPLY to: …` and finish in < 1 s).
- Fixtures: "Big family root" (built via `POST /api/fork`: 47 nodes, depth 4, 29 leaves; 49 by the end),
  "Small family root" (6 nodes, depth 3; 8 by the end), "Unrelated session" (single node).
- Browser: Playwright MCP (Chromium), viewport 1440×900.
- Evidence: screenshots `tester-b/01-…png` to `18-…png`, API check output `tester-b/api_check.txt`,
  scripts `tester-b/api.py`, `build.py`, `check_api.py`. All in the scratch dir above.

## Acceptance checks

| # | Check | Result | Evidence |
|---|---|---|---|
| 1 | `/api/tree?id=<fork>` = `?id=<root>`, every node once, parents consistent with `/api/sessions` | **PASS** | `api_check.txt`: 4 probes in the 47-node family (root, depth 1, 2, 4) and 3 in the small family return byte-identical `nodes` and the same `root_id`; `id` echoes the probe. 47 unique ids = the `/api/sessions` family by `rootSessionId`. For every node `parent_id == fork.source`, `cut_line == fork.line`, times, counts, depth and title (minus `↳ `) equal `/api/sessions`; `children` match parent ids; children sorted by effective desc; nodes depth-first from the root; parent effective ≥ children. All 12 spec fields present (extras as listed in Deviations). |
| 2 | Tree shows all nodes, current highlighted, siblings ordered | **PASS** | `02-tree-small-open.png` (6/6 cards, root `◉ current`), `12-tree-from-fork-current.png` (opened from fork S1-b: that card is `.current`), `13-big-fit.png` (47/47). Left-to-right order matched the API and sidebar at every level, also after interactions (`10-…`, `16-…`). |
| 3 | Pan, zoom, fit; Close returns to the transcript as it was | **PASS** | Drag on background: translate +100/−100, scale unchanged. Wheel: 0.89→1.35. `F` back to fit (0.89), `-` 0.71, `+` 0.89, `C` 1.0 centred on the current card. Close: transcript scrollTop 300 → 300, same session, thread panel still open on the same thread (`01-…` vs `07-…`). |
| 4 | Expand renders markdown | **PASS** | `03-expand-root.png`: expanded root card contains h2, strong, ul/li, code, a; "last 4 of 8 messages"; forks show "last N of N messages after the fork". Collapse works. Existing fork anchors marked in the card (numbered marks). |
| 5 | Haiku send from a fork card: running, reply, transcript, sidebar to top | **PASS** | Card "Tree test fork…": Send composer, model `haiku (latest)`, ⌘⏎ → `POST /api/thread/ask` (run 55, `--model haiku`), reply on the card within 4 s. With a SLOW run the card showed `● RUNNING` and header "2 running", then the reply (`08-…`, `10-…`). Open from card → main transcript contains question and reply. Sidebar: the session moved to the top of its level (also observed live while the tree was open, `L1-3` jumped from last to first). Root card uses `POST /api/continue` and works too (`17-…`). |
| 6 | Two cards run at once; second send on same card → 409 | **PASS** | Two SLOW sends on S1-b and S2-b: both `200` (runs 53, 54), both cards `● RUNNING`, header "2 running", both replies arrived. Third send on S1-b while running: `409 {"error":"a run is already in progress for this session"}`, shown on the card as "✗ A run is already active on this session (409): …" (`09-…`). |
| 7 | Fork from highlighted text in a card: child appears without reload; in sidebar after BACK/forward | **PASS** | Selected text in expanded root card → "Fork from here" → question → "Ask here": new card under the root within 3.5 s, magenta "fresh" outline, no navigation event (`06-…`); card says "✓ forked as 7b7aa66e… (new card below)". Sidebar listed it at the top of the root's threads, both right after Close and after BACK + reopen. (See MINOR-1 for the main transcript's chips.) |
| 8 | Open from a card | **PASS** | Open on S1-b: tree closes, main screen shows S1-b, sidebar breadcrumb "Small family root › S1-b", "0 threads"; one `POST /api/view {"kind":"main"}` sent (`11-…`). |
| 9 | Shortcut + README, 04-interface, test suite, health | **PARTIAL** | README "Explore as tree" documents T / Esc / F / C / +/−; 04-interface documents `GET /api/tree`; `/api/health` `ok: true` (integrity ok, both FTS ok) at the end. **Test suite not run**: `pytest tests` was blocked by the environment's permission classifier. |

Totals: 8 PASS, 1 PARTIAL (test suite not verified), 0 FAIL.

## Additional checks

| Area | Result | Observed |
|---|---|---|
| `GET /api/tree` no id / `id=` | PASS | 400 `{"error":"id is required"}` |
| unknown id / garbage id | PASS | 404 `{"error":"unknown session"}` |
| single-session family | PASS | one node, `parent_id` null, `children` [] |
| truncation | PASS (partial) | 3 KB selection with newlines → `selection` 280 chars, whitespace collapsed, ends with `…`. Preview truncation not exercised (fake replies are short). |
| `T` opens / `T` closes / `Esc` closes | PASS | Also `Esc` from the main screen with the tree open closes it. `T` does nothing when no session is open (button also hidden). |
| `Esc` inside a card text box | PASS | Leaves the box (focus → body), tree stays open, draft kept. Typing "Tree … tfc" in the box did not toggle, fit or centre. Typing in the sidebar filter did not open the tree. |
| Text selection in a card | PASS | Drag across a list item selected the text; zoom transform unchanged (no pan). "Fork from here" appeared. |
| 50 nodes: open time | PASS | T → 47 cards in the DOM in 116 ms (local server). |
| 50 nodes: fit | PASS | All 47 cards inside the viewport at scale 0.126 (spec deviation says ~13 %). |
| 50 nodes: readability far out | PASS with remark | Far mode shows titles only; at 12.6 % only the first 1–2 words per card are legible (`13-big-fit.png`). See NOTE-1. |
| 50 nodes: click far card | PASS | Click on "L3-5.0" at 12.6 % → zoom 1.0 with that card centred (`14-…`). |
| Live: new fork via API | PASS | `POST /api/fork` while tree open → 48th card within 2.5 s, no reload. |
| Live: run via API | PASS | SLOW `POST /api/thread/ask` → card `● RUNNING` + "Claude is working…", then reply and new count; header running count back to 0. |
| Live: failed run | PASS | FAILME run (exit 3) → card `✗ FAILED`, class `failed`, `last_run_failed` true. |
| Live: sibling reorder | PASS | Level-1 order in the tree changed live after API runs/forks (L1-1, first fork, L1-2 moved left). |
| Close restores state | PASS | Session, scroll position, thread panel; an exchange sent from the open session's card is shown after Close. |
| Regressions | PASS | Sidebar drill-down, BACK, breadcrumb, ordering (sessions list and sidebar consistent with API); filter search (`L4-0` → 2 results); main composer send; thread-panel follow-up; `/api/search` 200; health ok. Only console error during the session: the intended 409. |

## Findings

### BLOCKER
None.

### MAJOR
None.

### MINOR

**MINOR-1: a fork made from a card of the open session does not show as a chip/mark in the main
transcript after Close.**
Repro: open "Big family root" (8 chips), T, Current, Expand the root card, highlight text in a
message, Fork from here, ask, wait for the new card, Close. Observed: the main transcript still shows
8 chips after Close and after 3 s more; `GET /api/session?id=<root>` already returns 9 `forks`; the
sidebar already lists the new thread. The 9th chip appears only after navigating away and reopening
the session. Expected: Close "re-reads the open session" (Deviations), so the new chip/anchor should be
visible like a new exchange is. Same seen in the small family (`07-after-close.png`, no mark on
"Answer 5"). Evidence `18-after-close-missing-chip.png`.

### NOTE

- **NOTE-1 (usability at 50 nodes):** fit on open puts a 29-leaf family at ~13 %; the "large type"
  titles are then ~2 px glyph height for card bodies and only the first words of titles are legible.
  It works as documented (click to zoom, Current), but fit-on-open is not useful for reading a wide
  family.
- **NOTE-2:** the root card's last-message preview shows raw markdown (`## Answer 7 Here is **bold**…`),
  while fork previews are plain text. Cosmetic.
- **NOTE-3:** the sidebar is not refreshed while the tree is open when runs/forks are started outside
  this window (via the API); the tree itself updates. Card sends from the UI do refresh the sidebar.
  Consistent with the ordering spec's "no timer" deviation.
- **NOTE-4:** while a run started from a card is running, the card's expanded messages do not yet show
  the question (it appears together with the reply). Possibly an artifact of my wrapper delaying the
  fake `claude` before it writes the user line; not verified with the real CLI.
- **NOTE-5:** with a thread open in the thread panel, "current" in the tree is the main-screen session
  (the root), not the open thread. Reasonable reading of the spec.

## Not verified

- Test suite (`.venv/bin/python -m pytest tests`): the run was denied by the environment's permission
  classifier; result unknown.
- Real `claude` CLI runs (only the fake + tester wrapper); real haiku replies, image paste on a card
  composer, permission picker effects.
- Pinch zoom (trackpad), native pywebview window, visual check on a copy of the real database.
- `last_message_preview` truncation at 280 chars and quoting-preamble removal for a user-role preview.
- Ties in sibling ordering.

## Verdict

**Pass with one minor finding.** All nine acceptance checks pass on observation except that the test
suite could not be run here (check 9 partial). The tree, its API, live updates, concurrent sends, 409
handling, keyboard and Close behaviour work as specified; the only defect found is the stale chip in
the main transcript after forking from a card (MINOR-1).


## Fixes (implementer, fix round)

| Finding | Change |
|---|---|
| MINOR-1 stale chip after Close | The main transcript is re-rendered when the open session's threads change, not only its messages (applies to Close and to the running-poll). After forking from the open session's card and Close, the new chip and inline mark show immediately (verified in the browser: 5 → 6 chips, scratch home). |
| NOTE-2 raw markdown in previews | Card previews are shown as plain text for every node: the preview (markdown source in the API) is rendered with marked and its text is taken (`## Answer 7 Here is **bold**` → `Answer 7 Here is bold`). |
| NOTE-3 sidebar while the tree is open | When a tree poll sees a new or removed node or a run starting or ending (from any client), the sidebar list is reloaded. `GET /api/tree` also ingests nodes not ingested yet, so a fork just created through the API is in `/api/sessions` at the same time (verified: external `POST /api/fork` → sidebar "10 threads" → "11 threads" within one poll; external `POST /api/thread/ask` → the forked session moved to the top of the sidebar level). |
| NOTE-5 current with a thread open | With a thread open in the thread panel the tree highlights that thread as **◉ current** (and `C` centres it); the main-screen session keeps a secondary **▣ main** marker with a dashed outline. |
| NOTE-4 question shown late | After a send is accepted the card shows the question at once ("You · sent", dashed) until the transcript has it; then the real message and the reply replace it (verified with `FAKE_CLAUDE_SLEEP=6`). |

NOTE-1 (fit on open of a wide family is very small) is unchanged and documented in the spec's Deviations.
Test suite: `.venv/bin/python -m pytest tests` → 66 passed.
