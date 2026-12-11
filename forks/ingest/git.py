"""Git inspection of directories (provider-neutral, docs/features/provider-interface.md rule 7): the repo,
toplevel and worktree flag of a directory row, used by every ingester's derived pass and by commit link."""
import os
import re
import subprocess

from .. import db


def git_info(path):
    def run(*args):
        try:
            r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    top = run("rev-parse", "--show-toplevel")
    if not top:
        return None
    common = run("rev-parse", "--path-format=absolute", "--git-common-dir")
    gitdir = run("rev-parse", "--path-format=absolute", "--git-dir")
    origin = run("config", "--get", "remote.origin.url")
    slug = None
    if origin:
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", origin)
        slug = m.group(1) if m else None
    return {"toplevel": top, "common_dir": os.path.realpath(common) if common else None,
            "is_worktree": int(bool(common and gitdir and os.path.realpath(common) != os.path.realpath(gitdir))),
            "origin": origin, "slug": slug}


def upsert_git_repo(conn, mid, info):
    """The git_repo row of a git_info() result (created or refreshed); its id."""
    conn.execute("""INSERT INTO git_repo (machine_id, common_dir, origin_url, github_slug, checked_at) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (machine_id, common_dir) DO UPDATE SET origin_url = excluded.origin_url,
                      github_slug = excluded.github_slug, checked_at = excluded.checked_at""",
                 (mid, info["common_dir"], info["origin"], info["slug"], db.now_iso()))
    return db.one(conn, "SELECT git_repo_id FROM git_repo WHERE machine_id = ? AND common_dir = ?", mid, info["common_dir"])


def check_directory(conn, mid, directory_id, path):
    """git rev-parse for one directory row: its repo, toplevel, worktree flag (used by the derived pass and by
    forks/commits.py for directories a new Bash call ran in before the next full scan checked them)."""
    exists = os.path.isdir(path)
    info = git_info(path) if exists else None
    with db.write(conn):
        repo_id = None
        if info and info["common_dir"]:
            repo_id = upsert_git_repo(conn, mid, info)
        conn.execute("""UPDATE directory SET git_repo_id = ?, git_toplevel = ?, is_worktree = ?, exists_on_disk = ?, checked_at = ?
                        WHERE directory_id = ?""",
                     (repo_id, info["toplevel"] if info else None, info["is_worktree"] if info else None, int(exists),
                      db.now_iso(), directory_id))
    return repo_id
