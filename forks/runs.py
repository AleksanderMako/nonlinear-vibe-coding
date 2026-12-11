"""Run lifecycle and reconciliation (design §7.5).

1. insert: run row 'starting' (inside the caller's transaction, together with its prompt,
   and for a fork the session/anchor/fork rows); the partial unique index
   run_one_active_per_session turns "already running" into an IntegrityError -> RunConflict.
2. spawn: stdout/stderr go to files under <app data>/runs/ (survive an app crash, no SIGPIPE);
   pid and process start time recorded; status 'running'.
3. while running: the stream-json init event fills reported_*.
4. on exit: exit code/signal, result_* from the result event, output tails, transcript end
   offset; 'succeeded' / 'failed' / 'killed'; then the transcript is ingested.
5. reconcile (every poll, in every instance): runs of dead owners are adopted ('orphaned')
   while their child lives and become 'lost' once it is gone.
6. shutdown (Service.stop: window closed, SIGTERM, Ctrl-C): terminate_all() stops every run this
   instance owns, SIGTERM then SIGKILL to the child's process group (claude and its MCP servers),
   and records them as 'killed'. Only a SIGKILL of the app itself leaves a child running; it is a
   `claude -p` that ends by itself when the reply is done, and the next instance adopts its row.
"""
import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
import uuid

from . import config, db, instance as inst, providers

TAIL_BYTES = 1024 * 1024
ACTIVE = ("starting", "running", "orphaned")


class RunConflict(Exception):
    """A run is already in progress for this session."""


def _tail(path, n=TAIL_BYTES):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def _size(path):
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def preset_argv(conn, preset, provider):
    """The argv a permission preset adds for a provider (docs/features/provider-interface.md rule 4)."""
    v = db.one(conn, "SELECT argv_json FROM permission_preset_args WHERE preset_key = ? AND provider = ?", preset, provider)
    if v is None:
        raise ValueError("unknown permission preset")
    return json.loads(v)


def directory_id(conn, path):
    from .ingest import files
    mid = files.machine_id(conn)
    conn.execute("INSERT INTO directory (machine_id, path, exists_on_disk) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                 (mid, path, int(os.path.isdir(path))))
    return db.one(conn, "SELECT directory_id FROM directory WHERE machine_id = ? AND path = ?", mid, path)


def insert_run(conn, *, session_id, prompt_id, target, mode, model, preset, argv, cwd, owner_instance_id,
               transcript_path=None, stdin_format=None, stdin_payload_stored=None, shell_command=None,
               status="starting", output_format=None, provider=None):
    """Insert a run row inside the caller's BEGIN IMMEDIATE; raises RunConflict when one is active."""
    if not provider:
        raise ValueError("insert_run needs the provider key")
    run_uuid = str(uuid.uuid4())
    rd = config.runs_dir()
    os.makedirs(rd, exist_ok=True)
    out_p = os.path.join(rd, run_uuid + ".out") if status == "starting" else None
    err_p = os.path.join(rd, run_uuid + ".err") if status == "starting" else None
    try:
        run_id = conn.execute("""INSERT INTO run (run_uuid, provider, session_id, prompt_id, launch_target, mode, model_requested,
                    permission_preset, executable, argv_json, shell_command, cwd_directory_id, stdin_format, stdin_payload,
                    output_format, owner_instance_id, status, stdout_path, stderr_path, transcript_start_offset, ended_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING run_id""",
                              (run_uuid, provider, session_id, prompt_id, target, mode, model, preset, argv[0],
                               json.dumps(argv), shell_command, directory_id(conn, cwd), stdin_format, stdin_payload_stored,
                               output_format if status == "starting" else None,
                               owner_instance_id, status, out_p, err_p, _size(transcript_path),
                               db.now_iso() if status == "launch_failed" else None)).fetchone()[0]
    except sqlite3.IntegrityError as e:
        if "run_one_active_per_session" in str(e) or "run.session_id" in str(e):
            raise RunConflict("a run is already in progress for this session") from e
        raise
    return run_id


class RunManager:
    """Spawns and watches runs owned by this app instance; reconciles everybody else's."""

    def __init__(self, instance_id, on_finished=None):
        self.instance_id = instance_id
        self.watchers = {}
        self.lock = threading.Lock()
        self.on_finished = on_finished

    # -------------------------------------------------------------- spawn
    def spawn(self, run_id, stdin_payload=None):
        with self.lock:
            self.watchers[run_id] = None  # reconcile() leaves runs with a (pending) watcher alone
        conn = db.connect()
        try:
            r = conn.execute("""SELECT r.*, d.path AS cwd FROM run r LEFT JOIN directory d ON d.directory_id = r.cwd_directory_id
                                WHERE r.run_id = ?""", (run_id,)).fetchone()
            argv = json.loads(r["argv_json"])
            env = providers.get(r["provider"]).child_env(argv[0])
            try:
                with open(r["stdout_path"], "wb") as out, open(r["stderr_path"], "wb") as err:
                    proc = subprocess.Popen(argv, cwd=r["cwd"], env=env,
                                            stdin=subprocess.PIPE if stdin_payload else subprocess.DEVNULL,
                                            stdout=out, stderr=err, start_new_session=True)
            except OSError as e:
                with db.write(conn):
                    conn.execute("""UPDATE run SET status = 'failed', ended_at = ?, stderr = ? WHERE run_id = ?""",
                                 (db.now_iso(), f"could not start {argv[0]}: {e}", run_id))
                with self.lock:
                    self.watchers.pop(run_id, None)
                return None
            with db.write(conn):
                conn.execute("""UPDATE run SET pid = ?, proc_started_at = ?, status = 'running'
                                WHERE run_id = ? AND status = 'starting'""",
                             (proc.pid, inst.proc_started_iso(proc.pid) or db.now_iso(), run_id))
        finally:
            conn.close()

        def watch():
            if stdin_payload:
                try:
                    proc.stdin.write(stdin_payload.encode())
                    proc.stdin.close()
                except OSError:
                    pass
            rc = proc.wait()
            self.finish(run_id, rc)

        t = threading.Thread(target=watch, name=f"run-{run_id}", daemon=True)
        with self.lock:
            self.watchers[run_id] = t
        t.start()
        return proc.pid

    # -------------------------------------------------------------- finish
    def finish(self, run_id, returncode=None, lost=False):
        conn = db.connect()
        try:
            r = conn.execute("SELECT * FROM run WHERE run_id = ?", (run_id,)).fetchone()
            provider = providers.get(r["provider"])
            tpath = provider.session_file_path(conn, r["session_id"])
            fields = provider.parse_output(r["stdout_path"]) if r["stdout_path"] else {}
            result_text = fields.pop("result_text", None)
            if lost:
                status, exit_code, sig = "lost", None, None
            elif returncode is not None and returncode < 0:
                status, exit_code, sig = "killed", None, -returncode
            else:
                status, exit_code, sig = ("succeeded" if returncode == 0 else "failed"), returncode, None
            stderr = _tail(r["stderr_path"]) if r["stderr_path"] else None
            if status in ("failed", "killed", "lost") and not (stderr or "").strip() and result_text and fields.get("result_is_error"):
                stderr = result_text
            end_off = max(_size(tpath), r["transcript_start_offset"] or 0)
            cols = {"status": status, "ended_at": db.now_iso(), "exit_code": exit_code, "signal": sig,
                    "stdout": _tail(r["stdout_path"]) if r["stdout_path"] else None, "stderr": stderr,
                    "transcript_end_offset": end_off}
            for k in ("reported_native_session_id", "reported_model", "reported_cli_version", "result_status",
                      "result_is_error", "result_cost_usd", "result_duration_ms", "result_duration_api_ms", "result_num_turns"):
                if k in fields:
                    cols[k] = fields[k]
            sets = ", ".join(f"{k} = ?" for k in cols)
            with db.write(conn):
                conn.execute(f"UPDATE run SET {sets} WHERE run_id = ? AND status IN ('starting', 'running', 'orphaned')",
                             [*cols.values(), run_id])
            if tpath and os.path.exists(tpath):
                try:
                    provider.ingest_session_file(conn, tpath)
                except Exception:  # noqa: BLE001 - the scheduler retries
                    pass
        finally:
            conn.close()
            with self.lock:
                self.watchers.pop(run_id, None)
        if self.on_finished:
            self.on_finished(run_id)

    # -------------------------------------------------------------- shutdown
    def terminate_all(self, grace_s=3.0):
        """Stop the runs this instance owns (app shutdown); returns their run ids.

        The children were started in their own session (start_new_session), so the app's own
        death does not reach them: SIGTERM their process group, SIGKILL whatever is still there
        after grace_s, then record 'killed' (the watcher threads may not get to it at exit).
        """
        conn = db.connect()
        try:
            rows = conn.execute("""SELECT run_id, pid, proc_started_at FROM run
                                   WHERE owner_instance_id = ? AND status IN ('starting', 'running', 'orphaned')""",
                                (self.instance_id,)).fetchall()
        finally:
            conn.close()
        alive = [r for r in rows if inst.process_alive(r["pid"], r["proc_started_at"])]
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for r in alive:
                try:
                    os.killpg(r["pid"], sig)  # pid == pgid: the child leads its own session
                except ProcessLookupError:
                    pass
            deadline = time.time() + grace_s
            while alive and time.time() < deadline:
                time.sleep(0.05)
                alive = [r for r in alive if inst.process_alive(r["pid"], r["proc_started_at"])]
            if not alive:
                break
        for r in rows:
            self.finish(r["run_id"], returncode=-int(signal.SIGTERM))  # no-op for a run a watcher already closed
        return [r["run_id"] for r in rows]

    # -------------------------------------------------------------- while running
    def fill_reported(self, conn):
        """stream-json init event -> reported_* for runs still running."""
        for r in conn.execute("""SELECT run_id, provider, stdout_path FROM run WHERE status IN ('running', 'orphaned')
                                 AND reported_native_session_id IS NULL AND stdout_path IS NOT NULL""").fetchall():
            f = providers.get(r["provider"]).parse_output(r["stdout_path"], max_bytes=256 * 1024)
            if f.get("reported_native_session_id"):
                with db.write(conn):
                    conn.execute("""UPDATE run SET reported_native_session_id = ?, reported_model = ?, reported_cli_version = ?
                                    WHERE run_id = ?""", (f["reported_native_session_id"], f.get("reported_model"),
                                                          f.get("reported_cli_version"), r["run_id"]))

    # -------------------------------------------------------------- reconciliation
    def reconcile(self, conn):
        """Returns the run ids that changed state."""
        changed = []
        rows = conn.execute("SELECT * FROM run WHERE status IN ('starting', 'running', 'orphaned')").fetchall()
        for r in rows:
            with self.lock:
                if r["run_id"] in self.watchers:
                    continue
            child_alive = inst.process_alive(r["pid"], r["proc_started_at"])
            if r["owner_instance_id"] == self.instance_id:
                # Adopted by us (or our spawn never got a watcher): poll the child.
                if not child_alive and (r["pid"] or self._stale_start(r)):
                    self.finish(r["run_id"], lost=True)
                    changed.append(r["run_id"])
                continue
            owner = conn.execute("SELECT * FROM app_instance WHERE instance_id = ?", (r["owner_instance_id"],)).fetchone()
            if not inst.instance_dead(owner):
                continue
            if child_alive:
                with db.write(conn):
                    cur = conn.execute("""UPDATE run SET status = 'orphaned', owner_instance_id = ?
                                          WHERE run_id = ? AND owner_instance_id IS ? AND status IN ('starting', 'running', 'orphaned')""",
                                       (self.instance_id, r["run_id"], r["owner_instance_id"]))
                if cur.rowcount:
                    changed.append(r["run_id"])
            else:
                with db.write(conn):
                    claimed = conn.execute("""UPDATE run SET owner_instance_id = ? WHERE run_id = ? AND owner_instance_id IS ?
                                              AND status IN ('starting', 'running', 'orphaned')""",
                                           (self.instance_id, r["run_id"], r["owner_instance_id"])).rowcount
                if claimed:
                    self.finish(r["run_id"], lost=True)
                    changed.append(r["run_id"])
        return changed

    @staticmethod
    def _stale_start(r, after_s=120):
        t = db.iso_to_epoch(r["started_at"]) or 0
        return db.iso_to_epoch(db.now_iso()) - t > after_s

    def active_session_ids(self, conn):
        return [row[0] for row in conn.execute("SELECT DISTINCT session_id FROM run WHERE status IN ('starting', 'running', 'orphaned')")]
