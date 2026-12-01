"""Command line: .venv/bin/python -m forks <command>

  migrate             recovery check + apply pending migrations
  ingest              full scan of the Claude Code data (incremental; = rescan), legacy import, fork detection
  health [--full]     integrity, FTS integrity, orphans, counts (exit 1 when not ok)
  backup              VACUUM INTO backups/forks-YYYYMMDD.db + export/app-YYYYMMDD.json
  search QUERY        full-text search over prompts, replies and thinking
  export PATH         write the app tables as JSON
  purge [--yes]       delete archived rows of missing files that no app row references
  paths               print the database path and the directories in use
"""
import argparse
import json
import sys
import time

from . import config, db, detect, legacy, repo
from .providers.claude_code import ingest as cc_ingest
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
        stats = cc_ingest.full_scan(conn)
        leg = legacy.import_legacy(conn)
        found = detect.detect_forks(conn)
        stats.update(detected_forks=len(found))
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


def cmd_backup(args):
    prepare_database()
    _print(db.backup())


def cmd_search(args):
    prepare_database()
    with db.connection() as conn:
        _print(repo.search(conn, " ".join(args.query), args.limit))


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


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m forks", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("ingest", aliases=["rescan"]).set_defaults(fn=cmd_ingest)
    h = sub.add_parser("health")
    h.add_argument("--full", action="store_true", help="PRAGMA integrity_check instead of quick_check")
    h.set_defaults(fn=cmd_health)
    sub.add_parser("backup").set_defaults(fn=cmd_backup)
    s = sub.add_parser("search")
    s.add_argument("query", nargs="+")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_search)
    e = sub.add_parser("export")
    e.add_argument("path")
    e.set_defaults(fn=cmd_export)
    pu = sub.add_parser("purge")
    pu.add_argument("--yes", action="store_true")
    pu.set_defaults(fn=cmd_purge)
    sub.add_parser("paths").set_defaults(fn=cmd_paths)
    args = p.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
