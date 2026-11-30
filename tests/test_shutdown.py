"""A clean stop of the app kills the runs it spawned (forks/runs.py step 6)."""
import json
import os
import signal
import time

import psutil

from conftest import D


def test_stop_kills_own_runs(env, monkeypatch):
    from forks import actions, db
    from forks.providers.claude_code import ingest
    from forks.service import Service
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "30")
    svc = Service("pytest").start(threads=False)
    conn = db.connect()
    try:
        ingest.full_scan(conn)
        run_id = actions.ask(conn, svc.runs, {"id": D, "question": "slow one"}, "thread_follow_up")["run_id"]
        for _ in range(100):  # spawned: pid recorded
            r = conn.execute("SELECT pid, status FROM run WHERE run_id = ?", (run_id,)).fetchone()
            if r["pid"]:
                break
            time.sleep(0.05)
        pid = r["pid"]
        assert pid and r["status"] == "running" and psutil.pid_exists(pid)
        assert os.getpgid(pid) == pid   # its own process group: the app's death alone would not reach it
        t0 = time.time()
        svc.stop()
        assert time.time() - t0 < 5
        for _ in range(40):
            if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("the child outlived the stop")
        for _ in range(40):  # the watcher thread or terminate_all records the end
            r = conn.execute("SELECT status, signal, exit_code, ended_at FROM run WHERE run_id = ?", (run_id,)).fetchone()
            if r["status"] == "killed":
                break
            time.sleep(0.05)
        assert r["status"] == "killed" and r["signal"] == int(signal.SIGTERM) and r["ended_at"]
        assert conn.execute("SELECT stopped_at FROM app_instance WHERE instance_id = ?", (svc.instance.instance_id,)).fetchone()[0]
        assert conn.execute("SELECT count(*) FROM run WHERE status IN ('starting', 'running', 'orphaned')").fetchone()[0] == 0
        assert svc.runs.terminate_all() == []   # idempotent
    finally:
        conn.close()
