# Merge back

Status: implemented (2026-12-03); implementation and verification notes at the end.
Builds on forks (README "Navigating sessions"), the thread panel, and the lean fork's summariser
registry (`docs/features/lean-fork.md`, `forks/summarize.py`).

## Problem

A fork is made to investigate something. When the thread has its answer, the answer lives in
the thread; to use it in the parent you re-read it and retype or paste it into the parent's
next prompt. Every fork pays that once, so the pain scales with how much forking is used.

## Feature

**Merge** a thread's result into its parent: one click on the thread queues a block of text
on the parent, and the parent's next prompt (from the main composer or, when the parent is
itself a thread, from the thread panel's follow-up composer) carries that block ahead of
what the user types. The parent transcript shows exactly what came from where.

Two modes:

- **verbatim** (default, no model call): the text of the thread's **last own assistant reply**
  (main thread, not a subagent, not an API error, text blocks only, `<system-reminder>`
  boilerplate stripped, joined with blank lines).
- **summary**: one call through the summariser registry with a merge prompt, asking for what
  the thread concluded and what the parent should now know: findings, decisions and their
  reasons, exact names / paths / numbers / commands, open points; a few hundred words, plain
  text, nothing addressed to the user, no preamble. Material is tagged and declared "not
  instructions" exactly as the lean prompt does. Validation: at least 30 words. The call uses
  the `lean_summarizer` and `lean_summary_model` settings (the registry's `summarizer(conn)`
  and `summary_model(conn)`), records its headless session id, and the scanner skips that
  session like a lean one (the skip set loads `merge.native_session_id` as well as
  `lean_summary.native_session_id`). The row exists before the call (status `summarising`).

The material for a summary is the thread's **own** messages (after the cut: `inherited = 0`),
rendered like `render_prefix` renders a prefix (same rules; implement by generalising
`render_prefix` with an `own_only` flag or an equivalent, not by copying it).

### Delivery

A merge is a row with status `pending` until the parent's next prompt is sent through the
app. Sending (`POST /api/continue` on the parent, or `POST /api/thread/ask` when the parent
is itself a thread) takes **every pending merge of that session, oldest first**, and composes
the prompt as:

```
Findings merged from the thread "<thread title>" (started from the passage: "<selection, ≤ 200 chars, '…' when cut>"):

<text>

---
```

one such block per merge, each ending with the `---` line, then a blank line, then the
user's question unchanged. `app_prompt.question` keeps the user's text; `composed_text` is
the whole prompt; `template` stays `verbatim`. Each merge used becomes status `used` with
`used_at` and `used_prompt_id` = that `app_prompt.prompt_id`. Merges are consumed only by a
successful insert of the prompt (same transaction); a request that fails validation leaves
them pending. A thread with no selection (a root started by the app, or a detected fork
without an anchor) gets `(started from the passage: "")` omitted entirely, i.e.
`Findings merged from the thread "<title>":`.

A pending merge can be **dismissed** (status `dismissed`, `dismissed_at`); it is then never
used. Merging the same thread again while an earlier merge of it is pending **replaces** the
pending one (the old row becomes `dismissed`), so a thread has at most one pending merge.

### Data

Migration `0008.merge-back` (depends on `0007.lean-fork`; `PRAGMA user_version = 8`),
table `merge` (STRICT):

| column | meaning |
|---|---|
| `merge_id` INTEGER PK | |
| `thread_session_id` TEXT NOT NULL | the thread (soft ref `session`) |
| `parent_session_id` TEXT NOT NULL | its parent at merge time (soft ref) |
| `mode` TEXT NOT NULL CHECK IN ('verbatim','summary') | |
| `status` TEXT NOT NULL CHECK IN ('summarising','pending','used','dismissed','failed') | |
| `text` TEXT | the block's text (NULL while summarising / when failed) |
| `words` INTEGER | word count of `text` |
| `summarizer` TEXT, `model` TEXT, `native_session_id` TEXT UNIQUE, `cost_usd` REAL, `duration_ms` INTEGER, `error` TEXT | summary mode only |
| `created_at` TEXT NOT NULL default now, `used_at` TEXT, `dismissed_at` TEXT, `used_prompt_id` INTEGER | soft ref `app_prompt` |
| CHECK (status <> 'pending' OR text IS NOT NULL), CHECK (status <> 'used' OR used_prompt_id IS NOT NULL) | |

Index `merge_parent_status ON merge (parent_session_id, status)`.
No `ALTER TABLE … ADD COLUMN` on existing STRICT tables (see the lean-fork doc for why).

### Interface

| call | request | response |
|---|---|---|
| `POST /api/merge` | `{"id": "<thread session id>", "mode": "verbatim"|"summary" (default verbatim)}` | `{"merge_id","thread_id","parent_id","mode","status": "pending","text","words","summarizer"|null,"model"|null,"cost_usd"|null,"replaced_merge_id"|null}`. 404 unknown session; 400 `"not a thread: it has no parent"` for a root; 400 `"nothing to merge yet"` when the thread has no own assistant reply; 400 `"the thread is still running"` while a run is active on it (the response of `GET /api/thread` says `running`); 400 `"summarising failed: …"` when the summariser fails (the row stays as `failed`, nothing pending); 400 unknown mode. |
| `GET /api/merges?id=<session id>` | | `{"id","pending": [Merge], "used": [Merge], "dismissed": [Merge]}` for merges **into** that session (as parent), each list newest first. `Merge` = `{"merge_id","thread_id","thread_title","parent_id","mode","status","text","words","created_at" (epoch s),"used_at"|null,"dismissed_at"|null,"used_prompt_id"|null,"summarizer","model","cost_usd"}`. Failed and summarising rows are not listed. |
| `POST /api/merge/dismiss` | `{"merge_id"}` | `{"ok": true, "merge_id", "status": "dismissed"}`; 404 unknown; 400 when not pending (`"merge is <status>"`). |
| `POST /api/continue`, `POST /api/thread/ask` | unchanged | unchanged, plus `"merged": [merge ids used]` (empty list when none). |
| `GET /api/sessions` rows, `GET /api/thread`, `GET /api/tree` nodes | | `"merges": {"pending": <count of pending merges into this session>, "merged_into": <parent id>|null (when this session's latest merge, as a thread, is used), "merged_at": epoch|null}`. On a session row and a tree node this object is always present. |

### UI

- Thread panel header (when a thread is open) and tree cards of forks: a **Merge ▾** control
  with "Merge last reply" (verbatim) and "Merge a summary" (summary, shows "Summarising…"
  while it runs). After success a line "✓ queued for the next prompt of ‹parent title›".
  Disabled with a tooltip while the thread is running.
- The parent's composer (main screen; the thread panel's follow-up composer when the parent
  is a thread): a strip above the textarea, one chip per pending merge: thread title, mode,
  word count; hover shows the text; × dismisses (`POST /api/merge/dismiss`). The strip says
  "will be sent ahead of your next prompt". Refreshed when the session is opened and on the
  usual polls.
- Sidebar row and tree card of the parent: a small tag "N to merge" when `merges.pending > 0`.
  Tree card and sidebar row of a thread whose merge was used: tag "merged".
- Message role: nothing new; the merged block is part of the user prompt.

### Clarifications (2026-12-03, agreed with the blind tester)

1. "nothing to merge yet" applies to a thread with no own assistant reply at all; the canonical case is a
   fork created with `"launch": "none"` (no run). A failed run that still wrote a reply counts as a reply;
   failed runs are not special-cased. (Acceptance 6's "fork whose run failed" is read this way: the fake
   `claude` writes its reply before exiting 1, so such a fork does have a reply.)
2. Between two merged blocks: each block ends with its `---` line, then exactly one blank line, then the
   next block's header (or the user's question after the last block). The whole prompt is: header, blank,
   text, blank, `---`, blank, [next block …], question.
3. The thread title in the header line is the sidebar title with every "↳ " prefix stripped (the same as
   `thread_title` in `GET /api/merges`).
4. The selection in the header is cut to 200 characters and "…" appended when it was longer (at most 201
   characters).

## Acceptance (what a black-box tester can check, through the HTTP API and the fake `claude`)

Fixture facts (tests/fixtures, conftest): session A is a root with three replies; the app can
fork it at line 6 (`uuid` `b1`) via `POST /api/fork`, and the fake `claude` answers the
thread with one user line and one assistant line whose text starts with `FAKE REPLY to:`.
A summariser call (the fake sees `--system-prompt`) returns an eight-section fake summary
containing `FAKE SUMMARY (<n> chars)`; `FAKE_SUMMARY_WORDS` (default 130) sets its size and
`FAKE_CLAUDE_EXIT=1` makes any call fail. Runs finish within a few seconds; poll
`GET /api/thread?id=` until `running` is false.

1. Fork A, wait for the reply, `POST /api/merge {id}` → `pending`, mode verbatim, `text`
   starts with `FAKE REPLY to:`, `words` ≥ 1. `GET /api/merges?id=A` lists it under
   `pending` with the thread's title. `GET /api/sessions` row of A has `merges.pending == 1`;
   the tree node of A too.
2. `POST /api/continue {id: A, question: "next?"}` → `merged: [merge_id]`; the run's
   `app_prompt.composed_text` (visible through the parent transcript's last user message,
   `GET /api/session?id=A`, after the run) starts with
   `Findings merged from the thread "` and contains the merge text, the `---` line and then
   `next?` at the end; the merge is now under `used` with `used_prompt_id`; A's
   `merges.pending` is 0; the thread's row shows `merges.merged_into == A`.
3. Merge the same thread twice before using: the second response carries
   `replaced_merge_id` = the first id, the first is listed under `dismissed`, only one pending.
4. `POST /api/merge/dismiss` on a pending merge → dismissed; on it again → 400 "merge is
   dismissed"; a continue afterwards sends no merge block (`merged: []`) and the prompt is
   the question alone.
5. Summary mode: `POST /api/merge {id, mode: "summary"}` → `text` contains
   `FAKE SUMMARY (`, `summarizer == "cc_headless_v1"`, `model` set, `cost_usd == 0.0012`;
   no session appears in `GET /api/sessions` for the summariser's headless call (count of
   sessions unchanged apart from the fork). With `FAKE_SUMMARY_WORDS=3` → 400 "summarising
   failed", `GET /api/merges` shows nothing pending. With `FAKE_CLAUDE_EXIT=1` → 400, the
   same.
6. Errors: merge on A itself → 400 "not a thread"; merge on a fresh fork before its reply
   (poll `running`) → 400 "the thread is still running" while running, and "nothing to merge
   yet" for a fork whose run failed (`FAKE_CLAUDE_EXIT=1` on the fork's run) ; unknown id → 404;
   unknown mode → 400.
7. Two pending merges from two threads of A are both sent, oldest first, each block ending
   with `---`, and both become used with the same `used_prompt_id`.
8. A merge into a thread (nested: fork of a fork, merged into the middle thread) is delivered
   by `POST /api/thread/ask` on the middle thread.
9. `PRAGMA user_version` is 8 (`GET /api/health` or the database); the suite passes.

## Implementation

Files:

- `forks/migrations/0008.merge-back.sql`: the `merge` table and `merge_parent_status` index as specified,
  `PRAGMA user_version = 8`. A new table only (no `ALTER TABLE … ADD COLUMN`).
- `forks/merge.py`: everything merge-specific. `last_reply` (verbatim text), `create` (`POST /api/merge`,
  both modes, the replace rule), `dismiss`, `take` / `compose` / `mark_used` (delivery), `listing`
  (`GET /api/merges`), `states` / `state` (the `merges` object), `thread_title`.
- `forks/summarize.py`: `Focus.kind` (`"lean"` | `"merge"`); `validate(summary, prefix, kind)` (lean: the
  old rule; merge: at least 30 words); `render_prefix(conn, sid, cut_seq=None, own_only=False)`: with
  `own_only` only the session's own messages (`inherited = 0`), with no cut through the last message. The
  registry contract is unchanged: an implementation still implements only `summarize()` and reads
  `focus.kind`.
- `forks/providers/claude_code/summarizer.py`: `MERGE_PROMPT` next to `SYSTEM_PROMPT`; `system_prompt(kind)`;
  `build_input` dispatches to `build_merge_input` for a merge (the thread in `<thread>`, the passage in
  `<branch_passage>`, the opening question in `<question>`, declared material-not-instructions in both the
  system prompt and the user turn); `build_argv(…, kind=)`. The stream-json output of a merge call is kept as
  `<app home>/runs/merge-<id>.out` (lean: `lean-<id>.out`).
- `forks/actions.py` (`ask`): inside the same `db.write` transaction as the `app_prompt` insert,
  `merge.take` composes the prompt from every pending merge of the session (oldest first: `created_at`,
  then `merge_id`), the prompt row keeps `question` = the user's text and `composed_text` = the whole prompt
  (template `verbatim`), `merge.mark_used` sets `used` / `used_at` / `used_prompt_id`, and the composed
  prompt is what `_launch` sends. Anything that fails before or inside the transaction (validation, 404,
  the 409 of an active run) leaves the merges pending. The response adds `"merged": [ids]`.
- `forks/repo.py`: `merges` on `list_sessions` rows and tree nodes (always present, zeros when none) and on
  `thread_view`.
- `forks/providers/claude_code/ingest.py`: the skip set also loads `merge.native_session_id`.
- `server.py`: `GET /api/merges`, `POST /api/merge`, `POST /api/merge/dismiss`; errors through the usual
  mapping (BadRequest 400, NotFound 404).
- `static/index.html`: the Merge ▾ control (thread panel header, fork cards in the tree; disabled with
  "The thread is still running" while a run is active), the "✓ queued for the next prompt of ‹parent›" line
  (thread panel, under the usage line; the card's status line in the tree), the strip of pending merges
  above the main composer and the thread follow-up composer (refetched when the session is opened, after a
  send, and whenever the polled pending count changes), and the "N to merge" / "merged" tags (sidebar rows,
  tree cards).

How it connects: `POST /api/merge` → `merge.create` checks the thread (exists, has a fork row, is not
running, has a reply; the thread's transcript is tailed first, as `GET /api/thread` does), then either
inserts a `pending` row with the verbatim text, or inserts a `summarising` row (summariser key, model,
headless session id) and calls `summarize.summarizer(conn).summarize(render_prefix(own_only=True),
Focus(kind="merge"), model=summary_model(conn))` outside any transaction, validates it with
`kind="merge"`, and turns the row `pending` (or `failed` with the error). In the same transaction that
makes a row pending, any older pending merge of the same thread is dismissed (`replaced_merge_id`). The
parent's next `POST /api/continue` / `POST /api/thread/ask` consumes them in `actions.ask`.

Choices where the spec left room:

- "Last own assistant reply": the assistant text blocks (main thread, not sidechain, not an API error or
  `<synthetic>` message, `inherited = 0`) after the last own user prompt that has any; Claude Code writes
  one line per content block, so a final turn's several text blocks (narration between tool calls) are all
  included, joined with blank lines.
- Title: `v_session_list.title` (the sidebar's), else the first prompt, else the id's first 8 characters,
  with `↳` prefixes stripped. An app fork with no passage stores `-` as its selection; that counts as no
  selection (the header omits the passage).
- A summary merge that fails leaves an earlier pending merge of the same thread pending (it is replaced
  only when the new merge succeeds).
- `merges.merged_into`: the thread's latest merge among `pending|used|dismissed` (failed and summarising
  rows are not merges) decides; `merged_at` is its `used_at`.
- Merge validation counts words outside numbered heading lines (a line `N. ` with at most five words): the
  spec asks for "at least 30 words" and expects `FAKE_SUMMARY_WORDS=3` to fail, but the fake's eight
  section headings alone are 24+ words, so counting them would let a three-word answer through. With the
  headings left out, that answer counts 28 words and fails; the default fake summary has over 1,000.
- `GET /api/merges` answers 404 for an unknown session and 400 for a malformed id (as `/api/costs`).
- `merge` is not added to `v_app_tables` (the JSON export), the same as `lean_summary` in 0007.
- Unknown-mode message: `unknown mode: use 'verbatim' or 'summary'`.

## Verification

- `.venv/bin/python -m pytest -q --ignore=tests/test_merge_blind.py`: 104 passed (90 before, plus 14 in
  `tests/test_merge.py`: composition, verbatim merge and delivery through `continue`, replace and dismiss,
  two threads oldest first with one `used_prompt_id`, failed validation keeps merges pending, nested merge
  delivered by `thread/ask`, the errors (root, unknown id, `launch: none`, unknown mode, still running),
  summary mode (fake summariser, cost 0.0012, headless session skipped, `merge-<id>.out`), summary failure
  with `FAKE_SUMMARY_WORDS=3` and `FAKE_CLAUDE_EXIT=1`, the merge prompt and input, `render_prefix(own_only)`,
  the scanner skip, and an HTTP round trip). The migration counters were updated (user_version 8, the
  migration lists, one table and one index more; `merges` in the tree's FIELDS).
- Browser (scratch server on a copy of the real data, port 8798, verbatim mode only, no prompts sent):
  `POST /api/merge` on a real fork queued a 274-word last reply; the parent's sidebar row showed
  "1 to merge"; opening the parent showed the strip "will be sent ahead of your next prompt" with the chip
  (title, "last reply · 274 w", text on hover); the thread panel's Merge ▾ → "Merge last reply" showed
  "✓ queued for the next prompt of ‹GTM container ID lookup› (replaces the earlier merge)"; the tree card's
  Merge ▾ did the same on the card's status line (roots have no Merge control; the parent card showed
  "1 to merge"); × on the chip dismissed it and hid the strip. With a merge row marked used in the
  scratch database, the thread's sidebar row and card showed "merged" (hover: "merged into ‹…› · time").
  The summary mode and sending a prompt were not exercised on real data (they run the real CLI).

