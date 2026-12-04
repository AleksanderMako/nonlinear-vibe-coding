"""app_instance registration and heartbeat (design §7.4)."""
import os
import threading
import uuid

import psutil

from . import config, db
from .ingest import files

HEARTBEAT_S = 10
DEAD_AFTER_S = 30


def proc_started_iso(pid):
    try:
        return db.now_iso(psutil.Process(pid).create_time())
    except (psutil.Error, ValueError, OverflowError):
        return None


def process_alive(pid, started_iso):
    """pid is alive and is the same process (start time within 1 s), guarding against pid reuse."""
    if not pid:
        return False
    try:
        created = psutil.Process(pid).create_time()
        if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return False
    except (psutil.Error, ValueError, OverflowError):
        return False
    if not started_iso:
        return True
    t = db.iso_to_epoch(started_iso)
    return t is None or abs(created - t) < 1.0


def instance_dead(row, now=None):
    """Owner is dead: heartbeat older than 30 s and its pid gone (or reused)."""
    if row is None:
        return True
    if row["stopped_at"]:
        return True
    hb = db.iso_to_epoch(row["heartbeat_at"]) or 0
    now = now if now is not None else db.iso_to_epoch(db.now_iso())
    return now - hb > DEAD_AFTER_S and not process_alive(row["pid"], row["proc_started_at"])


def port_file():
    """<app data>/port: the port of the running app, for the git hooks (docs/features/commit-link.md)."""
    return os.path.join(config.app_home(), "port")


def write_port_file(port):
    if not port:
        return
    try:
        os.makedirs(config.app_home(), exist_ok=True)
        tmp = port_file() + f".tmp-{os.getpid()}"
        with open(tmp, "w") as f:
            f.write(f"{int(port)}\n")
        os.replace(tmp, port_file())
    except OSError:
        pass


def remove_port_file(port):
    """On a clean stop: only when the file still names this instance's port (a newer instance may own it)."""
    if not port:
        return
    try:
        with open(port_file()) as f:
            if f.read().strip() == str(int(port)):
                os.remove(port_file())
    except (OSError, ValueError):
        pass


class Instance:
    def __init__(self, entrypoint, port=None):
        self.instance_id = str(uuid.uuid4())
        self.entrypoint = entrypoint
        self.port = port
        self._stop = threading.Event()
        self._thread = None

    def register(self, conn):
        mid = files.machine_id(conn)
        with db.write(conn):
            conn.execute("""INSERT INTO app_instance (instance_id, machine_id, pid, proc_started_at, entrypoint, port)
                            VALUES (?, ?, ?, ?, ?, ?)""",
                         (self.instance_id, mid, os.getpid(), proc_started_iso(os.getpid()) or db.now_iso(),
                          self.entrypoint, self.port))
        return self.instance_id

    def set_port(self, conn, port):
        self.port = port
        with db.write(conn):
            conn.execute("UPDATE app_instance SET port = ? WHERE instance_id = ?", (port, self.instance_id))
        write_port_file(port)

    def beat(self, conn):
        with db.write(conn):
            conn.execute("UPDATE app_instance SET heartbeat_at = ? WHERE instance_id = ?", (db.now_iso(), self.instance_id))

    def start_heartbeat(self):
        def loop():
            conn = db.connect()
            try:
                while not self._stop.wait(HEARTBEAT_S):
                    try:
                        self.beat(conn)
                    except Exception:  # noqa: BLE001 - a busy database must not kill the heartbeat
                        pass
            finally:
                conn.close()
        self._thread = threading.Thread(target=loop, name="heartbeat", daemon=True)
        self._thread.start()

    def stop(self, conn):
        self._stop.set()
        remove_port_file(self.port)
        try:
            with db.write(conn):
                conn.execute("UPDATE app_instance SET stopped_at = ?, heartbeat_at = ? WHERE instance_id = ?",
                             (db.now_iso(), db.now_iso(), self.instance_id))
        except Exception:  # noqa: BLE001
            pass
