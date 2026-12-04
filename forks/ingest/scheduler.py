"""Scan loop (design §11.2): a full sweep every 60 s, and every 2 s a live tail of sessions with an
active or recently launched run (or open in a Claude Code process) plus run reconciliation."""
import threading
import time
import traceback

from .. import commits, db, detect
from ..providers.claude_code import ingest as cc_ingest

FULL_SWEEP_S = 60
FAST_POLL_S = 2
BACKUP_CHECK_S = 3600


class Scheduler:
    def __init__(self, runs_mgr, on_first_sweep=None):
        self.runs = runs_mgr
        self.on_first_sweep = on_first_sweep
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.threads = []
        self.sweeps = 0
        self.last_error = None
        self.first_sweep_done = threading.Event()

    def start(self):
        for name, fn in (("sweep", self._sweep_loop), ("tail", self._fast_loop)):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        self._stop.set()
        self._wake.set()

    def request_sweep(self):
        self._wake.set()

    # -------------------------------------------------------------- full sweep
    def sweep_once(self, conn, scan_commits=False):
        """One full sweep. The periodic loop also runs the commit scan (docs/features/commit-link.md: each repo at
        most every commit_scan_interval_s); a manual rescan (POST /api/ingest) only drains the hook queue."""
        stats = cc_ingest.full_scan(conn)
        found = detect.detect_forks(conn)
        stats["detected_forks"] = len(found)
        stats["commits"] = commits.sweep(conn, scan=scan_commits)
        db.set_setting(conn, "last_scan", dict(stats, at=db.now_iso()))
        self.sweeps += 1
        return stats

    def _sweep_loop(self):
        conn = db.connect()
        last_backup_check = 0
        try:
            while not self._stop.is_set():
                try:
                    self.sweep_once(conn, scan_commits=True)
                    if not self.first_sweep_done.is_set():
                        self.first_sweep_done.set()
                        if self.on_first_sweep:
                            self.on_first_sweep(conn)
                    if time.time() - last_backup_check > BACKUP_CHECK_S:
                        last_backup_check = time.time()
                        if db.backup_due():
                            db.backup(conn)
                except Exception as e:  # noqa: BLE001 - keep scanning; surfaced in /api/health
                    self.last_error = f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}"
                    self.first_sweep_done.set()
                self._wake.wait(FULL_SWEEP_S)
                self._wake.clear()
        finally:
            db.close(conn)

    # -------------------------------------------------------------- live tail + reconciliation
    def tail_targets(self, conn):
        return [r[0] for r in conn.execute("""
            SELECT session_id FROM run WHERE status IN ('starting', 'running', 'orphaned')
            UNION SELECT session_id FROM run WHERE status = 'launched' AND started_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-30 minutes')
            UNION SELECT session_id FROM run WHERE ended_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 minutes')
            UNION SELECT p.session_id FROM cc_process p JOIN session s ON s.session_id = p.session_id""")]

    def fast_once(self, conn):
        self.runs.reconcile(conn)
        self.runs.fill_reported(conn)
        return cc_ingest.tail_sessions(conn, self.tail_targets(conn))

    def _fast_loop(self):
        conn = db.connect()
        try:
            while not self._stop.wait(FAST_POLL_S):
                try:
                    self.fast_once(conn)
                except Exception as e:  # noqa: BLE001
                    self.last_error = f"{type(e).__name__}: {e}"
        finally:
            conn.close()
