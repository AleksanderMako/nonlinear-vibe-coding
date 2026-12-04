# Commit link: blind test plan

Written from `docs/features/commit-link.md` (the spec), the public docs (`README.md`,
`docs/data-model/03-schema.sql`, `04-interface.md`) and the test harness
(`tests/conftest.py`, `tests/test_merge_blind.py`, the fixtures) only. The implementation
was not read. Suite: `tests/test_commit_link_blind.py`. Everything is driven through the
HTTP API of an in-process server, through `python -m forks ...` subprocesses, real `git`
repos built in `tmp_path`, and read-only queries of the tables the spec names.

Isolation for every test: `CLAUDE_FORKS_HOME` = a temp dir (the `env` fixture),
`GIT_CONFIG_GLOBAL` = a temp file, `GIT_CONFIG_NOSYSTEM=1`, author / committer set by env
and `-c user.name/-c user.email`. Session transcripts are crafted `.jsonl` files in
`<fixture claude dir>/projects/<encoded cwd>/` with Claude Code's shape (assistant
`tool_use` blocks, user `tool_result` blocks plus `toolUseResult`).

Times: the transcripts and the commits use timestamps relative to the real clock (a base
`T0` about 20 minutes ago), so the incremental scan (`commit_scanned_at` minus one hour)
and the first-scan window (earliest entry minus one day) behave as in real use.

## (a) The spec's acceptance items

| # | Item | Tests |
|---|---|---|
| A1 | Ingested `git commit` Bash call printing `[main 1a2b3c4] msg` → `commit` row (`bash_output`) + `session_commit` `agent_commit` with that `tool_call_id`, after ingest alone; a failed `git commit` records nothing. | `test_a1_*` |
| A2 | Repo on disk → that commit enriched (full sha, author, committed_at, files with change kinds); `edit_outcome` rows for the session's Edit / Write calls on those files with the right `survived`. | `test_a2_*` |
| A3 | `POST /api/commits` from a known repo records (`hook`), enriches, links (`content` / `files`); a second identical POST changes nothing. | `test_a3_*` |
| A4 | `hook install` under temp `GIT_CONFIG_GLOBAL` / `CLAUDE_FORKS_HOME` writes the hooks and sets `core.hooksPath`; a real commit reaches the running app; with the app down it lands in `commit-queue.jsonl` and the next sweep records it; a repo-local post-commit still runs; `uninstall` restores the previous `core.hooksPath`; the commit succeeds with the app unreachable. | `test_a4_*` |
| A5 | `POST /api/commits/scan` records commits made outside any session (`scan`), does not duplicate commits known from methods 1/2 (original `discovered_via` kept), second scan `new_commits: 0`. | `test_a5_*` |
| A6 | Window: an edit 15 days before the commit is not linked, 2 minutes after is, another repo with the same relative path is not. | `test_a6_*` |
| A7 | Precedence: `files` → `content` on a later run, never back; `agent_commit` wins over both. | `test_a7_*` |
| A8 | `?unshipped=` lists an edit on a file no commit touched, stops once a commit containing its text is recorded. | `test_a8_*` |
| A9 | A short sha from method 1 (repo not on disk at ingest) is upgraded in place by a later scan or POST, same `commit_id` and links. | `test_a9_*` |
| A10 | `forks health` ok after all of the above; export / purge treat the new tables like the other app tables. | `test_a10_*` |

## (b) Additional criteria

Each cites the spec clause it derives from, or "own".

1. **B1 cd-prefix decides the repo** (Method 1, "when the command starts with `cd <dir> &&`"): a session in repo R1 running `cd /abs/R2 && git commit` records the commit in R2, not R1.
2. **B2 commit lines in other output / other commands** (Method 1, "whose command runs `git commit`"): a `[main abc1234] x` line printed by a command that is not a git commit (`cat notes.txt`) records nothing; a `git commit` chained after other output (`echo ... && git add -A && git commit`) is still parsed.
3. **B3 several commits in one Bash call** (own): `git commit -m a && git commit -m b` records two commits, both `agent_commit` on the same `tool_call_id`.
4. **B4 root commit, branch with slashes, heredoc message, unicode subject** (Method 1 formats): `[feature/commit-link (root-commit) <sha>] Résumé ✓` gives branch `feature/commit-link`, subject `Résumé ✓`.
5. **B5 is_error wins over a bracket line** (Method 1, "a failed call (is_error = 1 ...) records nothing"): `git commit && npm test` that printed the commit line but exited 1 records nothing; a successful call without a `[...]` line records nothing.
6. **B6 idempotence of every command** (Linking "idempotent", Method 1 "idempotent"): `commits link` twice, `commits scan` twice, `POST /api/ingest` twice, `hook install` twice leave every count unchanged; `hook install` twice does not save its own directory as "previous" (uninstall still restores the original value).
7. **B7 uninstall with no previous value unsets `core.hooksPath`** (Method 2, "unsets it when there was none"); `hook status` reports both states.
8. **B8 hook chaining to the previously configured hooks directory** (Method 2, "and the previously configured hooks directory's hook"), with the same arguments; a failing repo-local hook does not stop the recording.
9. **B9 stale port file / app answering an error / app hanging** (Method 2, "missing, the app does not answer or returns an error", "time out after 2 seconds"): each lands in the queue and the commit returns 0 within a few seconds.
10. **B10 never fail the commit even when the queue cannot be written** (Method 2, "errors are silent", "every exit path is exit 0").
11. **B11 corrupt queue line** (own): a garbage line in `commit-queue.jsonl` does not block the valid line next to it; the app stays healthy and nothing stays pending.
12. **B12 port file lifecycle** (Method 2, "written on every start, removed on clean stop").
13. **B13 amend** (Method 1 "`--amend` produces a new commit row (the old one stays)"; Method 2 `post-rewrite`): both shas are rows, via Bash output and via the hook.
14. **B14 multi-line message** (Enrichment "subject and body"): subject is the first line only, body holds the rest.
15. **B15 rename and unicode paths in `commit_file`** (Tables, "repo-relative, forward slashes", `renamed` / `old_path`): `git mv` gives `renamed` with `old_path`; a non-ASCII path is stored decoded (not git's octal-quoted form) and an Edit on it is matched.
16. **B16 merge commit** (Tables `parents_json`): a scanned merge commit has two parents and does not break scanning.
17. **B17 worktrees** (Method 3 "`--all` ... worktree branches count"; Attribution "worktrees included"): a commit on a worktree branch is found by the scan and linked to a session that edited the file through the worktree path; `POST` with the worktree's `toplevel` only resolves to the same repo.
18. **B18 symlinked path** (Attribution "the path's realpath starts with a `git_toplevel`"): an Edit whose `file_path` goes through a symlink to the repo is still matched.
19. **B19 window boundaries** (Attribution `[T − 14 days, T + 5 minutes]`): 13 days 23 h before is linked, 14 days 1 h before is not, 6 minutes after is not.
20. **B20 several sessions on one commit** (Attribution "a commit to many sessions"): two sessions editing different files of one commit both appear under `?sha=`.
21. **B21 several commits on one edit** (Survival "keeps the newest commit in which it survived, else the newest that touched the file").
22. **B22 survival details** (Survival): trailing whitespace ignored; an Edit with empty `new_string` survives when `old_string` is gone; MultiEdit needs every edit; a Write later overwritten in the session does not survive; a file deleted by the commit never survives.
23. **B23 first scan is bounded** (Method 3 "earliest entry minus one day (not the whole history)"): a commit a month older than any session in the repo is not recorded by the first scan.
24. **B24 repo deleted from disk** (Method 3 "skipped silently"; API 404 rule): scan still returns 200 and counts it as not scanned; a POST for an unknown directory not on disk is 404.
25. **B25 API validation and lookup** (API): 400 for no sha / non-hex sha / no directory; unknown session 404; unknown sha 404; ambiguous prefix 409 listing the candidates; `short_sha`, `files`, `edits` shapes.
26. **B26 concurrency** (Method 3 "must not block ingest"): POSTs while a scan runs all answer 200 and produce no duplicates.
27. **B27 PR links** (Method 1, `gh pr create`): a PR URL of the repo's `github_slug` becomes one `pr_link` (not duplicated on re-link); a URL of another repository does not.
28. **B28 safety** (Method 2 "tests never touch the real global configuration"): the real `~/.gitconfig` / `~/.config/git/config` and `~/.claude/settings.json` are byte-identical before and after install / commit / uninstall.
29. **B29 purge with commit data** (own, A10): deleting the transcript of a session that has `edit_outcome` / `session_commit` rows, then `purge --yes`, keeps the database consistent (`health` ok, no FK violations).
30. **B30 health / session / tree counters** (API): `GET /api/health` `commits` block; `commit_count` on `GET /api/session` and on `/api/tree` nodes.
31. **B31 schema** (Tables): migration 9 applied, new tables STRICT with the named columns, `git_repo.commit_scanned_at`, views `v_commit` / `v_session_commit`, new tables in `v_app_tables`.

## (c) Round 2: quiet commits (Method 1 extended)

Spec change: a successful `git commit` without git's `[branch sha]` line is resolved by
committer time when the repo is on disk (`[called_at − 60 s, result_at + 60 s]`), by the
first `<sha> <subject>` line of a chained `git log` / `rev-parse` when it is not, and a failed
commit records nothing new. Tests `test_r2_*`; `test_b5` now keeps only its failed-call half
(its quiet-commit half contradicted the new rule).

32. **R1 `-q && git log --oneline -3`, repo on disk** (round 2, Method 1 a): the commit whose committer date lies between called_at and result_at is `agent_commit` / `bash_output`, enriched, subject from git; the older commits the same `git log` printed are not linked.
33. **R2 two quiet commits in one call** (round 2, Method 1 a): both linked on that call; a commit 5 minutes earlier is not.
34. **R3 `git commit -q` with no output** (round 2, Method 1 a): resolved by time; a successful quiet call with no commit in its window records nothing.
35. **R4 hint path, repo absent** (round 2, Method 1 b): the head line of `git log --oneline` gives a short-sha `bash_output` `agent_commit` row (unenriched), older log lines are not agent commits, and a later scan upgrades it in place (same `commit_id`, full sha).
36. **R5 no hint without `git log` / `rev-parse`** (round 2, Method 1 b): hex-prefixed lines printed by another command are not commits.
37. **R6 `rev-parse --short HEAD` hint, repo absent** (round 2, Method 1 b).
38. **R7 failed chained commit** (round 2, Method 1 c): `git commit -q; git log --oneline -3` with "nothing to commit" and only older log lines (is_error 0, and with `||`), and the `&&` form with is_error 1, record nothing.
39. **R8 backfill promotion** (round 2, Method 1 a + "`commits link` re-runs it"): a quiet call ingested while the repo was away, later linked `content` via the hook POST, becomes `agent_commit` on that call after `python -m forks commits link`; a second run changes nothing.
40. **R9 performance** (round 2, batched enrichment): a first `POST /api/commits/scan` over 1,500 commits (built with `git fast-import`) answers in under 20 s with every row full-sha, enriched, and its `commit_file` row present.
41. **R10 `git -C <dir> commit`** (round 2, Method 1 "or runs `git -C <dir> commit`"): the `-C` directory decides the repo for a quiet commit.
