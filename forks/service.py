"""App startup and shutdown (design §11.4, §7.3).

1. recovery check (quick_check; damaged file moved aside; newest healthy backup copied in),
2. migrations (yoyo), 3. restore the newest JSON export when the database had to be rebuilt
from nothing, 4. instance registration + heartbeat, 5. legacy import (once), 6. scheduler:
full scan, fork detection, backup when due.
"""
import atexit
import threading

from . import config, db, legacy, migrate, runs
from .ingest import files
from .ingest.scheduler import Scheduler
from .instance import Instance


def prepare_database():
    """Recovery + migrations + export restore. Safe to call from several processes at once."""
    config.ensure_dirs()
    with db.startup_lock():
        rec = db.recover_if_needed()
        applied = migrate.migrate()
        restored = None
        if rec["state"] == "fresh":  # nothing usable on disk: the newest export, else the legacy files (later)
            exp = db.newest_export()
            if exp:
                conn = db.connect()
                try:
                    restored = {"export": exp, "rows": db.restore_app_data(conn, exp, files.machine_id(conn))}
                finally:
                    conn.close()
        if rec["state"] != "ok" or restored:
            conn = db.connect()
            try:
                db.set_setting(conn, "last_recovery", dict(rec, at=db.now_iso(), migrations=applied, export_restore=restored))
            finally:
                conn.close()
    return {"recovery": rec, "migrations": applied, "export_restore": restored}


class Service:
    """One running copy of the app (window, --browser or server.py)."""

    def __init__(self, entrypoint, port=None):
        self.entrypoint = entrypoint
        self.port = port
        self.instance = None
        self.runs = None
        self.scheduler = None
        self.startup = None
        self._stopped = threading.Event()

    def start(self, threads=True):
        self.startup = prepare_database()
        conn = db.connect()
        try:
            self.instance = Instance(self.entrypoint, self.port)
            self.instance.register(conn)
            self.runs = runs.RunManager(self.instance.instance_id)
            self.startup["legacy"] = legacy.import_legacy(conn)
        finally:
            conn.close()
        self.scheduler = Scheduler(self.runs)
        if threads:
            self.instance.start_heartbeat()
            self.scheduler.start()
            atexit.register(self.stop)
        return self

    def set_port(self, port):
        self.port = port
        with db.connection() as conn:
            self.instance.set_port(conn, port)

    def stop(self):
        if self._stopped.is_set():
            return
        self._stopped.set()
        if self.scheduler:
            self.scheduler.stop()
        if self.instance:
            conn = db.connect()
            try:
                self.instance.stop(conn)
            finally:
                db.close(conn)
