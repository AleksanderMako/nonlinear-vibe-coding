import os
import sqlite3
import subprocess

from conftest import REPO


def objects(c):
    return dict(c.execute("""SELECT type, count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'
                             AND name NOT LIKE '%fts_%' AND name NOT LIKE '%yoyo%' GROUP BY type""").fetchall())


def test_migrate_applies_baseline_once(env):
    from forks import config, migrate
    assert migrate.migrate() == ["0001.baseline", "0002.command-titles", "0003.last-interacted",
                                 "0004.prompt-ordering", "0005.machine-identity",
                                 "0006.context-usage", "0007.lean-fork", "0008.merge-back",
                                 "0009.commit-link", "0010.outcome-labels", "0011.search-recall",
                                 "0012.permission-approval", "0013.attention-inbox"]
    assert migrate.migrate() == []
    c = sqlite3.connect(config.db_path())
    assert objects(c) == {"table": 67, "view": 25, "index": 50, "trigger": 6}  # 0011: 1 table, 1 index, fts rebuilt; 0003: view_event, 2 views, 1 index; 0004 replaces the 2 views; 0005: 1 index; 0006: 1 view; 0007: 1 table, 1 index; 0008: 1 table, 1 index; 0009: 5 tables, 2 views, 4 indexes; 0010: 1 table, 1 view, 1 index
    assert c.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT count(*) FROM permission_preset").fetchone()[0] == 5
    assert c.execute("PRAGMA user_version").fetchone()[0] == 13  # = the latest migration


def test_connect_sets_pragmas(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_schema_applies_with_macos_cli(tmp_path):
    db = tmp_path / "cli.db"
    schema = os.path.join(REPO, "docs", "data-model", "03-schema.sql")
    with open(schema) as f:
        r = subprocess.run(["sqlite3", str(db)], stdin=f, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    assert objects(c) == {"table": 54, "view": 19, "index": 38, "trigger": 6}


def test_migration_file_matches_design_schema():
    """0001 is 03-schema.sql minus the per-connection PRAGMA lines and BEGIN/COMMIT (user_version kept)."""
    with open(os.path.join(REPO, "docs", "data-model", "03-schema.sql")) as f:
        design = [l for l in f.read().splitlines() if not l.strip().startswith("PRAGMA ") and l.strip() not in ("BEGIN;", "COMMIT;")]
    design.append("PRAGMA user_version = 1;")
    with open(os.path.join(REPO, "forks", "migrations", "0001.baseline.sql")) as f:
        mig = f.read().splitlines()
    body = [l for l in mig[4:] if l.strip()]  # the 4-line migration header
    assert body == [l for l in design if l.strip()]
