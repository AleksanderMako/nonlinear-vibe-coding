"""Command line: .venv/bin/python -m forks <command>

  migrate             recovery check + apply pending migrations
  ingest              full scan of the Claude Code data (incremental; = rescan), legacy import, fork detection
  health [--full]     integrity, FTS integrity, orphans, counts (exit 1 when not ok)
  backup              VACUUM INTO backups/forks-YYYYMMDD.db + export/app-YYYYMMDD.json
  providers           the registered providers (key, label, capabilities, default, installed); exit 1 on a load error
  search QUERY        full-text search (--sort rank|oldest|newest, --kinds prompt,reply, --family SESSION);
                      words are stemmed, all-word hits come before some-word hits, reply hits carry the prompt
  export PATH         write the app tables as JSON
  purge [--yes]       delete archived rows of missing files that no app row references
  paths               print the database path and the directories in use
  commits scan        scan every repository on disk for new commits now (docs/features/commit-link.md)
  commits link        method 1 backfill (agent `git commit` output) + attribution over everything
  commits list SESSION   the session's commits (sha, branch, subject, method, edits)
  commits show SHA    a commit (full sha or prefix >= 7) and its sessions
  hook install|uninstall|status   the global post-commit / post-rewrite hooks (core.hooksPath)
"""
import argparse
import json
import sys
import time

from . import commits, config, db, detect, hooks, legacy, providers, repo
from .ingest.scheduler import full_scan
from .service import prepare_database


def _print(obj):
    print(json.dumps(obj, indent=2, default=str))


def cmd_migrate(args):
    _print(prepare_database())


def cmd_ingest(args):
    prep = prepare_database()
    conn = db.connect()
    try:
        t0 = time.time()
        stats = full_scan(conn)
        leg = legacy.import_legacy(conn)
        found = detect.detect_forks(conn)
        stats.update(detected_forks=len(found))
        stats["commits"] = commits.sweep(conn, scan=False)
        db.set_setting(conn, "last_scan", dict(stats, at=db.now_iso()))
        _print({"startup": prep, "scan": stats, "legacy": leg, "seconds": round(time.time() - t0, 2),
                "db_path": config.db_path()})
    finally:
        db.close(conn)


def cmd_health(args):
    prepare_database()
    conn = db.connect()
    try:
        h = repo.health(conn, full=args.full)
        _print(h)
        return 0 if h["ok"] else 1
    finally:
        conn.close()


def cmd_providers(args):
    """docs/features/provider-interface.md: the registered providers; exit 1 when a module failed to load."""
    prepare_database()
    with db.connection() as conn:
        _print(providers.describe(conn))          # stdout: exactly one JSON document, the list
    errs = providers.errors()
    if errs:
        print(json.dumps({"errors": errs}, indent=2), file=sys.stderr)
        return 1
    return 0


def cmd_backup(args):
    prepare_database()
    _print(db.backup())


def cmd_search(args):
    prepare_database()
    with db.connection() as conn:
        kinds = [k for k in (args.kinds or "").split(",") if k] or None
        _print(repo.search(conn, " ".join(args.query), args.limit, family=args.family, sort=args.sort, kinds=kinds))


def cmd_export(args):
    prepare_database()
    with db.connection() as conn:
        print(db.export_app_data(conn, args.path))


def cmd_purge(args):
    """Design §6.2: explicit, never automatic."""
    prepare_database()
    with db.connection() as conn:
        rows = conn.execute("""
            SELECT f.file_id, f.path FROM source_file f
            WHERE f.status = 'missing' AND NOT EXISTS (
                SELECT 1 FROM session s WHERE s.file_id = f.file_id AND (
                    s.session_id IN (SELECT session_id FROM anchor) OR s.session_id IN (SELECT session_id FROM fork)
                    OR s.session_id IN (SELECT parent_session_id FROM fork) OR s.session_id IN (SELECT session_id FROM app_prompt)
                    OR s.session_id IN (SELECT session_id FROM run)))""").fetchall()
        _print({"purgeable_files": [r["path"] for r in rows], "dry_run": not args.yes})
        if args.yes and rows:
            with db.write(conn):
                for r in rows:
                    conn.execute("DELETE FROM source_file WHERE file_id = ?", (r["file_id"],))
            conn.execute("PRAGMA incremental_vacuum").fetchall()  # steps once per freed page


def cmd_paths(args):
    _print({"app_home": config.app_home(), "db": config.db_path(), "claude_dir": config.claude_dir(),
            "legacy_dir": config.legacy_dir(), "backups": config.backups_dir(), "runs": config.runs_dir(),
            "export": config.export_dir()})


def cmd_commits(args):
    prepare_database()
    conn = db.connect()
    try:
        if args.action == "scan":
            _print(commits.scan_now(conn))
        elif args.action == "link":
            _print(commits.link_all(conn))
        elif args.action == "list":
            if not args.arg:
                print("usage: python -m forks commits list SESSION", file=sys.stderr)
                return 2
            try:
                out = commits.session_commits(conn, args.arg)
            except commits.NotFound as e:
                print(str(e), file=sys.stderr)
                return 1
            _print({"session_id": args.arg, "commits": [
                {"sha": c["sha"], "short_sha": c["short_sha"], "branch": c["branch"], "subject": c["subject"],
                 "committed_at": c["committed_at"], "method": c["method"], "discovered_via": c["discovered_via"],
                 "edits": c["edits"], "files": c["files"]} for c in out["commits"]]})
        elif args.action == "show":
            if not args.arg:
                print("usage: python -m forks commits show SHA", file=sys.stderr)
                return 2
            try:
                _print(commits.by_sha(conn, args.arg))
            except commits.Ambiguous as e:
                _print({"error": str(e), "candidates": e.candidates})
                return 1
            except (commits.NotFound, commits.BadRequest) as e:
                print(str(e), file=sys.stderr)
                return 1
        return 0
    finally:
        db.close(conn)


def cmd_hook(args):
    if args.action == "install":
        _print(hooks.install())
    elif args.action == "uninstall":
        _print(hooks.uninstall())
    else:
        _print(hooks.status())
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m forks", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("ingest", aliases=["rescan"]).set_defaults(fn=cmd_ingest)
    h = sub.add_parser("health")
    h.add_argument("--full", action="store_true", help="PRAGMA integrity_check instead of quick_check")
    h.set_defaults(fn=cmd_health)
    sub.add_parser("backup").set_defaults(fn=cmd_backup)
    sub.add_parser("providers").set_defaults(fn=cmd_providers)
    s = sub.add_parser("search")
    s.add_argument("query", nargs="+")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--sort", choices=repo.SEARCH_SORTS, default="rank", help="best first (default), oldest or newest")
    s.add_argument("--kinds", default=None, help="comma-separated: prompt,reply,thinking,tool_output (default all)")
    s.add_argument("--family", default=None, help="a session id: only its fork family (default: everywhere)")
    s.set_defaults(fn=cmd_search)
    e = sub.add_parser("export")
    e.add_argument("path")
    e.set_defaults(fn=cmd_export)
    pu = sub.add_parser("purge")
    pu.add_argument("--yes", action="store_true")
    pu.set_defaults(fn=cmd_purge)
    sub.add_parser("paths").set_defaults(fn=cmd_paths)
    c = sub.add_parser("commits")
    c.add_argument("action", choices=["scan", "link", "list", "show"])
    c.add_argument("arg", nargs="?")
    c.set_defaults(fn=cmd_commits)
    hk = sub.add_parser("hook")
    hk.add_argument("action", choices=["install", "uninstall", "status"])
    hk.set_defaults(fn=cmd_hook)
    args = p.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
