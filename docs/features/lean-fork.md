# Lean fork

## Problem

A fork inherits every message of its parent up to the cut. That is what makes it a
fork, but on a large parent it is also what makes it slow and expensive: a thread
started from a 422k-token session reads 422k tokens on every reply, and the model's
memory of the beginning is as blurred as it was in the parent. Forking does not
escape the weight of the history. Most of the time the thread does not need the
history, only what it established.

## Feature

A **lean fork** starts from a summary of the parent's history instead of a copy of
it. Highlight a passage as for any fork; when a lean fork would help, the fork panel
(and the card's fork box in the tree) offers the choice:

- **Full history** — inherits *N* tokens (the current behaviour);
- **Lean** — starts at about *M* tokens, with an optional "keep in detail" hint.

On send, the app renders the parent's messages up to the cut as text, has them
summarised in one headless Claude Code call (about a minute; the panel says so),
writes the new transcript in the shape Claude Code leaves after its own compaction,
and launches the thread with the usual opening prompt, which quotes the passage
verbatim. The thread shows a `lean` tag on its sidebar row, its tree card, the
thread header and the main header; hovering it shows what was summarised, by which
model, for how much, and the expected start. The summary itself is the thread's
first inherited message, labelled "Summary of the earlier conversation" (as are
Claude Code's own compaction summaries now).

### The rule

Lean is offered only when it actually shrinks the context, which the app predicts
from numbers it already has:

- **inherits** — context of the last reply at or before the cut (what a full fork
  reads on every reply);
- **floor** — the fixed part of every reply's context: the parent's first reply's
  context less its first prompt (system prompt, tool schemas, instructions; on a
  machine with many MCP servers this is 50–60k, on a bare one 15–20k);
- **summary allowance** — what a summary adds on top of the floor: the average of
  `post_tokens − floor` over this machine's own compactions (`compaction` table),
  else 5k; clamped to 2k–12k;
- **lean start** = floor + allowance.

Offered when `inherits ≥ 2 × lean start`, preselected when `inherits ≥ 5 × lean
start`. A fork request with `lean` on a cut below the offer threshold is refused
(400) with both numbers. The estimate also reports the parent's compactions at the
cut; the panel notes when the parent was already compacted, since there is little
left to shed then.

### The summariser, swappable

`forks/summarize.py` keeps three things apart so that each can change alone:

- `render_prefix(conn, session, cut)` — the material every summariser is given:
  prompts and replies in full, thinking left out, each tool call as one line, tool
  results cut to a 1,500-character head and a 500-character tail, earlier
  compaction summaries in full, `<system-reminder>` boilerplate stripped.
- `Summarizer` — the pluggable part. A subclass registered with `@register` under a
  key turns a `Prefix` and a `Focus` (passage, question, role, hint) into a
  `Summary`. The fork flow only ever calls `summarizer(conn)`, which picks the
  implementation named by the `lean_summarizer` setting (default
  `cc_headless_v1`). The key is stored on every `lean_summary` row, so old forks
  keep saying which implementation made them. Contract for the text: the eight
  numbered sections below, plain text; `validate()` checks the shape (≥ 120 words,
  at least three numbered sections) for every implementation, and a text that fails
  it fails the fork rather than producing a thread with no memory.
- `decide(inherits, floor, allowance)` — the rule above, pure.

The built-in implementation (`forks/providers/claude_code/summarizer.py`) is one
headless Claude Code turn: `claude -p --session-id <fresh id> --tools ""
--disable-slash-commands --max-turns 1 --system-prompt <ours> --input-format
stream-json --model <lean_summary_model, default sonnet>`, the rendered conversation
on stdin (it can exceed the argument-length limit), the result read from the
stream-json `result` event. Not `--bare`: that mode skips the stored login and
answers "Not logged in". The system prompt asks for eight sections (primary request
and intent; key technical concepts; files and code with the snippets that matter;
errors and fixes; problem solving and rejected options; the user's requests in
order; pending tasks; state at the branch point), keeping in full detail what the
passage and the question depend on. The material is wrapped in tags and both the
system prompt and the user turn say it is material, not instructions: the first
real run returned "LEAN-OK" because the thread's question was "Reply with exactly:
LEAN-OK" and the model obeyed it; the wording and `validate()` are the result.

Print mode writes a transcript for the session it creates. That session's id is
the app's, the scanner skips it (`lean_summary.native_session_id`, loaded by the
ingester), and the file is removed once the result is read; the stream-json output
stays in `<app home>/runs/lean-<id>.out`. Claude Code's prompt history is not
touched by print mode.

### The transcript

`forks/providers/claude_code/fork.py: write_lean` writes, for the new session id:

1. a `system` / `compact_boundary` line (`compactMetadata: {trigger: "manual",
   preTokens: <inherits>}`, `logicalParentUuid` = the cut message);
2. the summary as a `user` message flagged `isCompactSummary`, with a preamble that
   says what it is and that the exchange after it is verbatim;
3. the preserved tail: the parent's lines from the last prompt at or before the cut
   through the cut line, verbatim, re-chained by `parentUuid` under the new session
   id (at most 64 KB, else only the prompt and the cut line; trimmed from the front
   so that the fork row's `inherited_until_seq ≤ cut + 1`). The cut line loses tool
   calls whose results would follow it, as in a full fork.

Claude Code resumes it as if it had compacted itself: verified on a real 121k-token
parent (the fork replied; its first reply's context was 44.7k against 121k; the
`compact_boundary` ingests as one compaction, so the gauge says "1 compaction").
The opening prompt, model and permissions are the full fork's.

### Data

Migration `0007.lean-fork`: table `lean_summary`, one row per summarising call
(`native_session_id`, parent, cut, `session_id` once the fork exists, `summarizer`
key, model, focus, status `running|done|failed`, `pre_tokens`, `predicted_tokens`,
`rendered_chars`, summary text, error, cost, duration, timestamps). The row is
inserted before the call (so the scanner skips the headless session while it runs)
and kept when the call fails, so the cost is on record. A fork is lean when its
`done` row exists; no column was added to `fork` (an `ALTER TABLE … ADD COLUMN`
with a constraint on a `STRICT` table makes SQLite emit a check statement whose
rows yoyo prints to stdout, which broke the CLI's JSON).

### Interface

- `GET /api/fork/estimate?id=<parent>&line=<cut>` →
  `{"inherits","floor","first_reply_context","summary_allowance","lean_start","offer_lean","default_lean","parent_compactions","summarizer","summarizer_label","summary_model"}`.
- `POST /api/fork` takes `"lean": true` and `"focus": "<hint>"`; the reply carries
  `"lean": {"pre_tokens","predicted_tokens","summarizer","model","cost_usd","duration_ms","tail_lines"}`.
  400 when the cut is below the offer threshold or the summariser fails (the
  message says why); nothing is written in that case.
- Fork objects (`/api/sessions`, `/api/thread`, chips) carry
  `"lean": {"pre_tokens","predicted_tokens","model","summarizer","cost_usd"}|null`;
  tree nodes carry the same under `"lean"`.
- Settings: `lean_summarizer` (a registry key, or null for the default) and
  `lean_summary_model` (a model name, or null for `sonnet`).
- Messages: a compaction summary's role is `summary`.

## Acceptance

1. On a parent whose last reply before the cut read 400k tokens, the estimate offers
   and preselects lean; a lean fork writes boundary + summary + a 5-line tail, the
   fake summariser's text lands in the summary message, the fork row has
   `inherited_until_seq` 7, the `lean_summary` row is `done` with cost, model and
   focus, the headless session's transcript is gone, the thread view shows only the
   fork's own two messages, the session view shows the summary first (`summary`,
   inherited), usage says one compaction, and the sidebar and tree carry the lean
   details. A full fork of the same cut is unchanged.
2. On the fixture as it is (1110 tokens), a lean request is refused with "too small
   for a lean fork" and no `lean_summary` row.
3. A summariser that exits non-zero, or that returns three words instead of a
   summary, leaves a `failed` row with the error, no fork and no transcript.
4. A transcript for a session id listed in `lean_summary` is skipped by the scan.
5. Real run (2026-12-03): a 121k parent, sonnet summariser, 19 s, $0.13, 798-word
   summary with the eight sections; the fork (haiku) replied; first reply's context
   44.7k. Before the prompt hardening the same run returned "LEAN-OK" as the summary.
6. Suite passes; `PRAGMA user_version` is 7.
