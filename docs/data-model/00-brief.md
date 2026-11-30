# Brief: a persisted data model for the Claude session fork app

This file is the shared context for a four-stage pipeline: database designer,
critic, implementer, black-box tester. Every agent reads it first.

## What the app is

Repo: `/Users/aleksandermako/Desktop/nonlinear-vibe-coding` (Python 3.14 stdlib
HTTP server `server.py`, native window via pywebview in `app.py`, single-page UI
in `static/index.html`, README documents every feature). Run with `./run.sh`
or `.venv/bin/python server.py` (port 8765 for the browser).

It is a desktop UI over Claude Code (the `claude` CLI, v2.1.x) transcripts:

- Lists every Claude Code session on the machine by recency, opens a transcript.
- "Fork from here": highlight a passage in a message, ask a question. The app
  copies the session transcript up to and including that message into a new
  transcript file under a new session id (rewriting `sessionId` on each line,
  dropping unanswered `tool_use` blocks in the last message) and runs
  `claude -p --resume <new-id> "<prompt>"` headlessly in the session's working
  directory. The reply is read back from the forked transcript and shown as a
  thread. Follow-ups run `claude -p --resume` again on the same fork.
- Threads are anchored to the exact highlighted passage (selection text and a
  character offset into the message are stored); chips under the message and
  inline marks link to the thread. Forks of forks (nesting) are supported, with
  breadcrumbs.
- A model picker (`--model`), a permission preset picker (`--permission-mode`,
  `--allowedTools`, `--dangerously-skip-permissions`), image attachments (sent
  as stream-json stdin; Claude Code stores the image to its scratchpad and
  records a marker `[Image: source: /path.png]` in the user message), a
  composer to continue any session, a "new session" flow with a chosen
  directory, and launching a thread interactively in Warp/Terminal.
- Original sessions are never modified.

## Current persistence (what must be replaced)

- `forks.json` (gitignored, at repo root): `{fork_id: {root, source, path, cwd,
  line, role, selection, offset, question, model, perm, created}}`. `source`
  is the parent session/fork id, `line` is the 0-based line number of the cut
  message in the parent transcript, `offset` is the character offset of the
  selection within the rendered message text. Roots created from the UI have
  `root: true`, `source: null`, `line: -1`.
- `prompts/<id>.txt`: the composed first prompt for forks launched in a
  terminal.
- In-memory `PROCS` dict: running headless subprocesses per session id (stdout,
  stderr, exit code). Lost on restart.
- Everything else (sessions, messages, tool calls, models used, images, titles,
  working directories, git branches, costs) is re-parsed from Claude Code's
  own files on every request.

## Claude Code's on-disk data (the ingestion source)

All under `~/.claude/` (real machine of the user; agents may read it, must
never modify it):

- `projects/<encoded-cwd>/<session-id>.jsonl`: one transcript per session.
  `<encoded-cwd>` is the realpath of the working directory with every
  non-alphanumeric character replaced by `-` (so it is lossy; the real cwd is
  on each message line). One JSON object per line. Observed line `type`s and
  their keys, from a survey of 60 files:
  - `user`: `message{role, content}` where content is a string or a list of
    blocks (`text`, `tool_result{tool_use_id, content, is_error}`, `image{source{type:base64, media_type, data}}`);
    plus `uuid`, `parentUuid`, `timestamp`, `sessionId`, `cwd`, `gitBranch`,
    `version`, `isSidechain` (subagent transcript), `isMeta`,
    `isCompactSummary`, `promptId`, `turnPosition`, `permissionMode`,
    `toolUseResult`, `imagePasteIds`, `origin{kind}`, `userType`, `entrypoint`, `slug`.
  - `assistant`: `message{model, id, role, content[], stop_reason, usage{...}}`,
    content blocks `text`, `thinking{thinking, signature}`, `tool_use{id, name, input}`;
    plus `uuid`, `parentUuid`, `timestamp`, `requestId`, `requestedModel`,
    `effort`, `thinkingDurationMs`, `apiError`, `isApiErrorMessage`, `cwd`, `gitBranch`, `version`, `isSidechain`.
  - `system`: `subtype`, `content`, `level`, `compactMetadata`, `hookInfos`, `toolUseID`, `durationMs`, `stopReason`, ...
  - `attachment`: environment snapshots etc. (`attachment{type, ...}`, `rendered`).
  - per-session metadata lines (no uuid): `ai-title{aiTitle}`, `custom-title{customTitle}`,
    `last-prompt{lastPrompt, leafUuid}`, `mode`, `permission-mode{permissionMode}`,
    `session-owner{accountUuid, organizationUuid}`, `tools-used{tools}`,
    `cost-state{totalCostUSD, modelUsage{<model>{inputTokens, outputTokens, cacheReadInputTokens, costUSD,...}}, totalDuration, ...}`,
    `pr-link{prNumber, prRepository, prUrl}`, `frame-link`, `queue-operation`,
    `api-request`, `api-request-blob`, `api-request-shape`, `file-history-snapshot`,
    `file-history-delta`, `atis-latch`, `artifact-*`.
  - Messages form a tree via `parentUuid` (a transcript can contain branches;
    Claude Code's `/rewind` and `--fork-session` produce them). `isSidechain`
    lines belong to subagents.
  - A `-p` run with `--input-format stream-json` and an image stores the
    image inline (base64) AND a separate `isMeta` user line with the marker
    `[Image: source: <scratchpad path>]` after Claude Code saves it to disk.
- `projects/<encoded-cwd>/sessions-index.json`: `{version, originalPath,
  entries[{sessionId, fullPath, projectPath, created, modified, fileMtime,
  firstPrompt, summary, messageCount, gitBranch, isSidechain}]}`. Not always
  present and not always complete; `summary` is the AI title.
- `history.jsonl`: one line per prompt typed in any session:
  `{display, pastedContents, timestamp, project}`.
- `settings.json` (global: model, hooks, permissions, mcpServers, autoMode...),
  `<project>/.claude/settings.json` and `settings.local.json` (per project:
  permissions allow/deny lists), `~/.claude/projects/<encoded>/memory/*.md`
  (auto-memory files with YAML frontmatter), `session-env/<session-id>/`,
  `file-history/<session-id>/` (file backups per session), `sessions/`
  (process locks/keys), `shell-snapshots/`, `paste-cache/`, `skills/`,
  `commands/`, `plugins/`, `mcp-servers/`.
- Claude Code's scratchpad per session: `/private/tmp/claude-<uid>/<encoded-cwd>/<session-id>/{scratchpad,images,tasks}`.
- Project files: `CLAUDE.md` (repo root and `~/CLAUDE.md`), `.claude/` dirs.

The app's own "list sessions" currently derives: title (summary → firstPrompt →
first user text, tags stripped), last-message timestamp from the file tail,
real cwd from message lines, message count, fork depth.

## Goals for the data model

1. A professional relational schema in SQLite that captures every entity and
   concept above that matters to the app or to a future one: machines/users,
   projects (working directories, git repos, branches), sessions and their
   lineage (fork-of, cut point, root vs. fork, sidechains, Claude Code's own
   branches via parentUuid), messages and content blocks (text, thinking,
   tool_use, tool_result, image), tool calls paired with their results,
   attachments/images (stored files and inline), models and per-message model
   usage/cost, titles (AI, custom, first prompt), prompts composed by the app,
   anchors (selection text + offset + resolved position), runs (headless
   invocations: command, flags, model, permission preset, stdin payload,
   stdout/stderr, exit code, timing, which messages they produced), launch
   targets (inline, Warp, Terminal), permission presets, settings and memory
   files, PR links, costs. Prefer normalised tables with real keys and
   constraints; use JSON columns only for genuinely open-ended payloads.
2. Ingestion: it must be possible to (re)build the whole model from a machine
   like the user's by scanning `~/.claude` and the project directories.
   Ingestion must be idempotent and incremental (transcripts are append-only
   files that grow while sessions run; re-scanning should pick up new lines
   cheaply, e.g. by remembering byte offsets or line counts per file, and
   must tolerate truncated last lines and unknown line types). Claude Code's
   files remain the source of truth for transcripts; the database is a
   queryable model over them plus the app's own data (forks, anchors, runs).
3. Most app functionality should become queries over this model: session
   list with titles/recency/depth, transcript view, thread view (messages after
   the cut), children of a message/thread, anchors per message, running state,
   costs per session/model, search across messages, etc.
4. Battle-tested over custom: pick well-known packages and patterns (for
   example SQLAlchemy Core/ORM or plain `sqlite3` with a tiny migration runner
   such as `yoyo-migrations`/`alembic`/`caribou`; FTS5 for search; WAL mode;
   `PRAGMA foreign_keys`). Study how comparable tools model the same thing
   before designing: chat transcript stores (e.g. how open-source chat UIs,
   LLM logging tools like `llm`'s SQLite logs by Simon Willison, LangSmith/
   Langfuse traces, and git-like DAG models) represent conversations,
   branches, tool calls and runs. Cite what you borrowed.
5. Do not cut corners. Surface trade-offs explicitly and choose. Keep the
   schema readable: a newcomer should understand it from the DDL and a short
   entity description.

## Principles for every agent

- Prefer battle-tested concepts and packages; custom code is the last resort.
- Study the industry first: read the docs/source of the tools you borrow
  from, and say what you borrowed and why.
- Read real data on this machine before deciding; do not design from the
  summary above alone. Never modify anything under `~/.claude`.
- Write your deliverable to `docs/data-model/` in the repo as Markdown (and
  `.sql`/`.py` where relevant), and keep it self-contained.
- Package installs go into the repo's `.venv` (`.venv/bin/pip install ...`)
  and must be recorded in a `requirements.txt` at the repo root.
