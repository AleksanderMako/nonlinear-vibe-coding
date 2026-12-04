# Commit link

Status: implemented (2026-12-04); implementation notes at the end. Specified 2026-12-04. Builds on the git facts the ingester already records
(`git_repo`, `directory.git_repo_id` / `git_toplevel` / `is_worktree`, `entry.git_branch`,
`entry.directory_id`, `pr_link`) and on the stored tool calls (`tool_call`, `v_tool_call`:
every Bash command with its output, every Edit / Write with its full input).

## Problem

The database records everything the agent did but not what became of it. The one outcome
signal available for free is the commit: an edit that is in a commit shipped, an edit that
is in no commit was discarded or hand-fixed. Today session → branch exists (per entry), but
session → commit does not, and there is no per-edit "did this survive" fact.

## Feature

Record the commits of every repository the app has seen, link each commit to the sessions
that produced it, and record for every Edit / Write call whether its text is present in a
linked commit. Three acquisition methods run together so that nothing is missed; the data
is additive (new tables only, nothing existing changes) and starts from installation, with
a backfill only where old data already contains the facts (method 1).

### Tables (migration `0009.commit-link.sql`)

Names and columns are the interface the API and tests rely on; types follow the existing
STRICT style.

```
commit         commit_id PK, git_repo_id → git_repo, sha TEXT (7..40 lowercase hex; full 40
               whenever the repo is on disk), branch TEXT (branch at acquisition, NULL if
               unknown), subject TEXT, body TEXT, author_name, author_email, authored_at,
               committed_at (ISO 8601 UTC), parents_json (JSON array of parent shas),
               discovered_via TEXT IN ('bash_output','hook','scan'), discovered_at,
               enriched INTEGER 0/1 (details filled from `git show`).
               UNIQUE (git_repo_id, sha). A short sha row is upgraded in place (same
               commit_id) when the full sha becomes known.
commit_file    commit_id → commit, path TEXT (repo-relative, forward slashes), change TEXT IN
               ('added','modified','deleted','renamed','other'), old_path TEXT,
               additions INTEGER, deletions INTEGER. UNIQUE (commit_id, path).
session_commit session_id → session, commit_id → commit, method TEXT IN
               ('agent_commit','content','files'), tool_call_id (the Bash call, for
               agent_commit), matched_files INTEGER, matched_edits INTEGER, linked_at.
               UNIQUE (session_id, commit_id); the row keeps the strongest method
               (agent_commit > content > files).
edit_outcome   tool_call_id PK → tool_call (an Edit, Write, MultiEdit or NotebookEdit call),
               commit_id → commit (NULL when no linked commit touches its file),
               survived INTEGER 0/1 (NULL when commit_id is NULL), checked_at.
commit_queue   queue_id PK, received_at, payload_json, status IN ('pending','done','failed'),
               error. Hook deliveries that could not be processed immediately.
git_repo       gains commit_scanned_at TEXT (NULL = never scanned).
```

Views: `v_commit` (commit joined with git_repo: slug, common_dir, file count, linked
session count) and `v_session_commit` (session_commit joined with commit and the session's
title via `v_session_title`). `v_app_tables` lists the new app tables so export / purge /
health keep working.

### Method 1: the agent's own git commands (`bash_output`)

Every stored Bash call whose command runs `git commit` (any form: `-m`, `-am`, `-q`,
`--amend`, heredoc messages, chained with `&&`, prefixed by `cd dir &&`) and succeeded
(`is_error = 0`) is resolved to the commit(s) it made, in this order:

1. **git's own line.** git prints `[<branch> <sha>] <subject>` or `[<branch> (root-commit)
   <sha>] <subject>` on success; every such line in the stored result is a commit, with
   `branch` and `subject` from the line.
2. **By time, the repo on disk.** Without such a line (the agent usually runs `git commit -q
   ... && git log --oneline -3`, or `-q` with nothing after), the commits of the repo, on any
   branch, whose committer date falls in `[called_at − 60 s, result_at + 60 s]` are the ones
   the call made: one match → that commit, several (two commits in one call, a rebase) →
   each of them, none → nothing.
3. **The `git log --oneline` hint, the repo not on disk.** When the command runs `git log` or
   `git rev-parse` after the `git commit`, the first output line of the form `<sha> <subject>`
   (7-40 hex, or a bare sha) is the new commit (short sha, upgraded later like any other).
   Never when the output says the commit failed (`nothing to commit`, `no changes added to
   commit`, `fatal:`, `error:`), and hex-prefixed lines of a command without `git log` /
   `rev-parse` are not commits.

Each commit found becomes a commit row with `discovered_via = 'bash_output'` (a commit
already known keeps its original `discovered_via`) and a `session_commit` row with method
`agent_commit` and that `tool_call_id`. The repo is the one of the call's entry directory
(`entry.directory_id` → `directory.git_repo_id`); when the command starts with `cd <dir> &&`
(or runs `git -C <dir> commit`), that directory decides. A failed call (`is_error = 1`)
records nothing, and neither does a call in which none of the three finds a commit.
`--amend` produces a new commit row (the old one stays; it is simply no longer on the
branch).

`gh pr create` output (a PR URL on the last line) and `git push` output that prints a
"Create a pull request" URL are parsed too: a PR URL whose repository matches the repo's
`github_slug` becomes a `pr_link` row for the session when none exists for that URL.

This method runs on ingest for every new Bash call, and `python -m forks commits link`
re-runs it over the whole database (idempotent; this is the backfill of old sessions).

### Method 2: a post-commit hook (`hook`)

`python -m forks hook install` makes every commit made by hand in any repository on this
machine reach the app:

- It writes `<app data>/git-hooks/post-commit` (and `post-rewrite`, for `--amend` and
  rebases) and sets `git config --global core.hooksPath <app data>/git-hooks`. The
  previous value of `core.hooksPath`, if any, is saved in `<app data>/git-hooks/previous`
  and the installed hooks **chain**: before recording, they run the repository's own
  `$GIT_DIR/hooks/<name>` when it exists and is executable, and the previously configured
  hooks directory's hook when there was one, with the same stdin and arguments.
- The hook is a POSIX shell script with no Python dependency. It never fails the commit:
  every exit path is `exit 0`, network calls time out after 2 seconds, and errors are
  silent.
- It records `{sha (full, from git rev-parse HEAD; for post-rewrite every new sha from
  stdin), branch, common_dir, toplevel, hook, time}` by `POST /api/commits` to the running
  app. The app's port is read from `<app data>/port` (written on every start, removed on
  clean stop); when the file is missing, the app does not answer or returns an error, the
  hook appends the same JSON as one line to `<app data>/commit-queue.jsonl`. The scheduler
  sweep moves lines from that file into `commit_queue` and processes them; the file is
  truncated only after its lines are safely in the database.
- `python -m forks hook uninstall` removes the hooks directory and restores the previous
  `core.hooksPath` (unsets it when there was none). `python -m forks hook status` prints
  whether the hooks are installed and whether `core.hooksPath` points at them.
- Git's `GIT_CONFIG_GLOBAL` environment variable is honoured by the install / uninstall
  commands (they call `git config --global`, which reads it), so tests never touch the real
  global configuration. `CLAUDE_FORKS_HOME` moves the hooks directory and the queue.

### Method 3: a periodic scan (`scan`)

For every `git_repo` whose `common_dir` exists on disk, the scheduler runs `git log` and
records every commit it does not have yet, with `discovered_via = 'scan'`. The scan is
incremental: `--all` (every branch, so worktree branches count) since
`commit_scanned_at` minus one hour; the first scan of a repo goes back to the timestamp of
the app's earliest entry in that repo minus one day (not the whole history). Each repo is
scanned at most every `commit_scan_interval_s` seconds (app setting, default 300) inside
the 60 s sweep, and `python -m forks commits scan` / `POST /api/commits/scan` scan every
repo now. A repo that is not on disk is skipped silently. Scanning must not block ingest:
one repo at a time, a `git` call that takes longer than 30 s is abandoned for that sweep.

### Enrichment

Any commit whose repo is on disk is enriched (`enriched = 1`) from git: full sha, parents,
author, dates, subject, body and the files (`commit_file`, from the raw diff and numstat; a
merge commit's first-parent diff). It upgrades a short sha to the full one and replaces the
git-derived fields. Commits are enriched **in batches per repo** (up to 200 shas per batch:
one `git cat-file --batch-check` to resolve them, one `git log --no-walk --stdin` for the
details), so the first scan of a repo with thousands of commits takes seconds, not one
process per commit. The periodic sweep enriches for at most 30 s (at least one batch) and
leaves the rest for the next sweep; `commits scan`, `POST /api/commits/scan` and `commits
link` enrich everything. A commit of a repo that is not on disk keeps what its method knew.

### Attribution (linking)

Linking runs after every new commit and after every ingest that added Edit / Write calls;
it is idempotent and `python -m forks commits link` runs it over everything.

For a commit C of repo R with files F and commit time T:

- **agent_commit**: the session whose Bash call produced C (method 1). Always linked.
- Candidates for the other methods: sessions with at least one Edit / Write / MultiEdit /
  NotebookEdit call whose `file_path` lies inside a directory of R (the call's entry
  directory has `git_repo_id = R`, or the path's realpath starts with a `git_toplevel` of
  R, worktrees included), whose repo-relative path is in F, and whose `called_at` is in
  `[T − 14 days, T + 5 minutes]`.
- **content**: a candidate session with at least one such call whose edit survived in C
  (definition below). `matched_edits` counts them.
- **files**: a candidate session with file and time overlap only. `matched_files` counts
  the files.
- A session links to many commits and a commit to many sessions. A pair keeps the strongest
  method; re-running never downgrades.

**Survival of an edit in commit C** (`edit_outcome`): take the file at that commit
(`git show C:path`). For Edit / MultiEdit, every non-blank line of `new_string` (every
edit's, for MultiEdit) occurs in that file, and when `new_string` is empty, `old_string`
does not; for Write and NotebookEdit, every non-blank line of the written content occurs
in it. A deleted file never survives an edit. Comparison trims trailing whitespace of each
line. An edit whose file is touched by several linked commits keeps the newest commit in
which it survived, else the newest that touched the file (survived = 0). Calls on files no
linked commit touches get `commit_id = NULL` (unshipped so far); every later run
re-checks them.

### API

- `GET /api/commits?session=<id>` → `{"commits": [...]}`, newest first, each
  `{sha, short_sha, branch, subject, committed_at, discovered_via, method, repo: {slug,
  common_dir}, files: [path…], edits: {total, survived, lost}}` where `edits` counts the
  session's edit calls whose outcome points at that commit. Unknown session → 404.
- `GET /api/commits?sha=<sha or prefix ≥ 7>` → `{"commit": {...as above, without method and
  edits...}, "sessions": [{session_id, title, method, matched_edits, matched_files}]}`. No
  match → 404, several commits matching a prefix → 409 with the candidates' shas.
- `GET /api/commits?unshipped=<session id>` → `{"edits": [{tool_call_id, tool, file_path,
  called_at}]}`: the session's edit calls with no commit (`commit_id IS NULL`).
- `POST /api/commits` body `{sha, common_dir | toplevel, branch?, hook?, time?}` →
  200 `{commit: {...}, linked: <n sessions>, queued: false}`. Validation failure (no sha,
  sha not hex, neither directory given) → 400. A directory that is not a known repo and
  not on disk → 404. A repo known but the enrichment or linking failing → the row is still
  recorded and the response says `queued: true` (processed by the next sweep).
- `POST /api/commits/scan` → 200 `{repos: n, scanned: n, new_commits: n, linked: n}`.
- `GET /api/health` gains `commits: {commits, links, edits_checked, edits_unshipped,
  queue_pending}`.
- `GET /api/session` and `/api/tree` cards gain `commit_count` (linked commits of that
  session) so the UI can show a chip.

### CLI

```
python -m forks commits scan            # scan every repo on disk now
python -m forks commits link            # method 1 backfill + attribution over everything
python -m forks commits list SESSION    # the session's commits (sha, branch, subject, method, edits)
python -m forks commits show SHA        # the commit and its sessions
python -m forks hook install|uninstall|status
```

### UI (minimal, not part of the blind acceptance)

The session header and the tree card show a `N commits` chip when `commit_count > 0`;
hovering lists `short sha · subject` per commit.

## Acceptance

1. An ingested session whose Bash call ran `git commit` and printed `[main 1a2b3c4] msg`
   has a commit row (`bash_output`) and a `session_commit` row with method `agent_commit`
   pointing at that Bash call, after ingest alone, no scan. The same holds without git's
   line: `git commit -q -m x && git log --oneline -3` or a silent `git commit -q`, with the
   repo on disk (the commit made during the call, by committer time), and `git commit -q
   ... && git log --oneline -3` with the repo absent (the first oneline line, short sha). A
   failed `git commit` records nothing, also when a chained `git log` printed older commits.
   `commits link` turns the earlier `content` / `files` links of such agent-made commits
   into `agent_commit`.
2. With the repo on disk, that commit is enriched: full sha, author, committed_at, files
   with change kinds; `edit_outcome` rows exist for the session's Edit / Write calls on
   those files with the right `survived` value.
3. `POST /api/commits` from a repo the app knows records the commit (`hook`), enriches it,
   links it to the session that edited its files (`content` when the edit text is in the
   file, `files` otherwise), and a second identical POST changes nothing (counts unchanged).
4. `python -m forks hook install` under a temporary `GIT_CONFIG_GLOBAL` and
   `CLAUDE_FORKS_HOME` writes the hooks, sets `core.hooksPath` there; a real `git commit` in
   a test repo then reaches the app when it runs (commit appears via `GET /api/commits`),
   and lands in `commit-queue.jsonl` when it does not, from where the next sweep records
   it. A pre-existing repo-local post-commit hook still runs. `uninstall` restores the
   previous `core.hooksPath`. The commit succeeds even when the app is unreachable.
5. `POST /api/commits/scan` on a repo with commits made outside any session records them
   (`scan`), does not duplicate commits already known from methods 1 or 2 (the row keeps
   its original `discovered_via`), and a second scan reports `new_commits: 0`.
6. Attribution window: an edit 15 days before the commit is not linked; an edit 2 minutes
   after it is; an edit in another repo with the same relative path is not.
7. Method precedence: a commit known as `files` becomes `content` when a later run finds
   the surviving edit; it never goes back; `agent_commit` wins over both.
8. `GET /api/commits?unshipped=` lists an edit on a file no commit touched and stops listing
   it once a commit containing its text is recorded.
9. Short sha from method 1 (repo not on disk at ingest) is upgraded in place to the full sha
   by a later scan or POST, keeping its commit_id and links.
10. `python -m forks health` stays ok after all of the above; export and purge include /
    ignore the new tables as they do the other app tables; `tests` pass.

## Non-goals

Squash-merge tracking across rewritten shas (the PR link is the bridge), reading
`~/.claude/file-history` backups, storing Claude Code's structured patches, any UI beyond
the chip.

## Implementation notes

Code: `forks/commits.py` (methods 1 and 3, queue, enrichment, attribution, outcomes, read side),
`forks/hooks.py` (method 2), migration `forks/migrations/0009.commit-link.sql`, routes in `server.py`,
CLI in `forks/__main__.py`, port file in `forks/instance.py`, tests in `tests/test_commit_link.py`.

- **`commit` is an SQL keyword.** The table exists under that name but every statement has to quote it
  (`SELECT * FROM "commit"`); the export quotes every table name.
- **When things run.** Method 1 and the attribution of new Edit / Write calls run after every ingest (full
  scan and the live tail), over the tool calls whose call or result block is newer than a block-id
  watermark (`app_setting.commit_link_watermark`, never restored from an export). The scheduler's 60 s
  loop (including the first sweep at start) drains the hook queue, scans the repositories that are due,
  and enriches what is pending. A manual rescan (`POST /api/ingest`, `forks ingest`) drains the queue and
  enriches but does not scan; `forks commits scan` / `POST /api/commits/scan` drain the queue and scan
  every repo. Git never runs inside a write transaction; every git call has a timeout (10 s, 30 s for
  the scan's `git log`), and failures are logged and never reach ingest.
- **Repository of a Bash call.** `cd <dir> &&` / `cd <dir>;` at the start of the command and `git -C <dir>
  commit` decide (relative to the call's cwd). A directory the full scan has not checked yet is checked on
  the spot. A directory that is not on disk and lies under no known toplevel gets a `git_repo` row at
  `realpath(<dir>)/.git` so the commit can still be recorded (A9); a later scan or POST finds that repo
  once it is on disk there. If such a commit was made from a subdirectory of a never-seen repo, the guess
  does not match the real common dir.
- **Times.** Before enrichment `committed_at` is the Bash result's timestamp (method 1) or the hook's
  `time`; enrichment replaces every git-derived field with git's values (committer / author dates as
  UTC `YYYY-MM-DDTHH:MM:SSZ`), keeping `branch` and `discovered_via`. A merge commit's files are its
  first-parent diff. Enrichment uses `--raw --numstat -z` (the name-status of `--raw`, which
  combines with `--numstat`; `--name-status --numstat` together drop the numbers), batched as described
  under Enrichment. The survival check reads file contents the same way: one `git cat-file --batch` per
  repo and 500 files instead of a `git show` per file. The scan inserts its new rows in one transaction.
  Measured: the first scan of a repository with 3,000 commits (recorded, enriched, linked) takes 1.5 s
  (`tests/test_commit_link.py::test_first_scan_of_thousands_of_commits_is_batched`).
- **Method 1 by time.** The time path uses `git log --all --source --since/--until` and keeps commits whose
  committer date (`%ct`) is in the window; `branch` is the ref the commit was reached from (`refs/heads/…`).
  It can also pick up a commit made by hand, or by another session, in the same repo during the call: that
  commit is then linked as `agent_commit` to this call too. A call that made no commit does not create a
  `git_repo` row for an unknown directory (the guess described above is made only when there is a commit
  to record).
- **Survival.** "Occurs in the file" is a substring test against the file with trailing whitespace trimmed
  per line, one test per non-blank line of `new_string` / the written content. An edit whose
  `new_string` is blank survives when its (trimmed) `old_string` block no longer occurs. For `.ipynb`
  files the cells' sources are compared, not the JSON. Calls that changed nothing — an error result
  (`is_error = 1`) or a rejected approval — are not candidates and get no `edit_outcome` row (an existing
  one is removed when the result turns out to be an error).
- **Window for outcomes too.** An edit is judged only against linked commits in its
  `[T − 14 days, T + 5 minutes]` window, `agent_commit` ones included, so an edit made after the agent's
  commit stays unshipped instead of being judged lost against the older commit.
- **Hooks.** The repository's own hook is `$GIT_DIR/hooks/<name>` when it exists, else the common dir's
  (`git rev-parse --git-common-dir`, which is where git itself looks in a worktree); a relative previous
  `core.hooksPath` is resolved against the toplevel (git's rule), `~/` against `$HOME`. A chained hook's
  exit status is ignored. `git commit --amend` runs both hooks, so the new sha is delivered twice
  (post-commit and post-rewrite); deliveries are idempotent. The app data path is written into the
  scripts at install time. `hook status` always exits 0.
- **Queue file.** The sweep renames `commit-queue.jsonl` aside, inserts its lines into `commit_queue`,
  commits, then deletes the renamed file and leaves an empty `commit-queue.jsonl` (lines a hook appends
  meanwhile go to the new file). A line that is not JSON becomes a `failed` row. A queue row whose
  processing fails (repository unknown and not on disk, sha not in the repository) becomes `failed` with
  the error; a POST whose enrichment or linking fails adds a `pending` row (`queued: true`) that the next
  sweep processes once.
- **PR links.** Only URLs of the form `https://github.com/<owner>/<repo>/pull/<n>` are recorded (from `gh
  pr create` and `git push` output; the last one in the output): `pr_link.pr_number` is NOT NULL, so the
  `.../pull/new/<branch>` "Create a pull request" URL that `git push` prints for GitHub cannot become a row.
  The row takes the `(file_id, seq)` of the tool result's transcript line.
- **Ambiguity.** `GET /api/commits?sha=` answers 409 only when the prefix matches different shas; the same
  sha known in two clones of one repository returns the row with the most linked sessions.
- **API extras.** Commit objects also carry `commit_id`, `body`, `author_name`, `author_email`,
  `authored_at`, `parents`, `enriched`, `discovered_at` and `file_changes` (path, change, old_path,
  additions, deletions); session commit entries also carry `matched_files` / `matched_edits`;
  `/api/session` and tree nodes carry `commits: [{short_sha, subject}]` for the chip's hover, and
  `/api/sessions` rows carry `commit_count` as well.
- **Export / restore / purge.** The five tables are in `v_app_tables`, so the export includes them; a
  restore skips them (they point at `git_repo` and `tool_call` rows whose ids a rebuild changes; `commits
  link` and the scan rebuild them). Purge is unchanged: `edit_outcome` rows go with their tool calls
  (cascade), `session_commit.tool_call_id` becomes NULL.
- **Migration.** `ALTER TABLE git_repo ADD COLUMN commit_scanned_at` works on a STRICT table, but SQLite then
  returns the rows of its internal check, which yoyo prints; `forks/migrate.py` now discards yoyo's stdout
  so the CLI's JSON stays clean. Older tests that pinned `user_version` = 8 / the last migration id were
  updated (including `tests/test_merge_blind.py`).
