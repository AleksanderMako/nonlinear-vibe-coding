# Claude Session Forks

Browse your Claude Code sessions by recency, open one, highlight any passage,
and start a new Claude session that continues from exactly that point.
Local Codex sessions appear alongside them for browsing and full-text search.

## Run

    ./run.sh            # native window (pywebview)
    ./run.sh --browser  # same UI in your default browser
    .venv/bin/python server.py [--port 8765]   # server only, open http://127.0.0.1:8765

`run.sh` creates `.venv` and installs `requirements.txt` when needed
(`.venv/bin/python -m pip install -r requirements.txt`; `requirements-dev.txt`
adds pytest and datasette). Several copies may run at once (window, browser,
`server.py`): they share one database safely.

## Persistence

Everything the app knows lives in one SQLite database (schema and rationale:
`docs/data-model/03-design-final.md`, DDL `docs/data-model/03-schema.sql`):

- **Claude Code's files are ingested, never modified.** `~/.claude/projects`
  transcripts (and subagent transcripts), `sessions-index.json`,
  `history.jsonl`, settings, `CLAUDE.md` and memory files and process locks
  are read incrementally (only new complete lines of a growing transcript;
  a rewritten file is re-ingested). A full sweep runs every 60 s; sessions
  with a running reply are tailed every 2 s, and opening a session or thread
  picks up new lines immediately.
- **The database is the archive.** Claude Code deletes transcripts after about
  30 days; their rows stay, the session stays in the list and its transcript
  still renders. That is why the database is backed up.
- **The app's own data** (threads/forks, anchors, prompts, runs with their
  output, per-thread model and permission choices, defaults) is stored only
  there.

The built-in Codex provider reads `rollout-*.jsonl` directly from
`$CODEX_HOME/sessions` and `$CODEX_HOME/archived_sessions` (default
`~/.codex`). The regular scan and `python -m forks ingest` pick them up.
Open a session to refresh it, or use **Explore as tree → Find → everywhere**
to search across tools. Prompts and replies are searchable. Tool calls and
results appear in the transcript, and tool output follows the existing
indexing setting. Codex support is read-only and works without the Codex CLI.

### Where

| What | Default | Override |
|---|---|---|
| app data directory | `~/Library/Application Support/claude-session-forks/` | `CLAUDE_FORKS_HOME` |
| database | `<app data>/forks.db` (WAL: also `-wal`, `-shm`) | `CLAUDE_FORKS_DB` |
| Codex data read | `$CODEX_HOME` or `~/.codex` | `CLAUDE_FORKS_CODEX_DIR` |
| Claude Code data read | `~/.claude` | `CLAUDE_FORKS_CLAUDE_DIR` (fixtures; runs then get `CLAUDE_CONFIG_DIR`) |
| legacy `forks.json` / `prompts/` | the repo directory | `CLAUDE_FORKS_LEGACY_DIR` |
| run output | `<app data>/runs/<run-uuid>.out/.err` (stream-json) | |
| backups | `<app data>/backups/forks-YYYYMMDD.db` (7 kept) | |
| app-data exports | `<app data>/export/app-YYYYMMDD.json` (7 kept) | |

The database is deliberately outside the repo and outside synced folders
(a synced `-wal` file can corrupt it); `.gitignore` excludes `*.db*`.

### First start, backups, recovery

On start the app checks the database (`PRAGMA quick_check`), applies
migrations (`forks/migrations`, yoyo-migrations), registers itself, imports
the legacy `forks.json` and `prompts/` once (then renames `forks.json` to
`forks.json.migrated`; both stay as a last-resort recovery source and are not
read again), scans `~/.claude` in the background (about 30 s the first time,
well under a second afterwards) and takes a backup when the last one is more
than a day old (then daily while running).

If the database is damaged or missing at start, it is moved aside as
`forks.db.corrupt-<timestamp>` and rebuilt from, in this order: the newest
healthy backup; otherwise the newest export (`export/app-*.json`, the app's
own rows) plus a fresh scan; otherwise the legacy files plus a fresh scan.
Exports are tried newest first and an unreadable one is skipped with a warning;
the rebuilt database replaces the damaged one only when complete, so the app
always starts. Conversations whose transcripts Claude Code already deleted only
come back from a backup.

Search covers your prompts (including slash commands), Claude's replies and
thinking. Tool output is indexed only after `POST /api/settings
{"index_tool_output": true}`, which also indexes the tool output already
ingested (setting it to false removes it again). Words are stemmed and stop
words dropped; a message need not hold every word: hits holding all of them come
first, then those holding fewer (down to half), tagged `k/n words`. A reply
counts the words of the prompt it answered and shows that prompt. Every hit has
its date; sort best / oldest / newest (`docs/features/search-recall.md`). Each
search and the hit opened are recorded in `search_event`.

### Commands

    .venv/bin/python -m forks ingest        # full (incremental) scan now; alias: rescan
    .venv/bin/python -m forks health [--full]   # integrity, FTS, orphans, counts; exit 1 if not ok
    .venv/bin/python -m forks backup        # backup + export now
    .venv/bin/python -m forks providers     # the registered providers (docs/features/provider-interface.md)
    .venv/bin/python -m forks search WORDS [--sort oldest|newest] [--kinds prompt,reply] [--family SESSION]
    .venv/bin/python -m forks export FILE   # app rows as JSON
    .venv/bin/python -m forks purge [--yes] # drop archived rows of deleted transcripts no thread uses
    .venv/bin/python -m forks paths         # print the locations in use
    .venv/bin/python -m forks commits scan|link|list SESSION|show SHA   # commit link (see "Commits")
    .venv/bin/python -m forks hook install|uninstall|status             # the global post-commit hook
    .venv/bin/python -m pytest tests        # test suite (fixtures in tests/fixtures)

HTTP equivalents while the app runs: `GET /api/health`, `GET /api/search?q=`,
`POST /api/ingest`, `POST /api/backup` (all endpoints:
`docs/data-model/04-interface.md`). The app listens on this machine only. It
answers 403 to a request whose `Host` is not its own address (`127.0.0.1`,
`localhost` or `[::1]`, with its port), and to a POST whose `Origin` header is
anything but that address, so a web page you visit cannot answer an approval or
change a setting. A request without `Origin`, such as curl's, is accepted: any
program on this machine can use the API. To browse the database:
`.venv/bin/datasette "$HOME/Library/Application Support/claude-session-forks/forks.db"`.
For ad-hoc writes with the macOS `sqlite3` CLI run `PRAGMA trusted_schema=ON;`
first (the full-text index is maintained by triggers).

## Navigating sessions

The left panel is a drill-down tree. It starts with root sessions. Opening one
shows it on the main screen and, if it has threads, lists them in the panel;
opening a thread shows that thread and lists its own threads, and so on. A
session without threads stays in its list, highlighted, so the panel never
drills into an empty level. BACK and the breadcrumb climb back up; the
breadcrumb entries are clickable. Typing in the
filter box searches flat across every level. When a fork is opened as the main
view, the messages inherited from its parent are collapsed behind a toggle.

Every level of the panel (roots, a session's threads, search results) is
ordered by when you last **prompted** a session or anything forked from it:
its last own prompt in the transcript (a fork's copied history does not
count) or the start of the app's last prompted run on it. Replies, tool
results and merely opening a session or a thread do not move it, so the order
stays put while you browse. A parent sits where its most recently prompted
thread would. Hover an item to see its own and its effective time; a session
prompted in a terminal moves up after the next scan.

## Stopping the app

Closing the window, Cmd+Q, Ctrl-C in the terminal and a plain `kill <pid>` all stop the app
cleanly: the scan threads stop, every reply the app started and that is still running is
terminated (its `claude -p` process group, MCP servers included; the run is recorded as
`killed`), and the instance is marked stopped in the database. The app has no other background
processes: scanning, the heartbeat and the run watchers are threads of the one Python process,
and the WebKit helper processes macOS runs for the window end with it. Only `kill -9` cannot do
any of this; a `claude -p` child that was mid-reply then finishes on its own and exits, and the
next start adopts its row. Replies you opened in Warp or Terminal.app are ordinary interactive
sessions in those apps and are yours to close.

## Context size and usage

Every session shows how full its context is: a small bar with a percentage
on the sidebar row, on each tree card, in the main header and at the top of
the thread panel. It is the size of the context at the session's last reply
(what Claude Code sent for that call: input plus cached tokens) against the
model's window, cyan below 60 %, amber from 60 %, magenta from 85 %. A fork
counts its inherited prefix, since that is what it starts with. The header and
thread forms add the numbers, the compaction count and the cost Claude Code
reported; hovering any gauge shows the full picture (when the reply was, which
model, how many replies the session made itself, tokens read and written).

The number is a lower bound: the prompt you type next and any tool output
since the last reply are not in it until the model answers. After a compaction
it drops, so the compaction count says how often the model's memory was
summarised.

The window per model comes from Claude Code itself: the app reads the model
table out of the installed `claude` binary (the same table Claude Code uses
to decide when to compact), and reads it again when the binary is updated.
Hover a gauge to see which version it came from. Without a readable binary a
built-in copy of that table serves. To override a window, set
`context_windows` to a map of model name (or a substring of it) to tokens,
with `default` for models the table does not know:

```
curl -X POST localhost:8765/api/settings -H 'Content-Type: application/json' \
  -d '{"context_windows": {"claude-opus-5-5": 1000000, "default": 200000}}'
```

`null` goes back to Claude Code's table.

## Lean forks

A fork inherits its parent's whole history, so a thread started from a 400k
session reads 400k tokens on every reply. When that history is large, the fork
panel offers a second way to start: **Lean**. The app summarises the parent's
conversation up to the cut in one headless Claude Code call (about a minute),
writes the thread's transcript the way Claude Code leaves a compacted session
(summary first, then the last exchange before the cut verbatim), and opens the
thread with the usual prompt, which quotes the highlighted passage. A "keep in
detail" box steers the summary.

The panel shows both numbers, "inherits 422k tokens" against "starts at ~56k",
and offers Lean only when the lean start is at most half of what a full fork
inherits (preselected at a fifth). The start is predicted from the parent's own
first reply (the fixed part of every reply: system prompt, tools, instructions)
plus the size of your machine's past compaction summaries, so a young session
gets the one button it has today. Lean threads carry a `lean` tag on their row,
card and header; hover it for what was summarised, by which model, for how much.

The summariser is one of a registry (`forks/summarize.py`) and every lean thread
records which one made it; `lean_summarizer` and `lean_summary_model` in
`POST /api/settings` pick the implementation and the model (default `sonnet`).
See `docs/features/lean-fork.md`.

## Merge back

A thread usually ends with an answer the parent needs. **Merge ▾** on the
thread panel's header (or on a fork's card in the tree) queues it for the
parent: "Merge last reply" takes the thread's last reply word for word (no
model call), "Merge a summary" has the lean-fork summariser write what the
thread concluded (one headless call, same `lean_summarizer` /
`lean_summary_model` settings). The parent's composer (the main one, or the
thread panel's follow-up box when the parent is itself a thread) then shows a
strip of chips, "will be sent ahead of your next prompt"; hover a chip for its
text, × to dismiss it. The next prompt you send there starts with one block
per merge:

```
Findings merged from the thread "<title>" (started from the passage: "<selection>"):

<text>

---

<your question>
```

so the parent's transcript shows exactly what came from where. Merging the
same thread again replaces its pending merge. The parent's row and card carry
"N to merge" while merges wait; a thread whose merge was sent carries
"merged". See `docs/features/merge-back.md`.

## Inbox

**Inbox** (sidebar header, with a count) lists what needs you across all
sessions:

- tool calls waiting for approval;
- failed runs;
- runs in which Claude Code denied a tool call or an approval timed out (a call
  you denied yourself does not count);
- merges waiting on a parent;
- finished replies you have not looked at;
- edits that are in no commit. Only files inside a git work tree count, and only
  edits made with Claude Code's edit tools, not by shell commands. A session is
  left out while a run is active on it or when it is itself labelled `dead end`.

For runs, only the latest one started in the app counts, not what you run in a
terminal. Edits in a git work tree count whether the session ran in the app or
in a terminal. Clicking an entry opens its session at the end.

A failed, denied or finished run leaves the inbox once it counts as **seen**:

- you open its session on the main screen or in the thread panel after the run
  ended;
- or the session is already open there when the run ends, and the window is
  visible and has the focus. If the window is hidden or another one has the
  focus, the run counts as seen when you come back to the window.

While the tree view (see "Explore as tree") covers the main screen, a session
behind it does not count as open. A run that ends then stays in the inbox after
you close the tree, until you open the session again or leave the window and
come back.

× hides one entry, **Dismiss all** every entry that has a ×. After that, a newer
run of the session gives a new run entry, and a newer edit brings the edits
entry back; a newer edit does not bring back a run. Approvals and merges have no
×. An approval goes when it is answered, when it times out or when its run ends;
a merge goes when it is sent or dismissed on the parent. Runs that ended more
than 14 days ago are not listed, nor are sessions whose last uncommitted edit is
older than that. The first time the app starts with the inbox, it dismisses the
failed, denied and finished runs that are already there, once.

**notify me** (in the inbox, setting `inbox_notify`, off by default) sends a
browser notification for a new approval and for a failed, denied or finished run,
but only while the window is hidden or does not have the focus. Merges and
uncommitted edits never notify, nor does anything already in the inbox when the
page loads. The page must stay open, and the browser must support Web
Notifications and be allowed to show them. A second approval in a session where
one is already waiting does not notify again. Details:
`docs/features/attention-inbox.md`, `docs/features/review-fixes.md`.

## Outcome labels

**Label ▾** (thread panel header, every card in the tree) marks a session
`adopted` (its result was taken), `dead end` (it went nowhere) or `open` (no
judgment, the default), with an optional short note. Dead ends are dimmed in
the sidebar, the tree and among a transcript's thread chips, and their threads
count as dead ends too unless labelled themselves (`↑ dead end`). **Hide dead
ends** (sidebar header, tree toolbar; one setting) takes them out of the list
and the tree; a parent shows `(2 dead)` / `n hidden`, and search still finds
them. A merge that is sent labels its thread `adopted` automatically (never
over your own label), and labelling a thread `dead end` dismisses its pending
merges. Every change is kept as history (`GET /api/label?id=…`). See
`docs/features/outcome-labels.md`.

## Commits

The app records the commits of every repository it has seen and links them to
the sessions that produced them, so a session shows what shipped. Three ways
in, all running together:

- **the agent's own `git commit`**: every successful Bash call that ran `git
  commit` is a commit of that session (`agent_commit`), recorded on ingest:
  from git's `[main 1a2b3c4] subject` line, else (`git commit -q`) the commits
  made during the call (by committer time, the repo on disk), else the first
  line of a following `git log --oneline`; `gh pr create` output adds the PR link. Old sessions:
  `python -m forks commits link` (idempotent backfill).
- **a post-commit hook** for commits made by hand:
  `python -m forks hook install` writes `<app data>/git-hooks/post-commit` and
  `post-rewrite` and sets `git config --global core.hooksPath` there (the
  previous value is kept and its hooks, and each repository's own hook, still
  run). The hook is plain `sh` + `curl`, never fails a commit, and when the app
  is not running appends to `<app data>/commit-queue.jsonl`, which the next
  sweep picks up. `hook uninstall` restores the previous setting.
- **a periodic scan**: every 60 s sweep runs `git log --all` on the repositories
  that are on disk (each at most every `commit_scan_interval_s`, default 300 s;
  the first scan goes back to a day before the app's first entry in that repo).
  `python -m forks commits scan` / `POST /api/commits/scan` scan now.

Each commit is filled from `git show` (files, author, dates) and attributed:
a session whose Edit / Write calls touched the commit's files within 14 days
before (or 5 minutes after) it is linked as `content` when its edit text is in
the committed file, else `files`; the agent's own commit (`agent_commit`) wins.
Every edit call gets an outcome: the commit it shipped in (`survived`), the
newest commit that touched its file without its text (lost), or none yet
(`GET /api/commits?unshipped=<session>`). The session header and the tree card
show "N commits" (hover: short sha · subject). `python -m forks commits list
SESSION` / `show SHA` print the same as `GET /api/commits?session=` / `?sha=`.
See `docs/features/commit-link.md`.

## Explore as tree

**Explore as tree** in the header of an open session (shortcut: **T**, when
no text box has focus) replaces the main screen with the whole conversation
family of that session: the root at the top, every fork as a child card,
forks of forks below, edges from parent to fork. Siblings are ordered left to
right by last interaction (the same order as the sidebar). The session you came
from is highlighted (**◉ current**). The layout is d3's tree layout
(`d3.tree`, vendored in `static/vendor/d3.min.js`, see `static/vendor/VERSIONS`).

- **Navigate:** drag the background to pan, mouse wheel or pinch to zoom,
  `+`/`−`, **Fit** (key **F**) shows the whole tree (it fits on open),
  **Current** (key **C**) centres the highlighted card at 100%. Zoomed far out,
  cards show only their title in large type, cut to the lines that fit the
  card; click one to zoom in on it.
- **Cards** show the title, time of the last interaction, the context gauge, the model of the
  last reply, the message count, for forks the highlighted passage they were
  forked from and the cut line, a preview of the last message, **● running**
  while a run is active and **✗ failed** when the last run failed.
- **Find in tree** (the box in the bar, key **/**): full-text search over every
  message of the family, or everywhere (the **this family / everywhere** choice
  at the top of the list). Cards with hits light up with a hit count and the
  rest fade; the list under the bar shows each hit with who wrote it, its date,
  its card, a snippet, and for a reply the prompt it answered. **best / oldest /
  newest** sorts the list; **messages / everything** leaves thinking and tool
  output out or in. A hit holding only some of the words is tagged `k/n words`
  and listed after the full matches. Click a hit, or press **Enter** /
  **Shift+Enter** to walk them: the card is centred and expanded at that
  message, with the words marked; a hit from another family (tagged with its
  project) switches the tree to that family first. Choosing a hit folds the
  list away so the tree is clear; the hit count in the bar reopens or hides
  it, and the highlights stay until **Esc** clears the search.
  (`docs/features/search-recall.md`)
- **Open** shows that session on the main screen and the sidebar at its level
  (like clicking it in the sidebar; counts as opening it).
- **Expand** shows the last four messages of the card (a fork's own messages,
  after the cut) with markdown; **Collapse** hides them again.
- **Send** opens a composer on the card (model, permissions, paste or drop
  images, ⌘⏎) that continues that session, exactly like the main composer
  (root) or the thread follow-up (fork). The card shows running and then the
  reply; several cards can run at once, a second send on a running card is
  refused with a message on the card.
- **Fork from a card:** highlight text in an expanded card, press **Fork from
  here**, ask: the new fork appears under that card without a reload.
- The tree polls every 2 s while open: running states, replies, new forks
  (also ones made elsewhere) and the sibling order update live.
- **Close** (or **T** / **Esc**) returns to the screen you came from: the same
  session, scroll position and open thread panel.

## Threads: answers come back to the UI

Highlight a passage, type a question and press **Ask here**. The app forks the
session (see below) and runs `claude -p --resume <fork-id> "<prompt>"` in the
background. The reply is read from the forked transcript and shown in the
thread panel, anchored to the highlighted message as a 💬 chip. Follow-ups in
the panel run `claude -p --resume` on the same fork, so the thread keeps its
context. "Open thread in Warp" hands the same session to a terminal; the panel
keeps tailing the transcript, so replies from the terminal show up too.
Each run is recorded (command, model, preset, exit status, cost reported by
Claude Code, output, and which transcript lines it produced); only one run per
session at a time, a second request is refused until the first finishes.

A headless run cannot show a permission prompt, so the app shows it instead:
while the run waits, each tool call that needs approval appears above the
composer, in the thread panel and on the tree card with **Allow / Deny /
Always** and the time left, and the session is tagged "needs approval" in the
sidebar. For a shell command (Bash) the box shows the whole command and scrolls
when it is long. For other tools it shows one line, with the full input behind
"full input". The buttons do nothing for the first half second, and for half a
second after you answer any request, so a double click cannot answer the next one.

**Always** allows the call and writes a rule, so that later calls like it do not
ask. "For this thread" covers this session only, not its forks. "For this
project" covers every session run in exactly the same directory, and asks you to
confirm first. What a rule covers:

- **Bash with a prefix**: the command is the prefix, or starts with it and a
  space. Spaces and line breaks at both ends of the command are ignored. A
  command containing `;` `&` `|` `` ` `` `$` `(` `)` `<` `>` or a line break
  inside it never matches. The app suggests the first two words, or the only
  word of a one-word command. It suggests nothing when the command contains one
  of those characters or any line break, when more than one space separates the
  first two words, when the second word is an option (`rm -rf`), when it starts
  by setting a variable (`FOO=1 make`), or when the program is on a fixed list
  of those that run other programs or code (shells, `python`, `node`, `sudo`,
  `npx`, `docker`, `find` and similar). `make` and `npm` are not on that list,
  so read the prefix before you accept it. You can type a prefix yourself; one
  that does not match the command at hand is refused.
- **Bash with "any command"**: every shell command, with no limit on what it
  touches.
- **Tools that name a file** (Edit, Write, NotebookEdit and others): every call
  on a file inside the directory the run was started in, with `..` and symlinks
  followed. A file outside it asks again each time: "Always" there allows only
  that one call, and its rule covers files inside the directory.
- **Any other tool**: every call. That includes search tools such as Grep, which
  are not limited to the run's directory.

The rules that apply to a session are listed near its prompt box (on a tree card,
after **Send**), each with an × to remove it.

A call nobody answers is denied after 5 minutes (setting `permission_timeout_s`,
1 to 3600 seconds), the run goes on without it, and the app says so once the run
has ended. So a run you leave alone can wait that long on every call that needs
approval, and its thread takes no other prompt until it ends. A new timeout
applies to later requests, not to one already waiting. With the setting
`permission_prompts` set to `false`, runs started from then on do not ask: calls
that need approval are denied.

**Settings** in the sidebar header has both settings and the list of all rules,
where each can be removed. Details: `docs/features/permission-approval.md`,
`docs/features/review-fixes.md`.

The **Perms** picker next to the model picker pre-approves tools for that
reply, so fewer calls have to ask:

| Preset | What it passes | Use when |
|---|---|---|
| your settings | nothing more | you want to be asked about everything your settings do not allow |
| auto | `--permission-mode auto` | the same classifier-based approval as interactive auto mode |
| accept file edits | `--permission-mode acceptEdits` | edits are fine, shell commands still ask |
| shell + edits + web | `acceptEdits` plus `--allowedTools Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch` | you want the thread to actually do work |
| bypass all | `--dangerously-skip-permissions` | throwaway or sandboxed directories only; never asks |

While approval prompts are on, every preset except **bypass all** also passes
`--mcp-config` and `--permission-prompt-tool`, which send the approval requests to
the app.

The choice is remembered per thread and as your default (both in the database). A more permanent fix
is an allow list in the project's `.claude/settings.json` (for example
`Bash(*)`), which applies to every run in that directory.

When Claude Code denied calls without asking the app ("requires approval", "was
blocked. For security, …", "you haven't granted it yet"), the app says so once
the run has ended, with the text of the first refusal, so you can pick a wider
preset for the next message. The note shows under the main composer and in the
thread panel. On a tree card it shows only when you expand the card or sent the
message from it. When the run failed, the error shows instead. The line about
calls that timed out or that you denied shows in all three places, on a tree
card without expanding it. Every run on an existing session also passes
`--add-dir` for the directories the session already worked in (the cwd of its
history and `cd` targets of its shell commands), so a headless resume can keep
reading and running there without asking.

## Nested threads (forking a fork)

A thread is an ordinary session, so it can be forked too. Highlight text inside
the thread panel and press "Fork from here": the new thread is cut from the
parent thread's transcript at that message, and shows up as a numbered chip
and inline mark inside the parent thread. The panel shows a breadcrumb trail
(session › thread › thread) and a BACK button to climb up. In the sidebar,
nested forks are indented one level per depth.

## New sessions and continuing in the app

**+ New** in the sidebar starts a session from scratch: pick the directory
(native folder dialog in the desktop window, or type it; known project
directories are suggested), a model and the first prompt. "Answer in the app"
runs `claude -p --session-id <id>` headlessly in that directory and opens the
transcript once it appears; Warp/Terminal run the interactive CLI there.

Every open transcript has a composer at the bottom. Sending runs
`claude -p --resume <session-id>` in the session's own directory, so any
session can be continued from the app, including ones started in a terminal.
Do not continue a session here while it is open in a terminal: both would
write to the same transcript.

## Markdown

Messages are rendered with [marked](https://github.com/markedjs/marked) in
GFM mode (tables, nested lists, task lists, strikethrough, headings, quotes,
links) and sanitised with DOMPurify. Both libraries (and d3 for the tree view)
are vendored in `static/vendor/` (versions in `static/vendor/VERSIONS`) so the
app works offline. Fork anchors are matched against
the rendered text, so they survive the markdown transformation.

## Images

Paste a screenshot (⌘V) or drop an image file into any prompt box: the new
thread form, the thread follow-up, the main composer or the new-session form.
Thumbnails appear under the box and can be removed before sending. Images are
sent as real image blocks: the backend switches that run to
`--input-format stream-json` and writes the prompt plus images to stdin, which
is the only headless path that carries images. They show inline in the thread
afterwards (click to enlarge). Images (yours and the copies Claude Code saves
to its scratch directory) are copied into the database and served from
`/api/attachment/<sha256>`, so they still show after `/private/tmp` is cleared. Images only work with "answer in the app", not
with the Warp/Terminal launch, which can only pass a text prompt.

## Model picker

Both the new-thread form and the follow-up box have a model dropdown. "Default"
uses whatever your Claude settings say (the app passes that model explicitly,
because `claude --resume` on its own would keep the session's last model); the aliases (`fable`, `opus`, `sonnet`,
`haiku`) always resolve to the latest of that family, and full IDs pin a
version. The choice is passed as `claude --model` for that reply only, is
remembered per thread for follow-ups, and every reply shows which model wrote
it. The list of models lives in `static/index.html` if you want to add one.

## How a fork works

1. The UI lists every session in the database (every transcript ever seen
   under `~/.claude/projects/*/*.jsonl`), newest message first, titled by
   Claude Code's AI title (or custom title, the thread question for forks,
   then the first prompt).
2. Highlight text in a message and click **Fork from here**. Messages after the
   highlighted one are dimmed: they will not be part of the new session.
3. Type your question and press **Start session** (or ⌘⏎). The backend:
   - ingests the parent transcript and checks the highlighted message is
     still at that line (the request carries its id; otherwise 409);
   - copies the transcript bytes up to and including the highlighted message
     into a new `<new-id>.jsonl` next to the original, rewriting only
     `sessionId` and dropping any tool call in the last message whose result
     would be missing;
   - records the thread (anchor, fork, prompt quoting the passage plus your
     question, run) in the database;
   - answers in the panel (`claude -p --resume <new-id> --output-format
     stream-json --verbose ...`), or opens Warp (via a launch configuration in
     `~/.warp/launch_configurations`) or Terminal.app running
     `cd <project> && claude --resume <new-id> "$(cat <prompt file>)"`.
4. The new session has the real conversation history (including tool calls and
   results) up to the fork point, so Claude answers in context. Forks appear in
   the list with a **fork** badge; the database records where each came from.
   Copies made outside the app (e.g. `claude --fork-session`) are detected
   from their shared message ids.

Original sessions are never modified.
