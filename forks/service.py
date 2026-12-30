"""App startup and shutdown (design §11.4, §7.3).

1. recovery check (quick_check; damaged file moved aside; newest healthy backup copied in),
2. migrations (yoyo), 3. restore the newest JSON export when the database had to be rebuilt
from nothing, 4. instance registration + heartbeat, 5. legacy import (once), first use of
the inbox (once), 6. scheduler: full scan, fork detection, backup when due. Shutdown (window
closed, SIGTERM, Ctrl-C) goes through Service.stop: scheduler stopped, this instance's runs
terminated (runs.terminate_all), instance row marked stopped. Nothing of the app outlives a clean stop.
"""
import atexit
import os
import threading

from . import config, db, inbox, legacy, migrate, providers, runs
from .ingest import files
from .ingest.scheduler import Scheduler
from .instance import Instance


def prepare_database():
    """Recovery + migrations + export restore. Safe to call from several processes at once.

    When the database has to be rebuilt from nothing, the new file is built under a
    temporary name (migrations + the newest *usable* export) and only then moved into
    place, so a crash halfway leaves no half-empty database that a later start would
    take for a healthy one. Without a usable export the legacy files are imported later
    by Service.start / `forks ingest` (guarded by legacy_import_done).
    """
    config.ensure_dirs()
    with db.startup_lock():
        rec = db.recover_if_needed()
        restored = None
        path = config.db_path()
        if rec["state"] == "fresh":
            tmp = path + ".rebuild"
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(tmp + suffix):
                    os.remove(tmp + suffix)
            applied = migrate.migrate(tmp)
            conn = db.connect(tmp)
            try:
                if db.newest_export():
                    providers.load(conn)  # restored session rows reference their provider
                restored = db.restore_newest_usable_export(conn, files.machine_id(conn))
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
            for suffix in ("-wal", "-shm"):
                if os.path.exists(tmp + suffix):
                    os.remove(tmp + suffix)
            os.replace(tmp, path)
        else:
            applied = migrate.migrate()
        if rec["state"] != "ok":
            conn = db.connect()
            try:
                db.set_setting(conn, "last_recovery", dict(rec, at=db.now_iso(), migrations=applied, export_restore=restored))
            finally:
                conn.close()
        conn = db.connect()   # docs/features/provider-interface.md rules 3 and 4: load and install the providers
        try:
            loaded = providers.load(conn)
        finally:
            conn.close()
    return {"recovery": rec, "migrations": applied, "export_restore": restored, "providers": loaded}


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
            self.startup["providers"] = providers.load(conn)
            self.instance = Instance(self.entrypoint, self.port)
            self.instance.register(conn)
            self.runs = runs.RunManager(self.instance.instance_id)
            self.startup["legacy"] = legacy.import_legacy(conn)
            inbox.start(conn)   # docs/features/review-fixes.md section 7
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
        """Clean shutdown: stop the scan threads, kill this instance's runs, mark the instance stopped."""
        if self._stopped.is_set():
            return
        self._stopped.set()
        if self.scheduler:
            self.scheduler.stop()
        if self.runs:
            try:
                self.runs.terminate_all()
            except Exception:  # noqa: BLE001 - shutdown must go on
                pass
        if self.instance:
            conn = db.connect()
            try:
                self.instance.stop(conn)
            finally:
                db.close(conn)
