"""The generic source_file state machine (design §8.2), one BEGIN IMMEDIATE transaction per file.

The source_file row is re-read *inside* the write transaction, then the file is stat'ed
and read, so a second process (or thread) that waited for the lock sees the advanced
offset and does nothing twice. Any error rolls the file's batch back and is recorded on
the row in a separate transaction; the next scan retries.
"""
import getpass
import hashlib
import os
import socket

from .. import db

HASH_WINDOW = 4096


def machine_id(conn):
    """The row for this OS account: looked up by (os_user, home_dir). The hostname is informational
    and refreshed when it changes (macOS's gethostname() follows the network), never an identity."""
    host, user, home = socket.gethostname(), getpass.getuser(), os.path.expanduser("~")
    row = conn.execute("SELECT machine_id, hostname FROM machine WHERE os_user = ? AND home_dir = ?", (user, home)).fetchone()
    if row is None:
        with db.write(conn):
            conn.execute("""INSERT INTO machine (hostname, os_user, uid, home_dir) VALUES (?, ?, ?, ?)
                            ON CONFLICT DO NOTHING""", (host, user, os.getuid(), home))
        row = conn.execute("SELECT machine_id, hostname FROM machine WHERE os_user = ? AND home_dir = ?", (user, home)).fetchone()
    elif row["hostname"] != host:
        with db.write(conn):
            conn.execute("UPDATE machine SET hostname = ? WHERE machine_id = ?", (host, row["machine_id"]))
    return row["machine_id"]


def _head_hash(f, length):
    f.seek(0)
    return hashlib.sha256(f.read(min(length, HASH_WINDOW))).hexdigest()


def _tail_hash(f, offset):
    start = max(0, offset - HASH_WINDOW)
    f.seek(start)
    return hashlib.sha256(f.read(offset - start)).hexdigest()


def _row(conn, mid, path):
    return conn.execute("SELECT * FROM source_file WHERE machine_id = ? AND path = ?", (mid, path)).fetchone()


def mark_missing(conn, file_id):
    conn.execute("""UPDATE source_file SET status = 'missing', missing_since = coalesce(missing_since, ?),
                    last_scanned_at = ? WHERE file_id = ? AND status <> 'missing'""",
                 (db.now_iso(), db.now_iso(), file_id))


def record_error(conn, mid, provider, kind, path, err):
    """Outside the failed transaction: remember the error; the next scan retries."""
    msg = f"{type(err).__name__}: {err}"[:2000]
    with db.write(conn):
        row = _row(conn, mid, path)
        if row is None:
            conn.execute("""INSERT INTO source_file (machine_id, provider, kind, path, status, error, last_scanned_at)
                            VALUES (?, ?, ?, ?, 'error', ?, ?)""", (mid, provider, kind, path, msg, db.now_iso()))
        else:
            conn.execute("""UPDATE source_file SET status = 'error', error = ?, missing_since = NULL, last_scanned_at = ?
                            WHERE file_id = ?""", (msg, db.now_iso(), row["file_id"]))


def ingest_incremental(conn, mid, provider, kind, path, on_file, on_line, after=None):
    """Append-only (JSONL) files: read [ingested_offset, EOF), complete lines only.

    on_file(file_id)                       called once per transaction (relink session/subagent rows)
    on_line(file_id, line_no, offset, raw) called per complete line (raw without the '\\n')
    after(file_id)                         called after the lines, inside the same transaction
    Returns 'unchanged', 'appended', 'ingested', 'rewritten', 'missing' or 'error'.
    """
    try:
        with db.write(conn):
            row = _row(conn, mid, path)
            try:
                st = os.stat(path)
            except FileNotFoundError:
                if row is not None:
                    mark_missing(conn, row["file_id"])
                return "missing"
            if (row is not None and row["status"] == "ok" and row["size_bytes"] == st.st_size
                    and row["inode"] == st.st_ino and row["mtime_ns"] == st.st_mtime_ns):
                conn.execute("UPDATE source_file SET last_scanned_at = ? WHERE file_id = ?", (db.now_iso(), row["file_id"]))
                return "unchanged"
            with open(path, "rb") as f:
                result = "appended"
                if row is not None and row["head_sha256"] is not None:
                    off = row["ingested_offset"]
                    if (st.st_size < off or row["inode"] != st.st_ino
                            or _head_hash(f, off) != row["head_sha256"] or _tail_hash(f, off) != row["tail_sha256"]):
                        rewrites = row["rewrite_count"] + 1
                        conn.execute("DELETE FROM source_file WHERE file_id = ?", (row["file_id"],))  # cascades
                        row = conn.execute("""INSERT INTO source_file (machine_id, provider, kind, path, rewrite_count)
                                              VALUES (?, ?, ?, ?, ?) RETURNING *""",
                                           (mid, provider, kind, path, rewrites)).fetchone()
                        result = "rewritten"
                if row is None:
                    row = conn.execute("""INSERT INTO source_file (machine_id, provider, kind, path)
                                          VALUES (?, ?, ?, ?) RETURNING *""", (mid, provider, kind, path)).fetchone()
                    result = "ingested"
                fid, offset, line_no = row["file_id"], row["ingested_offset"], row["ingested_lines"]
                on_file(fid)
                f.seek(offset)
                data = f.read(max(0, st.st_size - offset))
                end = data.rfind(b"\n") + 1  # a truncated last line waits for the next scan
                pos = 0
                while pos < end:
                    nl = data.index(b"\n", pos)
                    on_line(fid, line_no, offset + pos, data[pos:nl])
                    pos = nl + 1
                    line_no += 1
                new_off = offset + end
                hh, th = _head_hash(f, new_off), _tail_hash(f, new_off)
            if after:
                after(fid)
            now = db.now_iso()
            conn.execute("""UPDATE source_file SET size_bytes = ?, mtime_ns = ?, inode = ?, device = ?, ingested_offset = ?,
                            ingested_lines = ?, head_sha256 = ?, tail_sha256 = ?, status = 'ok', error = NULL,
                            last_scanned_at = ?, last_ingested_at = ?, missing_since = NULL WHERE file_id = ?""",
                         (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev, new_off, line_no, hh, th, now, now, fid))
            if result == "appended" and end == 0:
                result = "unchanged"
            return result
    except Exception as e:  # noqa: BLE001 - recorded on the row and retried next scan
        if conn.in_transaction:  # joined an outer transaction: let the caller decide
            raise
        record_error(conn, mid, provider, kind, path, e)
        return "error"


def ingest_whole(conn, mid, provider, kind, path, on_content, on_missing="mark"):
    """Whole-file kinds: when the content hash changes, delete the row (cascade) and ingest again.

    on_content(file_id, data: bytes) inserts the derived rows.
    on_missing: 'mark' keeps rows as archive (status missing); 'delete' drops them (live state).
    """
    try:
        with db.write(conn):
            row = _row(conn, mid, path)
            try:
                st = os.stat(path)
                with open(path, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                if row is not None:
                    if on_missing == "delete":
                        conn.execute("DELETE FROM source_file WHERE file_id = ?", (row["file_id"],))
                    else:
                        mark_missing(conn, row["file_id"])
                return "missing"
            sha = hashlib.sha256(data).hexdigest()
            if row is not None and row["status"] == "ok" and row["content_sha256"] == sha:
                conn.execute("""UPDATE source_file SET last_scanned_at = ?, size_bytes = ?, mtime_ns = ?, inode = ?
                                WHERE file_id = ?""", (db.now_iso(), st.st_size, st.st_mtime_ns, st.st_ino, row["file_id"]))
                return "unchanged"
            rewrites = 0
            if row is not None:
                rewrites = row["rewrite_count"] + (1 if row["content_sha256"] else 0)
                conn.execute("DELETE FROM source_file WHERE file_id = ?", (row["file_id"],))
            now = db.now_iso()
            fid = conn.execute("""INSERT INTO source_file (machine_id, provider, kind, path, size_bytes, mtime_ns, inode, device,
                                  content_sha256, ingested_offset, rewrite_count, status, last_scanned_at, last_ingested_at)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', ?, ?) RETURNING file_id""",
                               (mid, provider, kind, path, st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev, sha,
                                st.st_size, rewrites, now, now)).fetchone()[0]
            keep = on_content(fid, data)
            if keep is False:  # the handler decided the file is not worth keeping (e.g. a dead process lock)
                conn.execute("DELETE FROM source_file WHERE file_id = ?", (fid,))
                return "skipped"
            return "rewritten" if row is not None else "ingested"
    except Exception as e:  # noqa: BLE001
        if conn.in_transaction:
            raise
        record_error(conn, mid, provider, kind, path, e)
        return "error"


def mark_unseen_missing(conn, mid, provider, kinds, seen_paths, delete_kinds=()):
    """§8.3 step 7: rows of these kinds not seen on disk in this sweep become 'missing'."""
    q = ",".join("?" * len(kinds))
    rows = conn.execute(f"""SELECT file_id, path, kind FROM source_file WHERE machine_id = ? AND provider = ?
                            AND kind IN ({q}) AND status <> 'missing'""", (mid, provider, *kinds)).fetchall()
    n = 0
    for r in rows:
        if r["path"] in seen_paths or os.path.exists(r["path"]):
            continue
        with db.write(conn):
            if r["kind"] in delete_kinds:
                conn.execute("DELETE FROM source_file WHERE file_id = ?", (r["file_id"],))
            else:
                mark_missing(conn, r["file_id"])
        n += 1
    return n
