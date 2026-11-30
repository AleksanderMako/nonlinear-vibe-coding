# Claude Session Forks

Browse your Claude Code sessions by recency, open one, highlight any passage,
and start a new Claude session that continues from exactly that point.

## Run

    ./run.sh            # native window (pywebview)
    ./run.sh --browser  # same UI in your default browser

## Threads: answers come back to the UI

Highlight a passage, type a question and press **Ask here**. The app forks the
session (see below) and runs `claude -p --resume <fork-id> "<prompt>"` in the
background. The reply is read from the forked transcript and shown in the
thread panel, anchored to the highlighted message as a 💬 chip. Follow-ups in
the panel run `claude -p --resume` on the same fork, so the thread keeps its
context. "Open thread in Warp" hands the same session to a terminal; the panel
keeps tailing the transcript, so replies from the terminal show up too.
Headless runs can use any tool your settings already allow; anything that
needs a permission prompt is denied, so threads are best for questions rather
than big edits (use "open in Warp" for those).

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
links) and sanitised with DOMPurify. Both libraries are vendored in
`static/vendor/` so the app works offline. Fork anchors are matched against
the rendered text, so they survive the markdown transformation.

## Model picker

Both the new-thread form and the follow-up box have a model dropdown. "Default"
uses whatever your Claude settings say; the aliases (`fable`, `opus`, `sonnet`,
`haiku`) always resolve to the latest of that family, and full IDs pin a
version. The choice is passed as `claude --model` for that reply only, is
remembered per thread for follow-ups, and every reply shows which model wrote
it. The list of models lives in `static/index.html` if you want to add one.

## How a fork works

1. The UI lists every transcript under `~/.claude/projects/*/*.jsonl`, newest
   message first, using `sessions-index.json` for titles.
2. Highlight text in a message and click **Fork from here**. Messages after the
   highlighted one are dimmed: they will not be part of the new session.
3. Type your question and press **Start session** (or ⌘⏎). The backend:
   - copies the transcript up to and including the highlighted message into a
     new `<new-id>.jsonl` next to the original, rewriting `sessionId` and
     dropping any tool call in the last message whose result would be missing;
   - writes a prompt file quoting the highlighted passage plus your question;
   - opens Warp (via a launch configuration in `~/.warp/launch_configurations`)
     or Terminal.app running
     `cd <project> && claude --resume <new-id> "$(cat prompt.txt)"`.
4. The new session has the real conversation history (including tool calls and
   results) up to the fork point, so Claude answers in context. Forks appear in
   the list with a **fork** badge; `forks.json` records where each came from.

Original sessions are never modified.
