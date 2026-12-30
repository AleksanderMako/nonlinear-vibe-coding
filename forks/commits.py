"""Commit link (docs/features/commit-link.md): which commits the sessions produced, and which edits shipped.

Acquisition (three methods, all idempotent, all ending in enrichment + attribution):
  1. bash_output  the agent's own `git commit` output in stored Bash calls (on ingest, and `commits link`);
  2. hook         the post-commit / post-rewrite hook (forks/hooks.py) POSTs /api/commits, or appends to
                  <app data>/commit-queue.jsonl, which the scheduler sweep drains into commit_queue;
  3. scan         `git log --all` of every repo on disk, incremental, from the scheduler sweep.
Enrichment fills a commit from one `git show`; attribution links commits to sessions (agent_commit > content >
files) and records per Edit / Write / MultiEdit / NotebookEdit call whether its text survived (edit_outcome).

Every git call has a timeout; nothing here raises into ingest (after_ingest / sweep log and go on).
"""
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time

from . import config, db
from .ingest import files

log = logging.getLogger("forks.commits")

GIT_TIMEOUT_S = 10
SCAN_TIMEOUT_S = 30
WINDOW_BEFORE_S = 14 * 24 * 3600      # an edit up to 14 days before the commit ...
WINDOW_AFTER_S = 5 * 60               # ... or up to 5 minutes after it
FIRST_SCAN_BACK_S = 24 * 3600
RESCAN_OVERLAP_S = 3600
DEFAULT_SCAN_INTERVAL_S = 300
WATERMARK_KEY = "commit_link_watermark"
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
METHOD_RANK = {"files": 1, "content": 2, "agent_commit": 3}
HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
# `[main 1a2b3c4] subject`, `[main (root-commit) 1a2b3c4] subject`, `[detached HEAD 1a2b3c4] subject`
COMMIT_LINE_RE = re.compile(r"^\[(?P<branch>[^\]\n]+?)(?: \(root-commit\))? (?P<sha>[0-9a-f]{7,40})\] (?P<subject>.*)$", re.M)
GIT_COMMIT_RE = re.compile(r"\bgit\b[^\n|;&]*?\scommit\b")
COMMIT_TIME_SLACK_S = 60
LOG_AFTER_RE = re.compile(r"\bgit\b[^\n|;&]*?\s(?:log|rev-parse)\b")
ONELINE_RE = re.compile(r"^([0-9a-f]{7,40})(?: (.+))?$")
COMMIT_FAILED_RE = re.compile(r"nothing to commit|no changes added to commit|nothing added to commit|^fatal:|^error:", re.M)
PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b")
CD_RE = re.compile(r"""^\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|]+)\s*(?:&&|;)""")
GIT_C_RE = re.compile(r"""\bgit\s+-C\s+("[^"]+"|'[^']+'|[^\s;&|]+)\s[^\n|;&]*?\bcommit\b""")


class CommitError(Exception):
    pass


class BadRequest(ValueError):
    pass


class NotFound(LookupError):
    pass


class Ambiguous(Exception):
    def __init__(self, msg, candidates):
        super().__init__(msg)
        self.candidates = candidates


_after_lock = threading.Lock()
_sweep_lock = threading.Lock()
_enrich_failed = {}        # commit_id -> epoch of the last failed enrichment (retried after an hour)
_wt_cache = {}             # common_dir -> (epoch, [toplevels])


# ------------------------------------------------------------------ small helpers
def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _epoch(iso):
    return db.iso_to_epoch(iso) if iso else None


def _git(common_dir, *args, timeout=GIT_TIMEOUT_S, cwd=None, input=None, raw=False):
    """stdout of a git command (bytes decoded leniently; bytes when raw), or raises CommitError."""
    cmd = ["git"] + (["--git-dir=" + common_dir] if common_dir else []) + list(args)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):   # running inside a hook must not redirect us
        env.pop(k, None)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd, env=env, input=input)
    except subprocess.TimeoutExpired as e:
        raise CommitError(f"git {args[0]} timed out after {timeout} s") from e
    except OSError as e:
        raise CommitError(f"git not runnable: {e}") from e
    if r.returncode != 0:
        raise CommitError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout if raw else r.stdout.decode("utf-8", "replace")


def _on_disk(common_dir):
    return bool(common_dir) and os.path.isdir(common_dir)


def _has_tables(conn):
    return db.one(conn, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'commit_queue'") is not None


def _q(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


def norm_sha(sha):
    if not isinstance(sha, str) or not HEX_RE.match(sha.strip()):
        return None
    return sha.strip().lower()


# ------------------------------------------------------------------ repositories
def _repo(conn, repo_id):
    return conn.execute("SELECT * FROM git_repo WHERE git_repo_id = ?", (repo_id,)).fetchone()


def _repo_for_path(conn, path, create=True):
    """The git_repo of a directory path: a checked directory row, the repo on disk, or the longest known toplevel
    containing it. None when unknown."""
    mid = files.machine_id(conn)
    from .ingest import git as cc_ingest
    row = conn.execute("SELECT directory_id, git_repo_id, checked_at FROM directory WHERE machine_id = ? AND path = ?",
                       (mid, path)).fetchone()
    if row is not None and row["checked_at"] is None:
        return cc_ingest.check_directory(conn, mid, row["directory_id"], path)
    if row is not None and row["git_repo_id"] is not None:
        return row["git_repo_id"]
    if os.path.isdir(path) and create:
        info = cc_ingest.git_info(path)
        if info and info["common_dir"]:
            with db.write(conn):
                return cc_ingest.upsert_git_repo(conn, mid, info)
        return None
    real = os.path.realpath(path)
    best = None
    for r in conn.execute("SELECT git_toplevel, git_repo_id FROM directory WHERE machine_id = ? AND git_repo_id IS NOT NULL "
                          "AND git_toplevel IS NOT NULL", (mid,)):
        top = os.path.realpath(r[0])
        if (real == top or real.startswith(top.rstrip("/") + "/")) and (best is None or len(top) > len(best[0])):
            best = (top, r[1])
    return best[1] if best else None


def _guess_repo(conn, path):
    """A repo whose directory is not on disk and was never seen as one: the commit output proves it is a git
    repository, so record it at <path>/.git (realpath); a later scan or POST finds it there once it exists."""
    mid = files.machine_id(conn)
    common = os.path.join(os.path.realpath(path), ".git")
    with db.write(conn):
        conn.execute("INSERT INTO git_repo (machine_id, common_dir) VALUES (?, ?) ON CONFLICT DO NOTHING", (mid, common))
    return db.one(conn, "SELECT git_repo_id FROM git_repo WHERE machine_id = ? AND common_dir = ?", mid, common)


def resolve_repo(conn, common_dir=None, toplevel=None):
    """The repo a hook delivery names: a known common_dir, else whatever is on disk at either path. None if neither."""
    mid = files.machine_id(conn)
    from .ingest import git as cc_ingest
    for p in (common_dir,):
        if p:
            for cand in {p, os.path.realpath(p)}:
                rid = db.one(conn, "SELECT git_repo_id FROM git_repo WHERE machine_id = ? AND common_dir = ?", mid, cand)
                if rid:
                    return rid
    if toplevel:
        rid = db.one(conn, """SELECT git_repo_id FROM directory WHERE machine_id = ? AND git_repo_id IS NOT NULL
                              AND (git_toplevel = ? OR git_toplevel = ?) LIMIT 1""", mid, toplevel, os.path.realpath(toplevel))
        if rid:
            return rid
    for p in (toplevel, common_dir):
        if p and os.path.isdir(p):
            info = cc_ingest.git_info(p)
            if info and info["common_dir"]:
                with db.write(conn):
                    return cc_ingest.upsert_git_repo(conn, mid, info)
    return None


def _toplevels(conn):
    """[(realpath toplevel, repo_id)], longest first: directory rows plus the worktrees of every repo on disk."""
    out = {}
    for r in conn.execute("SELECT git_toplevel, git_repo_id FROM directory WHERE git_repo_id IS NOT NULL AND git_toplevel IS NOT NULL"):
        out[os.path.realpath(r[0])] = r[1]
    now = time.time()
    for r in conn.execute("SELECT git_repo_id, common_dir FROM git_repo"):
        cd = r["common_dir"]
        if not _on_disk(cd):
            continue
        hit = _wt_cache.get(cd)
        if hit is None or now - hit[0] > 60:
            tops = []
            try:
                for line in _git(cd, "worktree", "list", "--porcelain").splitlines():
                    if line.startswith("worktree "):
                        tops.append(os.path.realpath(line[9:]))
            except CommitError:
                pass
            if not tops and os.path.basename(cd) == ".git":
                tops = [os.path.dirname(cd)]
            hit = (now, tops)
            _wt_cache[cd] = hit
        for t in hit[1]:
            out.setdefault(t, r["git_repo_id"])
    return sorted(out.items(), key=lambda kv: -len(kv[0]))


def _locate(tops, path):
    """(repo_id, repo-relative path) of an absolute file path, or (None, None)."""
    real = os.path.realpath(path)
    for top, rid in tops:
        if real.startswith(top.rstrip("/") + "/"):
            return rid, os.path.relpath(real, top).replace(os.sep, "/")
    return None, None


# ------------------------------------------------------------------ commit rows
def _merge_commit(conn, keep, drop):
    """Fold commit row `drop` into `keep` (same commit known under a short and a full sha)."""
    for r in _q(conn, "SELECT * FROM session_commit WHERE commit_id = ?", drop):
        _upsert_link(conn, r["session_id"], keep, r["method"], r["tool_call_id"], r["matched_files"], r["matched_edits"])
    conn.execute("UPDATE edit_outcome SET commit_id = ? WHERE commit_id = ?", (keep, drop))
    d = conn.execute('SELECT * FROM "commit" WHERE commit_id = ?', (drop,)).fetchone()
    conn.execute('DELETE FROM "commit" WHERE commit_id = ?', (drop,))
    conn.execute("""UPDATE "commit" SET branch = coalesce(branch, ?), subject = coalesce(subject, ?),
                    committed_at = coalesce(committed_at, ?) WHERE commit_id = ?""", (d["branch"], d["subject"], d["committed_at"], keep))


def record_commit(conn, repo_id, sha, via, branch=None, subject=None, committed_at=None):
    """The commit row for (repo, sha), created when new. A short sha matches a longer known one (and vice versa:
    a short row is upgraded in place to the full sha, keeping its commit_id). Returns (commit_id, created)."""
    sha = norm_sha(sha)
    with db.write(conn):
        row = conn.execute('SELECT commit_id FROM "commit" WHERE git_repo_id = ? AND sha = ?', (repo_id, sha)).fetchone()
        created = False
        if row:
            cid = row[0]
        else:
            # rows that are a prefix of this sha (short rows), or that this sha is a prefix of
            pre = [r[0] for r in _q(conn, """SELECT commit_id FROM "commit" WHERE git_repo_id = ?
                                             AND (? LIKE sha || '%' OR sha LIKE ? || '%') ORDER BY commit_id""",
                                    repo_id, sha, sha)]
            if pre:
                cid = pre[0]
                for other in pre[1:]:
                    _merge_commit(conn, cid, other)
                cur = db.one(conn, 'SELECT sha FROM "commit" WHERE commit_id = ?', cid)
                if len(sha) > len(cur):
                    conn.execute('UPDATE "commit" SET sha = ? WHERE commit_id = ?', (sha, cid))
            else:
                cid = conn.execute("""INSERT INTO "commit" (git_repo_id, sha, branch, subject, committed_at, discovered_via, discovered_at)
                                      VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING commit_id""",
                                   (repo_id, sha, branch, subject, committed_at, via, db.now_iso())).fetchone()[0]
                created = True
        if not created:
            conn.execute("""UPDATE "commit" SET branch = coalesce(branch, ?), subject = coalesce(subject, ?),
                            committed_at = coalesce(committed_at, ?) WHERE commit_id = ?""", (branch, subject, committed_at, cid))
    return cid, created


CHANGE = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "other", "T": "modified"}
LOG_MARK = "\x01CL\x01"
SHOW_FORMAT = "%x01CL%x01%H%x00%P%x00%an%x00%ae%x00%at%x00%ct%x00%s%x00%b%x00"
ENRICH_BATCH = 200
SWEEP_ENRICH_BUDGET_S = 30


def _parse_files(rest):
    """commit_file rows from the -z --raw --numstat part of one commit."""
    toks = rest.lstrip("\n").split("\0")
    filemap, i = {}, 0
    while i < len(toks):
        t = toks[i].lstrip("\n")
        if t.startswith(":"):
            status = t.split()[-1]
            kind = CHANGE.get(status[:1], "other")
            if status[:1] in ("R", "C") and i + 2 < len(toks):
                filemap[toks[i + 2]] = {"change": kind, "old_path": toks[i + 1]}
                i += 3
            elif i + 1 < len(toks):
                filemap[toks[i + 1]] = {"change": kind, "old_path": None}
                i += 2
            else:
                i += 1
        elif "\t" in t:
            add, dele, path = (t.split("\t", 2) + ["", ""])[:3]
            if path == "":
                path = toks[i + 2] if i + 2 < len(toks) else ""
                i += 3
            else:
                i += 1
            if path in filemap:
                filemap[path]["additions"] = int(add) if add.isdigit() else None
                filemap[path]["deletions"] = int(dele) if dele.isdigit() else None
        else:
            i += 1
    return filemap


def _show_batch(common_dir, shas, timeout):
    """{requested sha: parsed commit} for shas (full or short) of one repo: one `git cat-file --batch-check` to
    resolve them, one `git log --no-walk --stdin` for the details. Unknown / ambiguous shas are left out."""
    chk = _git(common_dir, "cat-file", "--batch-check=%(objectname)", timeout=timeout,
               input="".join(f"{s}^{{commit}}\n" for s in shas).encode())
    full_of = {}
    for s, line in zip(shas, chk.splitlines()):
        line = line.strip()
        if re.fullmatch(r"[0-9a-f]{40}", line):
            full_of[s] = line
    if not full_of:
        return {}
    out = _git(common_dir, "log", "--no-walk=unsorted", "--stdin", "--no-color", "--no-ext-diff", "-M",
               "--diff-merges=first-parent", "--format=" + SHOW_FORMAT, "--raw", "--numstat", "-z", timeout=timeout,
               input="".join(f + "\n" for f in dict.fromkeys(full_of.values())).encode())
    parsed = {}
    for chunk in out.split(LOG_MARK)[1:]:
        parts = chunk.split("\0", 8)
        if len(parts) < 9 or not re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            continue
        full, parents, an, ae, at, ct, subject, body, rest = parts
        parsed[full] = {"sha": full, "parents": parents.split(), "author_name": an, "author_email": ae,
                        "authored_at": _iso(int(at)) if at.isdigit() else None,
                        "committed_at": _iso(int(ct)) if ct.isdigit() else None, "subject": subject,
                        "body": body.strip("\n") or None, "files": _parse_files(rest)}
    return {s: parsed[f] for s, f in full_of.items() if f in parsed}


def _apply(conn, commit_id, d):
    """Write one parsed commit (inside the caller's transaction); returns the id kept."""
    row = conn.execute('SELECT git_repo_id FROM "commit" WHERE commit_id = ?', (commit_id,)).fetchone()
    if row is None:
        return None
    other = db.one(conn, 'SELECT commit_id FROM "commit" WHERE git_repo_id = ? AND sha = ? AND commit_id <> ?',
                   row[0], d["sha"], commit_id)
    keep = commit_id
    if other is not None:       # the full sha is known under another row: keep the older id
        keep, drop = min(commit_id, other), max(commit_id, other)
        _merge_commit(conn, keep, drop)
    conn.execute("""UPDATE "commit" SET sha = ?, parents_json = ?, author_name = ?, author_email = ?, authored_at = ?,
                    committed_at = ?, subject = ?, body = ?, enriched = 1 WHERE commit_id = ?""",
                 (d["sha"], json.dumps(d["parents"]), d["author_name"], d["author_email"], d["authored_at"],
                  d["committed_at"], d["subject"], d["body"], keep))
    conn.execute("DELETE FROM commit_file WHERE commit_id = ?", (keep,))
    for path, f in d["files"].items():
        conn.execute("""INSERT INTO commit_file (commit_id, path, change, old_path, additions, deletions)
                        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                     (keep, path, f["change"], f["old_path"], f.get("additions"), f.get("deletions")))
    return keep


def enrich_many(conn, commit_ids, timeout=GIT_TIMEOUT_S, budget_s=None):
    """Enrich commits in batches of ENRICH_BATCH per repo (two git processes per batch). Returns
    (ids kept, ids that git could not show, ids left for later because the time budget ran out)."""
    rows = _q(conn, 'SELECT c.commit_id, c.sha, r.common_dir FROM "commit" c JOIN git_repo r USING (git_repo_id) '
                    'WHERE c.commit_id IN (SELECT value FROM json_each(?)) ORDER BY c.commit_id', json.dumps(list(commit_ids)))
    by_repo = {}
    for r in rows:
        if _on_disk(r["common_dir"]):
            by_repo.setdefault(r["common_dir"], []).append((r["commit_id"], r["sha"]))
    t0 = time.time()
    done, failed, left = [], [], []
    for cd, items in by_repo.items():
        for k in range(0, len(items), ENRICH_BATCH):
            batch = items[k:k + ENRICH_BATCH]
            if budget_s is not None and (done or failed) and time.time() - t0 > budget_s:   # at least one batch
                left += [cid for cid, _ in batch]
                continue
            try:
                got = _show_batch(cd, [sha for _, sha in batch], timeout)
            except CommitError as e:
                log.info("enrichment batch in %s failed: %s", cd, e)
                failed += [cid for cid, _ in batch]
                continue
            with db.write(conn):
                for cid, sha in batch:
                    d = got.get(sha)
                    if d is None:
                        failed.append(cid)
                        continue
                    keep = _apply(conn, cid, d)
                    if keep:
                        done.append(keep)
                        _enrich_failed.pop(cid, None)
    for cid in failed:
        _enrich_failed[cid] = time.time()
    return done, failed, left


def enrich(conn, commit_id, timeout=GIT_TIMEOUT_S):
    """Enrich one commit. Returns the id kept, None when its repo is not on disk; raises CommitError when git cannot
    show it."""
    c = conn.execute('SELECT r.common_dir FROM "commit" c JOIN git_repo r USING (git_repo_id) WHERE c.commit_id = ?',
                     (commit_id,)).fetchone()
    if c is None:
        raise CommitError("no such commit row")
    if not _on_disk(c["common_dir"]):
        return None
    done, failed, _ = enrich_many(conn, [commit_id], timeout)
    if not done:
        raise CommitError("git cannot show this commit")
    return done[0]


def enrich_pending(conn, limit=None, commit_ids=None, budget_s=None):
    """Enrich unenriched commits of repos on disk (failures retried after an hour). Returns ids enriched."""
    if commit_ids is None:
        ids = [r[0] for r in _q(conn, 'SELECT commit_id FROM "commit" WHERE enriched = 0 ORDER BY commit_id')
               if time.time() - _enrich_failed.get(r[0], 0) >= 3600]
    else:
        ids = [r[0] for r in _q(conn, 'SELECT commit_id FROM "commit" WHERE enriched = 0 AND commit_id IN '
                                      '(SELECT value FROM json_each(?))', json.dumps(list(commit_ids)))]
    if limit is not None:
        ids = ids[:limit]
    return enrich_many(conn, ids, budget_s=budget_s)[0] if ids else []


# ------------------------------------------------------------------ method 1: the agent's own git commands
def _command_dir(cmd, cwd):
    """The directory a command commits in when it says so (`cd DIR && ...`, `git -C DIR commit`)."""
    for rx in (CD_RE, GIT_C_RE):
        m = rx.search(cmd)
        if m:
            try:
                d = shlex.split(m.group(1))[0]
            except ValueError:
                d = m.group(1).strip("'\"")
            d = os.path.expanduser(d)
            if not os.path.isabs(d) and cwd:
                d = os.path.join(cwd, d)
            return os.path.normpath(d)
    return None


def _result_text(conn, block_id):
    return db.one(conn, "SELECT text FROM v_block WHERE block_id = ?", block_id) if block_id else None


def process_bash(conn, lo=None, hi=None):
    """Method 1 over Bash calls whose call or result block is in (lo, hi] (all when lo is None). Returns
    {"commits": [new or matched commit ids], "pr_links": n}."""
    where, args = "", []
    if lo is not None:
        where = "AND ((tc.call_block_id > ? AND tc.call_block_id <= ?) OR (tc.result_block_id > ? AND tc.result_block_id <= ?))"
        args = [lo, hi, lo, hi]
    rows = _q(conn, f"""
        SELECT tc.tool_call_id, tc.session_id, tc.is_error, json_extract(cb.input_json, '$.command') AS command,
               ce.directory_id, d.path AS cwd, d.git_repo_id, tc.result_block_id, re.file_id AS rfile, re.seq AS rseq,
               re.timestamp AS result_at, ce.timestamp AS called_at
        FROM tool_call tc
        JOIN tool t ON t.tool_id = tc.tool_id AND t.name = 'Bash'
        JOIN content_block cb ON cb.block_id = tc.call_block_id
        JOIN entry ce ON ce.entry_id = cb.entry_id
        LEFT JOIN directory d ON d.directory_id = ce.directory_id
        LEFT JOIN content_block rb ON rb.block_id = tc.result_block_id
        LEFT JOIN entry re ON re.entry_id = rb.entry_id
        WHERE tc.result_block_id IS NOT NULL AND coalesce(tc.is_error, 0) = 0
          AND (json_extract(cb.input_json, '$.command') LIKE '%commit%'
               OR json_extract(cb.input_json, '$.command') LIKE '%gh pr create%'
               OR json_extract(cb.input_json, '$.command') LIKE '%git%push%') {where}""", *args)
    out = {"commits": [], "pr_links": 0}
    for r in rows:
        cmd = r["command"] if isinstance(r["command"], str) else ""
        text = _result_text(conn, r["result_block_id"]) or ""
        try:
            if GIT_COMMIT_RE.search(cmd):
                out["commits"] += _agent_commits(conn, r, cmd, text)
            if "gh pr create" in cmd or re.search(r"\bgit\b[^\n]*\bpush\b", cmd):
                out["pr_links"] += _pr_links(conn, r, cmd, text)
        except Exception as e:  # noqa: BLE001 - one odd call must not stop the others
            log.warning("commit link: Bash call %s skipped: %s: %s", r["tool_call_id"], type(e).__name__, e)
    return out


def _call_repo(conn, r, cmd, guess=True):
    d = _command_dir(cmd, r["cwd"])
    if d:
        rid = _repo_for_path(conn, d)
        return rid if rid or not guess else _guess_repo(conn, d)
    if r["directory_id"] is None:
        return None
    rid = r["git_repo_id"] or _repo_for_path(conn, r["cwd"])
    return rid if rid or not guess else _guess_repo(conn, r["cwd"])


def _by_time(common_dir, r):
    """Commits (any branch) whose committer date lies in [called_at - 60 s, result_at + 60 s]: what a quiet
    `git commit -q` made. [(sha, branch, subject, committed_at)], oldest first."""
    lo = _epoch(r["called_at"])
    hi = _epoch(r["result_at"]) or lo
    if lo is None:
        return []
    lo, hi = lo - COMMIT_TIME_SLACK_S, hi + COMMIT_TIME_SLACK_S
    out = _git(common_dir, "log", "--all", "--source", f"--since={_iso(lo - 1)}", f"--until={_iso(hi + 1)}",
               "--format=%H%x00%S%x00%ct%x00%s")
    found = []
    for line in out.splitlines():
        p = line.split("\0")
        if len(p) < 4 or not p[2].isdigit() or not lo <= int(p[2]) <= hi:
            continue
        branch = p[1][len("refs/heads/"):] if p[1].startswith("refs/heads/") else None
        found.append((p[0], branch, p[3] or None, _iso(int(p[2]))))
    return list(reversed(found))


def _oneline_hint(cmd, text):
    """The repo is not on disk: when the command commits and then runs `git log` / `git rev-parse`, the first
    `<sha> <subject>` (or bare sha) line of the output is the new commit. Never when the commit visibly failed."""
    m = GIT_COMMIT_RE.search(cmd)
    after = LOG_AFTER_RE.search(cmd, m.end()) if m else None
    if not after or COMMIT_FAILED_RE.search(text):
        return None
    for line in text.splitlines():
        h = ONELINE_RE.match(line.strip())
        if h:
            subject = re.sub(r"^\([^)]*\)\s+", "", h.group(2) or "").strip() or None   # --decorate
            return (h.group(1), None, subject, None)
    return None


def _agent_commits(conn, r, cmd, text):
    """Method 1 for one successful Bash call that ran `git commit`: git's bracket lines; else, the repo on disk,
    the commits made during the call (by committer time); else the `git log --oneline` hint."""
    found = []
    for m in COMMIT_LINE_RE.finditer(text):
        branch = m.group("branch").strip()
        branch = None if branch.startswith("detached HEAD") or branch == "HEAD" else branch
        found.append((m.group("sha"), branch, m.group("subject").strip() or None, None))
    rid = None
    if not found:
        rid = _call_repo(conn, r, cmd, guess=False)
        cd = db.one(conn, "SELECT common_dir FROM git_repo WHERE git_repo_id = ?", rid) if rid else None
        if _on_disk(cd):
            found = _by_time(cd, r)
        else:
            hint = _oneline_hint(cmd, text)
            found = [hint] if hint else []
        if not found:
            return []
    rid = rid or _call_repo(conn, r, cmd)
    if rid is None:
        return []
    out = []
    for sha, branch, subject, cat in found:
        cid, _ = record_commit(conn, rid, sha, "bash_output", branch=branch, subject=subject,
                               committed_at=cat or _iso_from_entry(r["result_at"]))
        with db.write(conn):
            _upsert_link(conn, r["session_id"], cid, "agent_commit", r["tool_call_id"], None, None)
        out.append(cid)
    return out


def _iso_from_entry(ts):
    e = _epoch(ts)
    return _iso(e) if e is not None else None


def _pr_links(conn, r, cmd, text):
    urls = PR_URL_RE.findall(text)
    if not urls or r["rfile"] is None:
        return 0
    slug_repo, num = urls[-1]
    rid = _call_repo(conn, r, cmd)
    slug = db.one(conn, "SELECT github_slug FROM git_repo WHERE git_repo_id = ?", rid) if rid else None
    if not slug or slug.lower() != slug_repo.lower():
        return 0
    url = f"https://github.com/{slug_repo}/pull/{num}"
    if db.one(conn, "SELECT 1 FROM pr_link WHERE url = ? OR url = ?", url, url + "/"):
        return 0
    with db.write(conn):
        n = conn.execute("""INSERT INTO pr_link (file_id, seq, session_id, repository, pr_number, url, linked_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                         (r["rfile"], r["rseq"], r["session_id"], slug, int(num), url, r["result_at"])).rowcount
    return n


# ------------------------------------------------------------------ attribution
def _upsert_link(conn, session_id, commit_id, method, tool_call_id, matched_files, matched_edits):
    """Insert or strengthen a session_commit row (never downgrades the method). Returns True when new or stronger."""
    cur = conn.execute("SELECT method, tool_call_id FROM session_commit WHERE session_id = ? AND commit_id = ?",
                       (session_id, commit_id)).fetchone()
    if cur is None:
        conn.execute("""INSERT INTO session_commit (session_id, commit_id, method, tool_call_id, matched_files, matched_edits, linked_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                     (session_id, commit_id, method, tool_call_id, matched_files or 0, matched_edits or 0, db.now_iso()))
        return True
    stronger = METHOD_RANK[method] > METHOD_RANK[cur["method"]]
    conn.execute("""UPDATE session_commit SET method = ?, tool_call_id = coalesce(?, tool_call_id),
                    matched_files = coalesce(?, matched_files), matched_edits = coalesce(?, matched_edits),
                    linked_at = CASE WHEN ? THEN ? ELSE linked_at END
                    WHERE session_id = ? AND commit_id = ?""",
                 (method if stronger else cur["method"], tool_call_id if method == "agent_commit" else None,
                  matched_files, matched_edits, int(stronger), db.now_iso(), session_id, commit_id))
    return stronger


def _edit_rows(conn, where, *args):
    return _q(conn, f"""
        SELECT tc.tool_call_id, tc.session_id, t.name AS tool, cb.input_json, ce.timestamp AS called_at,
               d.path AS cwd, tc.is_error, tc.approval
        FROM tool_call tc
        JOIN tool t ON t.tool_id = tc.tool_id AND t.name IN ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')
        JOIN content_block cb ON cb.block_id = tc.call_block_id
        JOIN entry ce ON ce.entry_id = cb.entry_id
        LEFT JOIN directory d ON d.directory_id = ce.directory_id
        WHERE {where}""", *args)


def _edit(r):
    """Parsed edit call, or None when it did not change anything (an error result, a rejected call, no path)."""
    if r["is_error"] == 1 or r["approval"] == "rejected":
        return None
    try:
        inp = json.loads(r["input_json"] or "{}")
    except ValueError:
        return None
    if not isinstance(inp, dict):
        return None
    path = inp.get("notebook_path") if r["tool"] == "NotebookEdit" else inp.get("file_path")
    if not isinstance(path, str) or not path:
        return None
    if not os.path.isabs(path):
        if not r["cwd"]:
            return None
        path = os.path.join(r["cwd"], path)
    return {"id": r["tool_call_id"], "session": r["session_id"], "tool": r["tool"], "input": inp, "path": path,
            "at": _epoch(r["called_at"]), "called_at": r["called_at"]}


def _lines(text):
    return [l.rstrip() for l in (text or "").split("\n")]


def _norm_file(text):
    return "\n".join(_lines(text))


def survives(edit, content):
    """Is this edit's text in the file content (None = the file does not exist at the commit)?"""
    if content is None:
        return False
    if edit["path"].endswith(".ipynb"):
        try:
            nb = json.loads(content)
            content = "\n".join("".join(c.get("source", [])) if isinstance(c.get("source"), list) else str(c.get("source", ""))
                                for c in nb.get("cells", []))
        except (ValueError, AttributeError, TypeError):
            pass
    body = _norm_file(content)
    inp, tool = edit["input"], edit["tool"]

    def all_lines_in(text):
        return all(l in body for l in _lines(text) if l.strip())

    if tool in ("Edit", "MultiEdit"):
        edits = inp.get("edits") if tool == "MultiEdit" else [inp]
        if not isinstance(edits, list):
            return False
        for e in edits:
            if not isinstance(e, dict):
                continue
            new = e.get("new_string") if isinstance(e.get("new_string"), str) else ""
            old = e.get("old_string") if isinstance(e.get("old_string"), str) else ""
            if new.strip():
                if not all_lines_in(new):
                    return False
            elif old.strip() and _norm_file(old).strip("\n") in body:
                return False
        return True
    text = inp.get("new_source") if tool == "NotebookEdit" else inp.get("content")
    return all_lines_in(text if isinstance(text, str) else "")


class _Files:
    """File contents at commits, cached per run; prefetch() reads many with one `git cat-file --batch` per repo."""

    def __init__(self, conn):
        self.conn = conn
        self.cache = {}

    def _info(self, commit_id, path):
        return self.conn.execute("""SELECT c.sha, r.common_dir, f.change FROM "commit" c JOIN git_repo r USING (git_repo_id)
                                    LEFT JOIN commit_file f ON f.commit_id = c.commit_id AND f.path = ?
                                    WHERE c.commit_id = ?""", (path, commit_id)).fetchone()

    def prefetch(self, pairs):
        by_repo = {}
        for key in dict.fromkeys(pairs):
            if key in self.cache:
                continue
            r = self._info(*key)
            if not r or r["change"] == "deleted" or not _on_disk(r["common_dir"]) or "\n" in key[1]:
                self.cache[key] = None
                continue
            by_repo.setdefault(r["common_dir"], []).append((key, f"{r['sha']}:{key[1]}"))
        for cd, items in by_repo.items():
            for k in range(0, len(items), 500):
                chunk = items[k:k + 500]
                try:
                    out = _git(cd, "cat-file", "--batch", raw=True, timeout=SCAN_TIMEOUT_S,
                               input="".join(spec + "\n" for _, spec in chunk).encode())
                except CommitError as e:
                    log.info("cat-file in %s failed: %s", cd, e)
                    continue        # left uncached: get() falls back to one git show each
                pos = 0
                for key, _spec in chunk:
                    nl = out.find(b"\n", pos)
                    if nl < 0:
                        break
                    head = out[pos:nl].decode("utf-8", "replace").split()
                    pos = nl + 1
                    if len(head) == 3 and head[2].isdigit():
                        size = int(head[2])
                        data = out[pos:pos + size]
                        pos += size + 1
                        self.cache[key] = data.decode("utf-8", "replace") if head[1] == "blob" else None
                    else:
                        self.cache[key] = None          # missing / ambiguous

    def get(self, commit_id, path):
        key = (commit_id, path)
        if key not in self.cache:
            r = self._info(commit_id, path)
            content = None
            if r and r["change"] != "deleted" and _on_disk(r["common_dir"]):
                try:
                    content = _git(r["common_dir"], "show", f"{r['sha']}:{path}")
                except CommitError:
                    content = None
            self.cache[key] = content
        return self.cache[key]


def _commit_time(r):
    return _epoch(r["committed_at"]) or _epoch(r["discovered_at"]) or 0


def _in_window(edit_at, t):
    return edit_at is not None and t - WINDOW_BEFORE_S <= edit_at <= t + WINDOW_AFTER_S


def link(conn, commit_ids=None, fc=None):
    """Attribute commits (all when None) to the sessions that edited their files. Returns (pairs new or upgraded,
    set of sessions touched)."""
    fc = fc or _Files(conn)
    if commit_ids is None:
        commits = _q(conn, 'SELECT * FROM "commit"')
    else:
        commits = _q(conn, 'SELECT * FROM "commit" WHERE commit_id IN (SELECT value FROM json_each(?))', json.dumps(list(commit_ids)))
    sessions = {r["session_id"] for c in commits for r in _q(conn, "SELECT session_id FROM session_commit WHERE commit_id = ?", c["commit_id"])}
    if not commits:
        return 0, sessions
    times = [_commit_time(c) for c in commits]
    lo, hi = _iso(min(times) - WINDOW_BEFORE_S - 1), _iso(max(times) + WINDOW_AFTER_S + 1)
    tops = _toplevels(conn)
    index = {}
    for r in _edit_rows(conn, "ce.timestamp >= ? AND ce.timestamp <= ?", lo, hi + "~"):
        e = _edit(r)
        if e is None:
            continue
        rid, rel = _locate(tops, e["path"])
        if rid is not None:
            e["repo"], e["rel"] = rid, rel
            index.setdefault((rid, rel), []).append(e)
    work = []
    files_of = {}
    for r in _q(conn, 'SELECT commit_id, path FROM commit_file WHERE commit_id IN (SELECT value FROM json_each(?))',
                json.dumps([c["commit_id"] for c in commits])):
        files_of.setdefault(r[0], []).append(r[1])
    for c in commits:
        t = _commit_time(c)
        per = {}
        for p in files_of.get(c["commit_id"], ()):
            for e in index.get((c["git_repo_id"], p), ()):
                if _in_window(e["at"], t):
                    per.setdefault(e["session"], []).append(e)
        if per:
            work.append((c["commit_id"], per))
    fc.prefetch([(cid, e["rel"]) for cid, per in work for edits in per.values() for e in edits])
    todo = []      # git runs before the write transaction, never inside it
    for cid, per in work:
        for sid, edits in per.items():
            survived = [e for e in edits if survives(e, fc.get(cid, e["rel"]))]
            todo.append((sid, cid, len({e["rel"] for e in edits}), len(survived)))
    changed = 0
    with db.write(conn):
        for sid, cid, mfiles, medits in todo:
            if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
                continue
            if _upsert_link(conn, sid, cid, "content" if medits else "files", None, mfiles, medits):
                changed += 1
            sessions.add(sid)
    return changed, sessions


def outcomes(conn, session_ids=None, fc=None):
    """edit_outcome for every edit call of these sessions (all when None). Returns rows written."""
    fc = fc or _Files(conn)
    if session_ids is None:
        rows = _edit_rows(conn, "1")
    else:
        rows = _edit_rows(conn, "tc.session_id IN (SELECT value FROM json_each(?))", json.dumps(sorted(session_ids)))
    if not rows:
        return 0
    tops = _toplevels(conn)
    linked = {}
    sids = sorted({r["session_id"] for r in rows})
    for r in _q(conn, """SELECT sc.session_id, c.commit_id, c.git_repo_id, c.committed_at, c.discovered_at, f.path
                         FROM session_commit sc JOIN "commit" c ON c.commit_id = sc.commit_id
                         JOIN commit_file f ON f.commit_id = c.commit_id
                         WHERE sc.session_id IN (SELECT value FROM json_each(?))""", json.dumps(sids)):
        linked.setdefault((r["session_id"], r["git_repo_id"], r["path"]), []).append((_commit_time(r), r["commit_id"]))
    drop, res, judged = [], [], []      # computed first (git), written in one short transaction
    for r in rows:
        e = _edit(r)
        if e is None:
            drop.append(r["tool_call_id"])
            continue
        rid, rel = _locate(tops, e["path"])
        cands = [x for x in linked.get((e["session"], rid, rel), ()) if _in_window(e["at"], x[0])] if rid else []
        judged.append((e, rel, cands))
    fc.prefetch([(k, rel) for _e, rel, cands in judged for _t, k in cands])
    for e, rel, cands in judged:
        cid, surv = None, None
        if cands:
            cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
            cid, surv = cands[0][1], 0                  # newest that touched the file ...
            for _t, k in cands:
                if survives(e, fc.get(k, rel)):         # ... unless a (newest) one kept the text
                    cid, surv = k, 1
                    break
        res.append((e["id"], cid, surv))
    now = db.now_iso()
    with db.write(conn):
        for tid in drop:
            conn.execute("DELETE FROM edit_outcome WHERE tool_call_id = ?", (tid,))
        for tid, cid, surv in res:
            conn.execute("""INSERT INTO edit_outcome (tool_call_id, commit_id, survived, checked_at) VALUES (?, ?, ?, ?)
                            ON CONFLICT (tool_call_id) DO UPDATE SET commit_id = excluded.commit_id,
                              survived = excluded.survived, checked_at = excluded.checked_at""",
                         (tid, cid, surv, now))
    return len(res)


def attribute(conn, commit_ids):
    """Link these commits and refresh the outcomes of every session linked to them. Returns pairs new/upgraded."""
    fc = _Files(conn)
    changed, sessions = link(conn, commit_ids, fc)
    if sessions:
        outcomes(conn, sessions, fc)
    return changed


# ------------------------------------------------------------------ ingest hook
def after_ingest(conn):
    """Method 1 over new Bash calls and attribution for new Edit / Write calls since the last run (block-id
    watermark). Never raises."""
    if not _after_lock.acquire(blocking=False):
        return None
    try:
        if not _has_tables(conn):
            return None
        wm = db.get_setting(conn, WATERMARK_KEY, 0) or 0
        top = db.one(conn, "SELECT max(block_id) FROM content_block") or 0
        if top <= wm:
            return None
        stats = {}
        try:
            stats = _process_range(conn, wm, top)
        except Exception as e:  # noqa: BLE001
            log.warning("commit link after ingest failed: %s: %s", type(e).__name__, e)
            stats = {"error": f"{type(e).__name__}: {e}"}
        db.set_setting(conn, WATERMARK_KEY, top)
        return stats
    except Exception as e:  # noqa: BLE001
        log.warning("commit link after ingest failed: %s: %s", type(e).__name__, e)
        return None
    finally:
        _after_lock.release()


def _process_range(conn, lo, hi):
    m1 = process_bash(conn, lo, hi)
    cids = set(m1["commits"])
    if cids:
        done, _failed, _left = enrich_many(conn, cids)
        cids = {c for c in cids if db.one(conn, 'SELECT 1 FROM "commit" WHERE commit_id = ?', c)} | set(done)
    edits = _edit_rows(conn, """((tc.call_block_id > ? AND tc.call_block_id <= ?)
                                 OR (tc.result_block_id > ? AND tc.result_block_id <= ?))""", lo, hi, lo, hi)
    sessions = {r["session_id"] for r in edits}
    if edits:
        ts = [t for t in (_epoch(r["called_at"]) for r in edits) if t is not None]
        if ts:
            a, b = _iso(min(ts) - WINDOW_AFTER_S - 1), _iso(max(ts) + WINDOW_BEFORE_S + 1)
            cids |= {r[0] for r in _q(conn, """SELECT commit_id FROM "commit" WHERE
                                               coalesce(committed_at, discovered_at) BETWEEN ? AND ?""", a, b + "~")}
    fc = _Files(conn)
    changed, linked_sessions = link(conn, cids, fc) if cids else (0, set())
    sessions |= linked_sessions
    n = outcomes(conn, sessions, fc) if sessions else 0
    return {"agent_commits": len(m1["commits"]), "pr_links": m1["pr_links"], "linked": changed, "edits_checked": n}


# ------------------------------------------------------------------ method 3: scan
def _enrich_and_link(conn):
    ids = enrich_pending(conn, budget_s=SWEEP_ENRICH_BUDGET_S)
    return {"enriched": len(ids), "linked": attribute(conn, ids) if ids else 0}


def scan_repos(conn, force=True, timeout=SCAN_TIMEOUT_S, budget_s=None):
    """`git log --all` of every repo on disk (only those due when not force), then batch enrichment of everything
    unenriched (within budget_s seconds when given: the periodic sweep leaves the rest to the next sweep) and
    attribution. Returns {repos, scanned, new_commits, linked}."""
    interval = db.get_setting(conn, "commit_scan_interval_s", DEFAULT_SCAN_INTERVAL_S)
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = DEFAULT_SCAN_INTERVAL_S
    repos = _q(conn, "SELECT * FROM git_repo ORDER BY git_repo_id")
    out = {"repos": len(repos), "scanned": 0, "new_commits": 0, "linked": 0}
    now = time.time()
    for r in repos:
        if not _on_disk(r["common_dir"]):
            continue
        last = _epoch(r["commit_scanned_at"])
        if not force and last is not None and now - last < interval:
            continue
        try:
            new = _scan_repo(conn, r, timeout)
        except CommitError as e:
            log.info("scan of %s abandoned: %s", r["common_dir"], e)
            continue
        out["scanned"] += 1
        out["new_commits"] += new
    ids = enrich_pending(conn, budget_s=budget_s)
    if ids:
        out["linked"] = attribute(conn, ids)
    return out


def _scan_repo(conn, r, timeout):
    """Record the repo's commits since the last scan (one `git log`, one transaction); returns how many are new.
    They are enriched afterwards, in batches, by scan_repos."""
    started = time.time()
    rid = r["git_repo_id"]
    last = _epoch(r["commit_scanned_at"])
    if last is not None:
        since = last - RESCAN_OVERLAP_S
    else:
        first = db.one(conn, """SELECT min(e.timestamp) FROM entry e JOIN directory d ON d.directory_id = e.directory_id
                                WHERE d.git_repo_id = ?""", rid)
        first = _epoch(first) or _epoch(db.one(conn, 'SELECT min(coalesce(committed_at, discovered_at)) FROM "commit" WHERE git_repo_id = ?',
                                               rid)) or started
        since = first - FIRST_SCAN_BACK_S
    out = _git(r["common_dir"], "log", "--all", "--source", f"--since={_iso(since)}",
               "--format=%H%x00%S%x00%ct%x00%s", timeout=timeout)
    known = {row[0] for row in _q(conn, 'SELECT sha FROM "commit" WHERE git_repo_id = ?', rid)}
    short = [k for k in known if len(k) < 40]
    new = 0
    with db.write(conn):
        for line in out.splitlines():
            parts = line.split("\0")
            if len(parts) < 4 or not re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                continue
            sha, src, ct, subject = parts[0], parts[1], parts[2], parts[3]
            if sha in known:
                continue
            known.add(sha)
            branch = src[len("refs/heads/"):] if src.startswith("refs/heads/") else (src or None)
            cat = _iso(int(ct)) if ct.isdigit() else None
            if any(sha.startswith(k) for k in short):     # a short row (method 1): upgraded in place, keeps its method
                record_commit(conn, rid, sha, "scan", branch=branch, subject=subject or None, committed_at=cat)
                continue
            conn.execute("""INSERT INTO "commit" (git_repo_id, sha, branch, subject, committed_at, discovered_via, discovered_at)
                            VALUES (?, ?, ?, ?, ?, 'scan', ?) ON CONFLICT DO NOTHING""",
                         (rid, sha, branch, subject or None, cat, db.now_iso()))
            new += 1
        conn.execute("UPDATE git_repo SET commit_scanned_at = ? WHERE git_repo_id = ?", (db.now_iso(started), rid))
    return new


# ------------------------------------------------------------------ method 2: hook deliveries
def queue_path():
    return os.path.join(config.app_home(), "commit-queue.jsonl")


def _validate(body):
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    sha = norm_sha(body.get("sha"))
    if not sha:
        raise BadRequest("sha must be 7 to 40 hex characters")
    cd, top = body.get("common_dir"), body.get("toplevel")
    cd = cd if isinstance(cd, str) and cd.strip() else None
    top = top if isinstance(top, str) and top.strip() else None
    if not cd and not top:
        raise BadRequest("common_dir or toplevel is required")
    branch = body.get("branch") if isinstance(body.get("branch"), str) and body.get("branch") else None
    t = body.get("time") if isinstance(body.get("time"), str) else None
    return sha, cd, top, branch, t


def receive(conn, body, queue_on_failure=True):
    """A hook delivery: record the commit (hook), enrich and link it. Returns {commit, linked, queued}."""
    sha, cd, top, branch, t = _validate(body)
    rid = resolve_repo(conn, cd, top)
    if rid is None:
        raise NotFound("not a known repository and not on disk")
    te = _epoch(t)
    cid, _ = record_commit(conn, rid, sha, "hook", branch=branch, committed_at=_iso(te) if te else None)
    queued = False
    try:
        keep = enrich(conn, cid)
        cid = keep or cid
        attribute(conn, [cid])
    except Exception as e:  # noqa: BLE001 - recorded; the next sweep retries
        if not queue_on_failure:
            raise
        log.info("hook delivery %s queued: %s", sha, e)
        with db.write(conn):
            conn.execute("INSERT INTO commit_queue (received_at, payload_json, status) VALUES (?, ?, 'pending')",
                         (db.now_iso(), json.dumps(body)))
        queued = True
    if not db.one(conn, 'SELECT 1 FROM "commit" WHERE commit_id = ?', cid):   # merged into another row meanwhile
        cid = db.one(conn, 'SELECT commit_id FROM "commit" WHERE git_repo_id = ? AND (sha LIKE ? || \'%\' OR ? LIKE sha || \'%\')',
                     rid, sha, sha)
    return {"commit": commit_dict(conn, cid), "linked": db.one(conn, "SELECT count(*) FROM session_commit WHERE commit_id = ?", cid),
            "queued": queued}


def drain_queue_file(conn):
    """Move the lines of <app data>/commit-queue.jsonl into commit_queue; the file is emptied only after the rows
    are committed (renamed aside first, so lines a hook appends meanwhile are kept for the next sweep)."""
    path = queue_path()
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return 0
    work = path + ".draining"
    if not os.path.exists(work):      # a leftover from an interrupted drain is processed first
        os.replace(path, work)
    with open(work, "rb") as f:
        lines = [l.decode("utf-8", "replace").strip() for l in f.read().split(b"\n")]
    n = 0
    with db.write(conn):
        for line in lines:
            if not line:
                continue
            try:
                payload = json.loads(line)
                conn.execute("INSERT INTO commit_queue (received_at, payload_json, status) VALUES (?, ?, 'pending')",
                             (db.now_iso(), json.dumps(payload)))
            except ValueError:
                conn.execute("INSERT INTO commit_queue (received_at, payload_json, status, error) VALUES (?, ?, 'failed', ?)",
                             (db.now_iso(), json.dumps(line), "not JSON"))
            n += 1
    os.remove(work)
    if not os.path.exists(path):
        open(path, "a").close()
    return n


def process_queue(conn, limit=500):
    """Process pending commit_queue rows. Returns {"done": n, "failed": n}."""
    out = {"done": 0, "failed": 0}
    for r in _q(conn, "SELECT queue_id, payload_json FROM commit_queue WHERE status = 'pending' ORDER BY queue_id LIMIT ?", limit):
        try:
            receive(conn, json.loads(r["payload_json"]), queue_on_failure=False)
            status, err = "done", None
        except Exception as e:  # noqa: BLE001
            status, err = "failed", f"{type(e).__name__}: {e}"[:500]
        with db.write(conn):
            conn.execute("UPDATE commit_queue SET status = ?, error = ? WHERE queue_id = ?", (status, err, r["queue_id"]))
        out[status] += 1
    return out


# ------------------------------------------------------------------ sweep / full backfill
def sweep(conn, scan=True):
    """The scheduler's part: drain the hook queue, scan the repos that are due (when scan), enrich and link what is
    pending. Never raises."""
    if not _sweep_lock.acquire(blocking=False):
        return None
    try:
        if not _has_tables(conn):
            return None
        out = {}
        steps = [("queue_file", drain_queue_file), ("queue", process_queue)]
        steps.append(("scan", lambda c: scan_repos(c, force=False, budget_s=SWEEP_ENRICH_BUDGET_S)) if scan
                     else ("enrich", _enrich_and_link))
        for key, fn in steps:
            try:
                out[key] = fn(conn)
            except Exception as e:  # noqa: BLE001
                log.warning("commit sweep step %s failed: %s: %s", key, type(e).__name__, e)
                out[key] = {"error": f"{type(e).__name__}: {e}"}
        return out
    finally:
        _sweep_lock.release()


def scan_now(conn):
    """`commits scan` / POST /api/commits/scan: drain the queue, then scan every repo on disk now."""
    if _has_tables(conn):
        try:
            drain_queue_file(conn)
            process_queue(conn)
        except Exception as e:  # noqa: BLE001
            log.warning("commit queue: %s: %s", type(e).__name__, e)
    with _sweep_lock:
        return scan_repos(conn, force=True)


def link_all(conn):
    """`commits link`: method 1 over every Bash call, enrichment, attribution and outcomes over everything."""
    m1 = process_bash(conn)
    enriched = enrich_pending(conn)
    fc = _Files(conn)
    changed, _ = link(conn, None, fc)
    n = outcomes(conn, None, fc)
    top = db.one(conn, "SELECT max(block_id) FROM content_block") or 0
    if top > (db.get_setting(conn, WATERMARK_KEY, 0) or 0):
        db.set_setting(conn, WATERMARK_KEY, top)
    return {"agent_commits": len(set(m1["commits"])), "pr_links": m1["pr_links"], "enriched": len(enriched),
            "linked": changed, "edits_checked": n}


# ------------------------------------------------------------------ read side
def commit_dict(conn, commit_id):
    c = conn.execute("SELECT * FROM v_commit WHERE commit_id = ?", (commit_id,)).fetchone()
    if c is None:
        return None
    fl = _q(conn, "SELECT path, change, old_path, additions, deletions FROM commit_file WHERE commit_id = ? ORDER BY path", commit_id)
    return {"sha": c["sha"], "short_sha": c["sha"][:7], "branch": c["branch"], "subject": c["subject"],
            "committed_at": c["committed_at"], "discovered_via": c["discovered_via"],
            "repo": {"slug": c["slug"], "common_dir": c["common_dir"]},
            "files": [f["path"] for f in fl],
            "commit_id": c["commit_id"], "body": c["body"], "author_name": c["author_name"], "author_email": c["author_email"],
            "authored_at": c["authored_at"], "parents": json.loads(c["parents_json"]) if c["parents_json"] else None,
            "enriched": bool(c["enriched"]), "discovered_at": c["discovered_at"],
            "file_changes": [dict(f) for f in fl]}


def _order_key(c):
    return c["committed_at"] or c["discovered_at"] or ""


def session_commits(conn, session_id):
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", session_id):
        raise NotFound("unknown session")
    out = []
    for r in _q(conn, "SELECT commit_id, method, matched_files, matched_edits FROM session_commit WHERE session_id = ?", session_id):
        d = commit_dict(conn, r["commit_id"])
        e = conn.execute("""SELECT count(*) AS total, coalesce(sum(o.survived), 0) AS survived FROM edit_outcome o
                            JOIN tool_call tc ON tc.tool_call_id = o.tool_call_id
                            WHERE o.commit_id = ? AND tc.session_id = ?""", (r["commit_id"], session_id)).fetchone()
        d.update(method=r["method"], matched_files=r["matched_files"], matched_edits=r["matched_edits"],
                 edits={"total": e["total"], "survived": e["survived"], "lost": e["total"] - e["survived"]})
        out.append(d)
    out.sort(key=_order_key, reverse=True)
    return {"commits": out}


def by_sha(conn, sha):
    s = norm_sha(sha)
    if not s:
        raise BadRequest("sha must be 7 to 40 hex characters")
    rows = _q(conn, """SELECT commit_id, sha FROM "commit" WHERE sha LIKE ? || '%' OR ? LIKE sha || '%' ORDER BY commit_id""", s, s)
    if not rows:
        raise NotFound("unknown commit")
    if len({r["sha"] for r in rows}) > 1:
        raise Ambiguous("several commits match this prefix", sorted({r["sha"] for r in rows}))
    # one sha in several clones of a repository: the row with the most linked sessions
    cid = max(rows, key=lambda r: (db.one(conn, "SELECT count(*) FROM session_commit WHERE commit_id = ?", r["commit_id"]),
                                   -r["commit_id"]))["commit_id"]
    sessions = [{"session_id": r["session_id"], "title": r["title"], "method": r["method"],
                 "matched_edits": r["matched_edits"], "matched_files": r["matched_files"]}
                for r in _q(conn, "SELECT * FROM v_session_commit WHERE commit_id = ? ORDER BY linked_at", cid)]
    return {"commit": commit_dict(conn, cid), "sessions": sessions}


def work_tree_test():
    """in_work_tree(path, cwd): whether the file's directory or an ancestor contains .git. Remembers the directories
    it looked at, so use a new one per request."""
    has_git, by_dir = {}, {}

    def inside(real):
        if real not in has_git:
            up = os.path.dirname(real)
            has_git[real] = os.path.exists(os.path.join(real, ".git")) or (up != real and inside(up))
        return has_git[real]

    def in_work_tree(path, cwd):
        if not isinstance(path, str) or not path:
            return False
        folder = os.path.dirname(os.path.join(cwd or "", path))
        if not os.path.isabs(folder):
            return False
        if folder not in by_dir:
            by_dir[folder] = inside(os.path.realpath(folder))
        return by_dir[folder]
    return in_work_tree


def unshipped(conn, session_id, in_work_tree=None):
    """The session's edits in no commit, oldest first; with in_work_tree only those it accepts."""
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", session_id):
        raise NotFound("unknown session")
    rows = _q(conn, """SELECT o.tool_call_id, t.name AS tool, cb.input_json, ce.timestamp AS called_at, d.path AS cwd
                       FROM edit_outcome o JOIN tool_call tc ON tc.tool_call_id = o.tool_call_id
                       JOIN tool t ON t.tool_id = tc.tool_id
                       JOIN content_block cb ON cb.block_id = tc.call_block_id JOIN entry ce ON ce.entry_id = cb.entry_id
                       LEFT JOIN directory d ON d.directory_id = ce.directory_id
                       WHERE tc.session_id = ? AND o.commit_id IS NULL ORDER BY ce.timestamp, o.tool_call_id""", session_id)
    out = []
    for r in rows:
        try:
            inp = json.loads(r["input_json"] or "{}")
        except ValueError:
            inp = {}
        fp = inp.get("notebook_path") if r["tool"] == "NotebookEdit" else inp.get("file_path")
        if in_work_tree and not in_work_tree(fp, r["cwd"]):
            continue
        out.append({"tool_call_id": r["tool_call_id"], "tool": r["tool"], "file_path": fp, "called_at": r["called_at"]})
    return {"edits": out}


def unshipped_since(conn, since, in_work_tree):
    """{session_id: newest called_at} of the sessions with an unshipped edit in a work tree called at or after since (ISO).
    The first step finds the few sessions active since then through entry_session_time, not every old edit."""
    out = {}
    for r in conn.execute("""
        WITH thread AS (SELECT session_id, '' AS thread_key FROM session
                        UNION ALL SELECT session_id, native_agent_id FROM subagent),
             recent AS MATERIALIZED (SELECT session_id, thread_key FROM thread t WHERE EXISTS (
                 SELECT 1 FROM entry e WHERE e.session_id = t.session_id AND e.thread_key = t.thread_key AND e.timestamp >= ?1))
        SELECT tc.session_id, ce.timestamp AS at, d.path AS cwd,
               json_extract(cb.input_json, iif(t.name = 'NotebookEdit', '$.notebook_path', '$.file_path')) AS file_path
        FROM recent r
        CROSS JOIN tool_call tc ON tc.session_id = r.session_id AND tc.thread_key = r.thread_key
        CROSS JOIN edit_outcome o ON o.tool_call_id = tc.tool_call_id AND o.commit_id IS NULL
        CROSS JOIN content_block cb ON cb.block_id = tc.call_block_id
        CROSS JOIN entry ce ON ce.entry_id = cb.entry_id AND ce.timestamp >= ?1
        CROSS JOIN tool t ON t.tool_id = tc.tool_id
        LEFT JOIN directory d ON d.directory_id = ce.directory_id""", (since,)):
        if r["at"] > out.get(r["session_id"], "") and in_work_tree(r["file_path"], r["cwd"]):
            out[r["session_id"]] = r["at"]
    return out


def counts_by_session(conn):
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT session_id, count(*) FROM session_commit GROUP BY session_id")}
    except Exception:  # noqa: BLE001 - before migration 0009
        return {}


def previews(conn, session_ids, limit=20):
    """{session_id: [{short_sha, subject}]} newest first, for the UI chip's hover."""
    out = {}
    try:
        rows = _q(conn, """SELECT session_id, short_sha, subject, coalesce(committed_at, '') AS t FROM v_session_commit
                           WHERE session_id IN (SELECT value FROM json_each(?)) ORDER BY t DESC""", json.dumps(sorted(session_ids)))
    except Exception:  # noqa: BLE001
        return out
    for r in rows:
        lst = out.setdefault(r["session_id"], [])
        if len(lst) < limit:
            lst.append({"short_sha": r["short_sha"], "subject": r["subject"]})
    return out


def health(conn):
    try:
        return {"commits": db.one(conn, 'SELECT count(*) FROM "commit"'),
                "links": db.one(conn, "SELECT count(*) FROM session_commit"),
                "edits_checked": db.one(conn, "SELECT count(*) FROM edit_outcome"),
                "edits_unshipped": db.one(conn, "SELECT count(*) FROM edit_outcome WHERE commit_id IS NULL"),
                "queue_pending": db.one(conn, "SELECT count(*) FROM commit_queue WHERE status = 'pending'")}
    except Exception:  # noqa: BLE001 - before migration 0009
        return None
