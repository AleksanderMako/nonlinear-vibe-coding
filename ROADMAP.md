# Roadmap

Feature ideas that are not built yet. Written 2026-12-27; every item is `proposed` until it
gets a spec in `docs/features/`, then `implemented` once built. Implemented features are described in `README.md`.

| # | Feature | Group | Size | Status |
|---|---|---|---|---|
| 1 | [Permission approval in the app](#1-permission-approval-in-the-app) | friction | small | implemented |
| 2 | [Attention inbox](#2-attention-inbox) | friction | small | implemented |
| 3 | [Recall for the agents (MCP server)](#3-recall-for-the-agents-mcp-server) | archive | small | proposed |
| 4 | [Ask the archive](#4-ask-the-archive) | archive | medium | proposed |
| 5 | [Mine your own corrections](#5-mine-your-own-corrections) | archive | medium | proposed |
| 6 | [Outcome analytics](#6-outcome-analytics) | archive | small | proposed |
| 7 | [Replay as a personal eval](#7-replay-as-a-personal-eval) | archive | large | proposed |
| 8 | [Isolated forks (worktree per fork)](#8-isolated-forks-worktree-per-fork) | code | large | proposed |
| 9 | [Fork from the past (code checkpoints)](#9-fork-from-the-past-code-checkpoints) | code | large | proposed |
| 10 | [Fan-out](#10-fan-out) | code | medium | proposed |
| 11 | [Compare and adopt](#11-compare-and-adopt) | code | large | proposed |
| 12 | [Codex as a full provider](#12-codex-as-a-full-provider) | code | large | proposed |
| 13 | [Edit and regenerate](#13-edit-and-regenerate) | conversation | small | proposed |
| 14 | [Rebase a thread](#14-rebase-a-thread) | conversation | medium | proposed |
| 15 | [Provenance export](#15-provenance-export) | conversation | medium | proposed |

Sizes are guesses: small is days, medium about a week, large more than that.

## Suggested order

1. **1 and 2 first.** They are small, they fix friction met on every thread that does real
   work, and fan-out (10) is unusable without them: N headless runs with nobody able to
   approve a tool call or see which one needs attention.
2. **3 as a quick win.** It sits on the existing search and labels.
3. **8 → 9 → 10 → 11**, in that order. 8 is useful alone and each later one depends on it.
4. The rest as wanted. 6 is mostly queries and can be done at any point; 7 needs 8.

## Friction in what already exists

### 1. Permission approval in the app

Implemented 2026-12-29: `docs/features/permission-approval.md`.

Headless runs cannot show a permission prompt, so today a preset is picked up front and
denials are reported after the run ended (README "Threads"). Instead, route each permission
request to the app and show **Allow / Deny / Always** on the thread panel or tree card
while the run waits.

- Mechanism: Claude Code's `--permission-prompt-tool` option for headless mode, pointing at
  an MCP tool the app serves. Not yet checked against the installed version.
- "Always" writes an allow rule for that thread (or the project), next to the existing
  per-thread preset.
- A request nobody answers must time out as a denial, and the run records which.

### 2. Attention inbox

Implemented 2026-12-29: `docs/features/attention-inbox.md`.

One list across all families of what needs the user:

- runs finished and not yet read;
- runs waiting on an approval (needs 1);
- runs that failed or ran into denials;
- merges pending on a parent;
- edits not yet in any commit (the commit link's `unshipped`).

Each entry opens the session at the right place. A count in the sidebar header, and
optionally a system notification when a run ends.

## Using the archive

The database keeps every prompt, reply, edit outcome, label and cost, including sessions
whose transcripts Claude Code has deleted. These features use that.

### 3. Recall for the agents (MCP server)

Expose the archive to the coding agents themselves, so a new session can ask "have we tried
this before and why did it fail" without the user remembering to look.

- Tools: full-text search (the existing `search`), a session's outcome label and note,
  dead ends for a topic or file, which edits to a file survived into commits and which were
  lost.
- Read-only. Results carry session id and date so the agent can cite them.

### 4. Ask the archive

The human-facing half of 3: a question in the app, answered from past sessions by one model
call over the search hits, with citations that open the tree at the cited message.

- Possibly semantic search (embeddings) next to the stemmed full-text search, if recall on
  paraphrased questions turns out poor.

### 5. Mine your own corrections

Find the instructions repeated across sessions ("don't add comments", "use mvc first") and
propose each as a `CLAUDE.md` or memory entry, with the sessions it came from.

- Input: user prompts only, grouped by project and globally.
- Output: a review list; accepting one writes the rule, rejecting it is remembered so it is
  not proposed again.
- Nothing is written without the user accepting it.

### 6. Outcome analytics

Numbers over tables that already exist:

- cost per commit whose edits survived;
- dead-end rate by model, and by how full the context was at fork time;
- adoption rate of lean forks against full forks;
- share of edits lost before reaching a commit, per session and per project.

### 7. Replay as a personal eval

Rerun a past thread's prompts from the same fork point on a different model, or with a
changed `CLAUDE.md`, and compare against what originally shipped. The edit outcomes
(`survived` / lost) are a ground truth for the user's own code.

- Needs 8 (and 9 for threads whose fork point is in the past) so a replay cannot touch the
  working tree.
- Replays are marked as such and kept out of the normal lists and of 6's numbers.

## Forks that own their code

Today a fork copies the transcript and runs in the parent's working directory, so the
conversation branches and the code does not.

Landscape (from memory, 2026-12): a worktree per agent or task is common (Claude Code
`--worktree`, Conductor, Superset, Cursor, the Codex app, Crystal, Claude Squad, Vibe
Kanban), and rewinding code with the conversation exists linearly and in place (Claude Code
`/rewind`, Cursor and Cline checkpoints). Not known anywhere: forking from an arbitrary past
message into a worktree holding the code as it was then, in a tree with compare, adopt and
outcome labels. 8 and 10 alone are catching up; 9 and 11 are the new part.

### 8. Isolated forks (worktree per fork)

Forking creates a git worktree and branch at the parent's current commit plus its
uncommitted changes, and the thread runs there. Two threads can edit at once, and a fork no
longer competes with its parent for the working tree.

Hard parts:

- **Untracked and ignored files** (`.env`, `node_modules`, build output) do not come with a
  worktree: a per-repository setup step is needed.
- **Cleanup**: worktrees of dead ends and of closed threads must be removed reliably,
  including after a crash.
- **Transcript location**: Claude Code keys transcripts by project directory, so a fork in a
  new directory needs its transcript written under that directory's project folder.
- Optional per fork: read-only threads (questions) do not need a worktree.

### 9. Fork from the past (code checkpoints)

Record a code checkpoint per prompt (a commit on a hidden ref), so forking from a message
far back restores the code as it was at that message. Without it the fork's model remembers
old code while the disk holds new code.

- Checkpoints must include uncommitted and untracked (not ignored) files and must not touch
  the user's index, branches or stash.
- Sessions run in a terminal get checkpoints only if a hook records them; decide whether
  that is in scope.

### 10. Fan-out

One prompt launches N forks in parallel, with different approaches or models, each in its
own worktree (8). The tree view already shows several cards running; this makes it safe for
runs that write. Needs 1 and 2 to be usable.

### 11. Compare and adopt

A view of sibling forks side by side: diff against the fork point, test result, cost, final
reply. **Adopt** on one of them:

- merges its branch into the parent's worktree;
- queues the existing merge-back text on the parent;
- labels it `adopted` and its siblings `dead end` (never over a user's own label);
- removes the siblings' worktrees.

Hard part: conflicts when the parent moved on since the fork point.

### 12. Codex as a full provider

Codex sessions are read-only today. Add run, continue and fork through the provider
interface (`docs/features/provider-interface.md`), which allows cross-tool forks: the same
passage answered by Claude and by Codex side by side, feeding 10 and 11.

## More operations on conversations

### 13. Edit and regenerate

Change an earlier prompt and rerun from there as a sibling, keeping the original. Forking
without a highlighted passage: the cut is just before the edited prompt.

### 14. Rebase a thread

Replay a thread's own prompts on top of a different point of its parent, for when the
parent moved on and the thread's premise changed. The original thread is kept and linked.

### 15. Provenance export

A self-contained page for one family: the tree, the adopted path, the commits it produced.
For a PR description or a hand-off to a colleague.

- Must offer a redaction pass before export: transcripts contain paths, secrets pasted into
  prompts and tool output.
