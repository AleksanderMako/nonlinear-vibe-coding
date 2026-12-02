# Context size and usage

## Problem

A chat that has grown large stops being useful: replies slow down, the model
forgets, compaction throws detail away. Nothing in the app said how full a
session's context was, so the only way to tell was to open it and guess from
the length, and a fork looked small even though it starts with the whole
inherited prefix.

## What the transcript knows

Every assistant reply in a Claude Code transcript carries the API usage of its
call: `input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`,
`output_tokens`. The context that call was given is the sum of the first three.
The last main-thread reply of a session is therefore the size of the chat as it
stands, with two caveats:

- it is a lower bound: the next prompt, and any tool output since, are not in
  it until the model answers again;
- after a compaction the number drops, correctly, but the model's memory is
  what was compacted. The count of compactions covers that.

Compaction events (`system` / `compact_boundary`) are in the transcript too,
with the token count before and after; Claude Code's own cumulative cost figure
is written as cost-state lines. All of it was already ingested
(`model_response`, `compaction`, `cost_snapshot`).

What the transcript does not know is the ceiling. Claude Code decides when to
compact from its own table of models, compiled into its binary (one entry per
model with `context: {window, maximum_window, supports_1m_suffix, …}`); the
window is written nowhere else (the stats cache carries zeros, the headless
`init` event has no such field). So the app reads that table from the
installed binary and keeps a snapshot of it for when there is none.

## Feature

- **`v_session_usage`** (migration `0006.context-usage`): per session, the last
  main-thread reply that carried usage (model, requested model, context tokens,
  time), the number of compactions in the transcript (prefix included), the
  session's own usage totals (replies, input / output / cache read / cache
  write tokens; a fork's copied prefix and subagents excluded) and the last
  cost Claude Code reported. Failed replies (`isApiErrorMessage`) and replies
  with no tokens do not set the context size.
- **Context window per model** (`forks/providers/claude_code/models.py`):
  the model table of the installed Claude Code binary (`runner.find_claude()`,
  resolved through its symlink), parsed with a regular expression over the
  minified entries (~0.3 s for 350 MB), kept in `app_setting.cc_model_table`
  with the binary's path, size and mtime, and parsed again only when those
  change (stat at most once a minute). A table with fewer than five models is
  treated as not found. Without a readable binary the built-in `SNAPSHOT`
  (the table of version `SNAPSHOT_VERSION`) serves. A name's `[1m]` suffix
  asks for `max(window, maximum_window, 1M)` when the entry supports it, as
  Claude Code computes it; a dated snapshot name (`claude-opus-4-5-20251101`)
  matches its entry with the date stripped.
- **Lookup order** (`repo.context_window`): the `context_windows` setting
  (exact name, then a substring of the name), then Claude Code's table, then
  the setting's `default`, then 200k. The result carries its source
  (`"setting"`, `"Claude Code 2.1.326"`, `"Claude Code 2.1.326 (built-in table)"`,
  `"setting (default)"`, `"default"`), and the gauge's tooltip shows it. The
  setting is `{"<exact model name or substring>": tokens, "default": tokens}`
  or `null` (`POST /api/settings`; 400 unless every value is a positive
  integer).
- **`usage`** on every session of `GET /api/sessions`, every node of
  `GET /api/tree`, and on `GET /api/session` and `GET /api/thread`:
  `{"context_tokens","context_window","context_window_source","context_pct","context_model","context_at",
  "compactions","responses","input_tokens","output_tokens","cache_read_tokens",
  "cache_write_tokens","reported_cost_usd"}`; `context_*` are null for a session
  with no usable reply.
- **The gauge** (`.ctx`): a small bar and a percentage, cyan below 60 %, amber
  from 60 %, magenta from 85 %. Shown on every sidebar row and every tree card;
  on the main header and at the top of the thread panel in its long form with
  the absolute numbers (`93% 186k/200k · 3 compactions · $4.79`). Hovering
  shows the full picture: context at the last reply with time and model,
  compactions, own usage (replies, tokens read and how many from cache, tokens
  written) and the reported cost. No gauge when there is no usable reply.

## Acceptance

1. A session whose last reply reports 422k tokens on `claude-fable-5-1`
   (a 1M model in Claude Code's table) shows 42 % on its sidebar row, its tree
   card and its header, and the tooltip names the Claude Code version the
   window came from. Before this feature read the table, the same session
   showed 211 % against a guessed 200k.
2. A fork with one reply of its own shows the context of that reply (the
   inherited prefix is in it) but only its own reply in the usage totals.
3. Setting `context_windows` to `{"haiku": 1110}` makes the fixture session
   read 100 %; `{"default": 1000}` changes nothing for a model Claude Code
   knows; `null` restores the table; a string value is refused with 400.
   The fake `claude` of the test suite has no table, so tests see the
   snapshot; on a machine with Claude Code installed the real binary parses
   to at least five models with windows of 100k or more.
4. A `compact_boundary` line raises `compactions` by one; an API error reply
   does not change `context_tokens`.
5. A session with no reply shows no gauge and `usage.context_tokens` is null.
6. Suite passes; `PRAGMA user_version` is 6.
