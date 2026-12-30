"""SQLite connections, transactions, backup, JSON export/restore and startup recovery (design §7).

Every connection gets the pragmas the design requires (foreign_keys, WAL, synchronous,
busy_timeout, trusted_schema) and runs in autocommit mode (isolation_level=None), so
every write is an explicit, short ``BEGIN IMMEDIATE`` transaction (see ``write``).
"""
import base64
import contextlib
import fcntl
import glob
import json
import logging
import os
import shutil
import sqlite3
import threading
import time

from . import config

log = logging.getLogger("forks.recovery")
BUSY_TIMEOUT_MS = 30000
BACKUPS_KEPT = 7
EXPORT_FORMAT = "claude-session-forks-app-export"


def now_iso(ts=None):
    """ISO-8601 UTC with milliseconds, the format of every timestamp in the schema."""
    ts = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".%03dZ" % int((ts % 1) * 1000)


def iso_to_epoch(s):
    if not s:
        return None
    try:
        base = time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    frac = 0.0
    if len(s) > 20 and s[19] == ".":
        digits = "".join(ch for ch in s[20:] if ch.isdigit())
        frac = float("0." + digits) if digits else 0.0
    import calendar
    return calendar.timegm(base) + frac


def connect(path=None, readonly=False):
    """Open the database with the per-connection pragmas; asserts foreign_keys = 1."""
    path = path or config.db_path()
    if readonly:
        conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, isolation_level=None,
                               timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000,
                               check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA trusted_schema = ON")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "foreign keys must be on"
    return conn


@contextlib.contextmanager
def connection(path=None):
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write(conn):
    """A BEGIN IMMEDIATE transaction; re-entrant (an inner block joins the outer transaction)."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:   # SQLite ends it itself on some errors
            conn.execute("ROLLBACK")
        raise


def is_busy(error):
    """Whether another connection's lock caused the error, so that the same call can succeed later."""
    return isinstance(error, sqlite3.OperationalError) and any(w in str(error) for w in ("locked", "busy"))


def one(conn, sql, *args):
    row = conn.execute(sql, args).fetchone()
    return row[0] if row else None


def close(conn):
    """Close with PRAGMA optimize (design §6.8)."""
    try:
        conn.execute("PRAGMA optimize")
    except sqlite3.Error:
        pass
    conn.close()


# ------------------------------------------------------------------ settings
def get_setting(conn, key, default=None):
    v = one(conn, "SELECT value_json FROM app_setting WHERE key = ?", key)
    return json.loads(v) if v is not None else default


def set_setting(conn, key, value):
    with write(conn):
        conn.execute("""INSERT INTO app_setting (key, value_json, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json,
                                                        updated_at = excluded.updated_at""",
                     (key, json.dumps(value), now_iso()))


# ------------------------------------------------------------------ checks
def quick_check_file(path):
    """True when the file is a readable SQLite database that passes PRAGMA quick_check."""
    try:
        c = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=10)
        try:
            ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            c.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return ok
        finally:
            c.close()
    except sqlite3.Error:
        return False


def fts_integrity(conn, table):
    """FTS5 'integrity-check' (design §8.3); returns 'ok' or the error text."""
    if table not in ("search_fts", "history_fts"):
        raise ValueError(table)
    try:
        conn.execute(f"INSERT INTO {table} ({table}, rank) VALUES ('integrity-check', 1)")
        return "ok"
    except sqlite3.Error as e:
        return str(e)


# ------------------------------------------------------------------ backup (design §7.2)
_backup_lock = threading.Lock()


def last_backup_time():
    files = sorted(glob.glob(os.path.join(config.backups_dir(), "forks-*.db")))
    return os.path.getmtime(files[-1]) if files else None


def backup_due(max_age_s=24 * 3600):
    t = last_backup_time()
    return t is None or time.time() - t > max_age_s


def backup(conn=None):
    """VACUUM INTO backups/forks-YYYYMMDD.db (keep 7) and write export/app-YYYYMMDD.json."""
    config.ensure_dirs()
    own = conn is None
    conn = conn or connect()
    try:
        with _backup_lock:
            day = time.strftime("%Y%m%d")
            target = os.path.join(config.backups_dir(), f"forks-{day}.db")
            tmp = f"{target}.tmp-{os.getpid()}-{threading.get_ident()}"
            if os.path.exists(tmp):
                os.remove(tmp)
            t0 = time.time()
            conn.execute("VACUUM INTO ?", (tmp,))
            os.replace(tmp, target)
            for old in sorted(glob.glob(os.path.join(config.backups_dir(), "forks-*.db")))[:-BACKUPS_KEPT]:
                os.remove(old)
            export_path = export_app_data(conn, os.path.join(config.export_dir(), f"app-{day}.json"))
            for old in sorted(glob.glob(os.path.join(config.export_dir(), "app-*.json")))[:-BACKUPS_KEPT]:
                os.remove(old)
            info = {"at": now_iso(), "backup": target, "export": export_path,
                    "bytes": os.path.getsize(target), "seconds": round(time.time() - t0, 2)}
            set_setting(conn, "last_backup", info)
            return info
    finally:
        if own:
            close(conn)


def app_tables(conn):
    return [r[0] for r in conn.execute("SELECT name FROM v_app_tables")]


def _columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def export_app_data(conn, path):
    """Every row of the v_app_tables tables plus what they point at outside the app family."""
    tables = {}
    for t in app_tables(conn):
        tables[t] = [dict(r) for r in conn.execute(f'SELECT * FROM "{t}"')]  # quoted: "commit" is a keyword
    session_ids = set()
    for t in ("anchor", "app_prompt", "run", "session_pref", "view_event", "session_label_event",
              "permission_request", "permission_rule", "inbox_dismissal"):
        session_ids |= {r["session_id"] for r in tables.get(t, []) if r["session_id"]}
    for r in tables.get("fork", []):
        session_ids |= {r["session_id"], r["parent_session_id"]}
    sessions = [dict(r) for r in conn.execute(
        "SELECT session_id, provider, native_session_id FROM session WHERE session_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(session_ids)),))]
    att_ids = sorted({r["attachment_id"] for r in tables.get("prompt_attachment", [])})
    attachments = [{"attachment_id": r["attachment_id"], "sha256": r["sha256"], "kind": r["kind"],
                    "media_type": r["media_type"], "byte_size": r["byte_size"],
                    "content_b64": base64.b64encode(r["content"]).decode() if r["content"] is not None else None}
                   for r in conn.execute("SELECT * FROM attachment WHERE attachment_id IN (SELECT value FROM json_each(?))",
                                         (json.dumps(att_ids),))]
    dir_ids = sorted({r["cwd_directory_id"] for r in tables.get("run", []) if r.get("cwd_directory_id")})
    directories = {str(r[0]): r[1] for r in conn.execute(
        "SELECT directory_id, path FROM directory WHERE directory_id IN (SELECT value FROM json_each(?))", (json.dumps(dir_ids),))}
    model_ids = sorted({r["model_id"] for r in tables.get("model_price", [])})
    models = {str(r[0]): r[1] for r in conn.execute(
        "SELECT model_id, name FROM model WHERE model_id IN (SELECT value FROM json_each(?))", (json.dumps(model_ids),))}
    doc = {"format": EXPORT_FORMAT, "version": 1, "exported_at": now_iso(), "db_path": config.db_path(),
           "sessions": sessions, "attachments": attachments, "directories": directories, "models": models,
           "tables": tables}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".tmp-{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, path)
    return path


RESTORE_ORDER = ("app_instance", "launch_target", "permission_preset", "permission_preset_args", "app_setting",
                 "model_price", "anchor", "fork", "app_prompt", "prompt_attachment", "run", "session_pref",
                 "view_event", "session_label_event", "search_event", "permission_request", "permission_rule",
                 "inbox_dismissal")
REPLACE_TABLES = {"launch_target", "permission_preset", "permission_preset_args", "app_setting"}
# Settings that describe this database's own rows (ids), meaningless in a rebuilt one: never restored.
# The commit-link tables are exported but not restored either: they point at ingest-derived rows (git_repo,
# tool_call) whose ids a rebuild changes; `python -m forks commits link` / the scan rebuild them.
LOCAL_SETTINGS = {"commit_link_watermark"}


def restore_app_data(conn, path, machine_id):
    """Load an export into a freshly migrated (and scanned) database. Returns row counts."""
    with open(path) as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT:
        raise ValueError(f"{path}: not an app export")
    if not isinstance(doc.get("tables"), dict) or not isinstance(doc.get("sessions"), list):
        raise ValueError(f"{path}: incomplete app export")
    counts = {}
    with write(conn):
        for s in doc["sessions"]:
            conn.execute("INSERT INTO session (session_id, provider, native_session_id) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                         (s["session_id"], s["provider"], s["native_session_id"]))
        att_map = {}
        for a in doc.get("attachments", []):
            data = base64.b64decode(a["content_b64"]) if a.get("content_b64") is not None else None
            conn.execute("""INSERT INTO attachment (sha256, kind, media_type, byte_size, content) VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT (sha256) DO NOTHING""", (a["sha256"], a["kind"], a["media_type"], a["byte_size"], data))
            att_map[a["attachment_id"]] = one(conn, "SELECT attachment_id FROM attachment WHERE sha256 = ?", a["sha256"])
        dir_map = {}
        for old, p in doc.get("directories", {}).items():
            conn.execute("INSERT INTO directory (machine_id, path) VALUES (?, ?) ON CONFLICT DO NOTHING", (machine_id, p))
            dir_map[int(old)] = one(conn, "SELECT directory_id FROM directory WHERE machine_id = ? AND path = ?", machine_id, p)
        model_map = {}
        for old, name in doc.get("models", {}).items():
            conn.execute("INSERT INTO model (name) VALUES (?) ON CONFLICT DO NOTHING", (name,))
            model_map[int(old)] = one(conn, "SELECT model_id FROM model WHERE name = ?", name)
        tables = doc["tables"]
        for t in RESTORE_ORDER:
            rows = tables.get(t, [])
            cols_now = set(_columns(conn, t))
            for r in rows:
                r = {k: v for k, v in r.items() if k in cols_now}
                if t == "app_setting" and r.get("key") in LOCAL_SETTINGS:
                    continue
                if t == "app_instance":
                    r["machine_id"] = machine_id
                if t == "prompt_attachment":
                    r["attachment_id"] = att_map.get(r["attachment_id"], r["attachment_id"])
                if t == "run" and r.get("cwd_directory_id") is not None:
                    r["cwd_directory_id"] = dir_map.get(r["cwd_directory_id"])
                if t == "model_price":
                    r["model_id"] = model_map.get(r["model_id"], r["model_id"])
                cols = list(r)
                verb = "INSERT OR REPLACE" if t in REPLACE_TABLES else "INSERT OR IGNORE"
                conn.execute(f"{verb} INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             [r[c] for c in cols])
            counts[t] = len(rows)
    return counts


# ------------------------------------------------------------------ recovery (design §7.3)
@contextlib.contextmanager
def startup_lock():
    config.ensure_dirs()
    with open(os.path.join(config.app_home(), ".startup.lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def newest_healthy_backup():
    for b in sorted(glob.glob(os.path.join(config.backups_dir(), "forks-*.db")), reverse=True):
        if quick_check_file(b):
            try:
                c = sqlite3.connect("file:" + b + "?mode=ro", uri=True)
                ok = c.execute("SELECT count(*) FROM sqlite_master WHERE name = '_yoyo_migration'").fetchone()[0] == 1
                c.close()
            except sqlite3.Error:
                ok = False
            if ok:
                return b
    return None


def exports_newest_first():
    return sorted(glob.glob(os.path.join(config.export_dir(), "app-*.json")), reverse=True)


def newest_export():
    files = exports_newest_first()
    return files[0] if files else None


def restore_newest_usable_export(conn, machine_id):
    """Try the exports newest first; an unreadable or invalid one is skipped with a warning.

    Returns {"export", "rows", "skipped": [{"export", "error"}]}, or None (with the skipped
    list in "skipped") when no export could be restored.
    """
    skipped = []
    for path in exports_newest_first():
        try:
            rows = restore_app_data(conn, path, machine_id)
            return {"export": path, "rows": rows, "skipped": skipped}
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as e:
            log.warning("recovery: skipping unusable export %s: %s: %s", path, type(e).__name__, e)
            skipped.append({"export": path, "error": f"{type(e).__name__}: {e}"[:500]})
    return {"export": None, "rows": None, "skipped": skipped}


def recover_if_needed():
    """Run before migrations. Returns one of:
    'ok'       the database exists and passes quick_check;
    'backup'   it was missing or damaged and the newest healthy backup was copied in place;
    'fresh'    it was missing or damaged and no backup exists: the caller rebuilds it by
               migrations + full scan, then restores the newest export or the legacy files.
    The damaged file is kept as forks.db.corrupt-<ts>.
    """
    path = config.db_path()
    result = {"state": "ok", "moved_to": None, "restored_from": None}
    if os.path.exists(path) and not quick_check_file(path):
        ts = time.strftime("%Y%m%dT%H%M%S")
        dest = f"{path}.corrupt-{ts}"
        os.replace(path, dest)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.replace(path + suffix, dest + suffix)
        result["moved_to"] = dest
    if not os.path.exists(path):
        b = newest_healthy_backup()
        if b:
            tmp = path + ".restore-tmp"
            shutil.copyfile(b, tmp)
            os.replace(tmp, path)
            result.update(state="backup", restored_from=b)
        else:
            result["state"] = "fresh"
    return result
