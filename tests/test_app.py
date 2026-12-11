"""Legacy import, fork/cut/prefix logic, queries, runs and reconciliation, backup and recovery."""
import json
import os
import subprocess
import time

import pytest

from conftest import A, B, C, D, E, wait_runs


def one(c, sql, *a):
    r = c.execute(sql, a).fetchone()
    return r[0] if r else None


# ------------------------------------------------------------------ legacy import
def test_legacy_import(scanned, env):
    c = scanned
    assert not (env.legacy / "forks.json").exists()
    assert (env.legacy / "forks.json.migrated").exists() and (env.legacy / "prompts").is_dir()
    f = c.execute("SELECT * FROM fork WHERE session_id = ?", (C,)).fetchone()
    assert (f["parent_session_id"], f["cut_native_id"], f["cut_seq"], f["cut_role"], f["inherited_until_seq"], f["created_by"]) == \
        (A, "b1", 6, "assistant", 7, "app")  # non-empty parent lines 0..6
    p = c.execute("SELECT * FROM app_prompt WHERE session_id = ?", (C,)).fetchone()
    assert p["kind"] == "fork_opening" and p["is_reconstructed"] == 0 and "quokka" in p["composed_text"]
    p = c.execute("SELECT * FROM app_prompt WHERE session_id = ?", (D,)).fetchone()
    assert p["is_reconstructed"] == 1
    assert one(c, "SELECT permission_preset FROM session_pref WHERE session_id = ?", D) == "edits"
    assert one(c, "SELECT permission_preset FROM session_pref WHERE session_id = ?", C) == "settings"
    # root without a transcript: placeholder session + new_session prompt
    assert one(c, "SELECT kind FROM app_prompt WHERE session_id = ?", E) == "new_session"
    assert one(c, "SELECT file_id FROM session WHERE session_id = ?", E) is None
    assert one(c, "SELECT count(*) FROM run") == 0
    # guard: a second import does nothing
    from forks import legacy
    assert legacy.import_legacy(c)["state"] == "already_done"


def test_inherited_until_seq_counts_nonempty_lines(scanned):
    # fixture A has no blank lines, so 0..6 -> 7 lines; check the computation against transcript_line
    n = one(scanned, """SELECT count(*) FROM transcript_line l JOIN session s ON s.file_id = l.file_id
                        WHERE s.session_id = ? AND l.line_no <= 6 AND l.byte_length > 0""", A)
    assert n == 7


def test_detected_fork(scanned):
    f = scanned.execute("SELECT * FROM fork WHERE session_id = ?", (B,)).fetchone()
    assert f["created_by"] == "detected" and f["parent_session_id"] == A and f["cut_native_id"] == "b1"
    assert f["inherited_until_seq"] == 7
    # never overwrites app rows
    assert one(scanned, "SELECT created_by FROM fork WHERE session_id = ?", C) == "app"


# ------------------------------------------------------------------ queries
def test_session_list(scanned):
    from forks import repo
    lst = {s["id"]: s for s in repo.list_sessions(scanned)}
    assert set(lst) == {A, B, C, D}
    assert lst[A]["title"] == "Zebra protocol question" and lst[A]["titleSource"] == "ai" and lst[A]["depth"] == 0
    assert lst[C]["depth"] == 1 and lst[C]["title"].startswith("↳ ") and lst[C]["fork"]["question"] == "about quokka?"
    assert lst[C]["ownMessageCount"] == 2 and lst[C]["messageCount"] == 5  # a response counts once
    assert lst[A]["fork"] is None
    assert lst[D]["fork"]["perm"] == "edits" and lst[C]["fork"]["perm"] == ""


def test_transcript_and_chips(scanned):
    from forks import repo
    v = repo.session_view(scanned, A)
    lines = [m["line"] for m in v["messages"]]
    assert 9 not in lines and 12 not in lines and 13 not in lines
    roles = {m["line"]: m["role"] for m in v["messages"]}
    assert roles[1] == "user" and roles[5] == "tool" and roles[6] == "assistant"
    u1 = next(m for m in v["messages"] if m["line"] == 1)
    assert "secret" not in json.dumps(u1)
    a3 = next(m for m in v["messages"] if m["line"] == 4)
    assert a3["blocks"] == [{"type": "tool_use", "name": "Bash", "summary": "command: ls"}]
    assert next(m for m in v["messages"] if m["line"] == 5)["blocks"][0]["text"] == "file.txt"
    chips = [(f["id"], f["line"], f["n"]) for f in v["forks"]]
    assert chips == [(C, 6, 1), (D, 6, 2)]   # two threads on one message: 1 and 2
    assert v["meta"]["title"] == "Zebra protocol question" and v["meta"]["gitBranch"] == "main"


def test_thread_view_after_cut(scanned):
    from forks import repo
    t = repo.thread_view(scanned, C)
    assert [m["line"] for m in t["messages"]] == [7, 8]
    assert t["fork"]["selection"] == "quokka" and t["fork"]["offset"] == 17
    assert [c["id"] for c in t["crumbs"]] == [A, C]
    with pytest.raises(LookupError):
        repo.thread_view(scanned, "99999999-9999-4999-8999-999999999999")


def test_search_once_not_per_copy(scanned):
    from forks import repo
    hits = repo.search(scanned, "zebra")
    assert len([h for h in hits if h["kind"] == "prompt"]) == 1 and hits[0]["session_id"] == A
    assert repo.search(scanned, "boilerplate") == []
    assert repo.search(scanned, 'quok* "') or True  # odd input never raises
    assert [h["session_id"] for h in repo.search(scanned, "aardvark")] == [B, B][:len(repo.search(scanned, "aardvark"))]


def test_search_family(scanned):
    """family= keeps the hits of one fork family: asked from a fork, the root's hit is still found."""
    from forks import repo
    assert {h["session_id"] for h in repo.search(scanned, "zebra", family=C)} == {A}
    assert repo.search(scanned, "zebra", family=A) == repo.search(scanned, "zebra", family=B)
    assert repo.search(scanned, "zebra", family="99999999-9999-4999-8999-999999999999") == []
    assert repo.search(scanned, "aardvark", family=B) == repo.search(scanned, "aardvark")


def test_usage(scanned, env):
    """Context size = tokens of the last main-thread reply; totals are the session's own replies."""
    import json
    from forks import db, repo
    from forks.providers.claude_code import ingest, models as cc_models
    lst = {s["id"]: s for s in repo.list_sessions(scanned)}
    u = lst[A]["usage"]
    # tests/bin/claude is a script without a model table, so the window comes from the built-in snapshot
    assert u["context_tokens"] == 10 + 1000 + 100 and u["context_window"] == 1_000_000 and u["context_pct"] == 0
    assert u["context_window_source"] == "Claude Code 2.1.326 (built-in table)"
    assert u["context_model"] == "claude-haiku-5-5" and u["compactions"] == 0 and u["responses"] == 3
    assert u["output_tokens"] == 907 and u["reported_cost_usd"] == 0.5 and u["context_at"]
    c = lst[C]["usage"]
    assert c["responses"] == 1 and c["output_tokens"] == 9        # the copied prefix is not its own usage
    assert c["context_tokens"] == 1110 and c["reported_cost_usd"] is None
    assert repo.usage(scanned, A) == u and repo.usage(scanned, "99999999-9999-4999-8999-999999999999") is None
    assert repo.session_view(scanned, A)["usage"] == u and repo.thread_view(scanned, C)["usage"] == c
    assert {n["id"]: n["usage"] for n in repo.tree(scanned, A)["nodes"]}[C] == c
    # the window: the 'context_windows' setting first, then Claude Code's table, then the setting's default
    db.set_setting(scanned, "context_windows", {"claude-haiku-5-5": 2220, "default": 1000})
    assert repo.usage(scanned, A)["context_pct"] == 50 and repo.usage(scanned, A)["context_window_source"] == "setting"
    db.set_setting(scanned, "context_windows", {"haiku": 1110})
    assert repo.usage(scanned, A)["context_pct"] == 100
    db.set_setting(scanned, "context_windows", {"default": 1000})
    assert repo.usage(scanned, A)["context_window"] == 1_000_000        # known to Claude Code: the default does not apply
    assert repo.context_window("mystery-model", {"default": 1000}, cc_models.SNAPSHOT) == (1000, "setting (default)")
    assert repo.context_window("mystery-model", None, cc_models.SNAPSHOT) == (200_000, "default")
    db.set_setting(scanned, "context_windows", {"default": "nonsense"})
    assert repo.usage(scanned, A)["context_window"] == 1_000_000
    db.set_setting(scanned, "context_windows", None)
    # a compaction boundary is counted; a failed reply does not set the context size
    with open(env.path(A), "a") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cb-1", "parentUuid": "a2",
                            "timestamp": "2026-11-01T11:00:00.000Z", "sessionId": A, "content": "Conversation compacted",
                            "compactMetadata": {"trigger": "auto", "preTokens": 150000, "postTokens": 9000}}) + "\n")
        f.write(json.dumps({"type": "assistant", "uuid": "a9", "parentUuid": "cb-1", "timestamp": "2026-11-01T11:00:05.000Z",
                            "sessionId": A, "message": {"id": "msg_err", "role": "assistant", "model": "claude-haiku-5-5",
                            "content": [{"type": "text", "text": "API Error"}], "usage": {"input_tokens": 0, "output_tokens": 0}},
                            "isApiErrorMessage": True}) + "\n")
    ingest.full_scan(scanned)
    u2 = repo.usage(scanned, A)
    assert u2["compactions"] == 1 and u2["context_tokens"] == 1110


def test_costs_and_health(scanned):
    from forks import repo
    c = repo.costs(scanned, A)
    assert c["cumulative_cost_usd"] == 0.5 and c["inherited_cost_usd"] == 0
    assert sum(m["output_tokens"] for m in c["by_model"]) == 907 + 5  # main transcript + subagent
    h = repo.health(scanned)
    assert h["ok"] and h["orphan_anchors"] == [] and h["orphan_forks"] == [] and h["dangling_parents"] == 0


# ------------------------------------------------------------------ fork / prefix
def test_copy_prefix_is_byte_exact(env, tmp_path):
    from forks.providers.claude_code import fork
    src = env.path(A)
    r = fork.copy_prefix(src, 4, "99999999-0000-4000-8000-000000000000", dest_dir=str(tmp_path))
    assert r["inherited_until_seq"] == 5 and r["dropped_call_ids"] == ["toolu_1"] and r["cut_type"] == "assistant"
    with open(src, "rb") as f:
        parent = f.read().split(b"\n")
    with open(r["path"], "rb") as f:
        child = f.read().split(b"\n")
    for i in range(4):  # identical except the sessionId value; U+2028 inside line 3 survived
        assert child[i] == parent[i].replace(A.encode(), b"99999999-0000-4000-8000-000000000000")
    assert " ".encode() in child[3]
    last = json.loads(child[4])
    assert last["message"]["content"] == [] and last["sessionId"] == "99999999-0000-4000-8000-000000000000"
    with pytest.raises(ValueError):
        fork.copy_prefix(src, 99, "x", dest_dir=str(tmp_path))


# ------------------------------------------------------------------ runs
def test_fork_run_lifecycle(svc, scanned, env):
    from forks import actions, repo
    with pytest.raises(actions.Conflict):
        actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "wrong", "question": "q", "selection": "x"})
    res = actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "quokka", "offset": 17,
                                           "question": "Why quokka?", "model": "haiku", "perm": "edits"})
    assert res["launched"] == "inline"
    fid = res["id"]
    wait_runs(svc)
    r = scanned.execute("SELECT * FROM run WHERE session_id = ?", (fid,)).fetchone()
    assert r["status"] == "succeeded" and r["exit_code"] == 0 and r["result_cost_usd"] == 0.0012
    assert r["reported_native_session_id"] == fid and r["reported_cli_version"] == "9.9.9-fake"
    argv = json.loads(r["argv_json"])
    assert argv[1:4] == ["-p", "--resume", fid] and "stream-json" in argv and argv[7:11] == ["--model", "haiku", "--permission-mode", "acceptEdits"]
    entries = [e["role"] for e in repo.runs_for(scanned, run_id=r["run_id"])[0]["entries"]]
    assert entries == ["human", "assistant"]
    t = repo.thread_view(scanned, fid)
    assert [m["role"] for m in t["messages"]] == ["user", "assistant"] and not t["running"] and t["error"] is None
    f = scanned.execute("SELECT * FROM fork WHERE session_id = ?", (fid,)).fetchone()
    assert f["inherited_until_seq"] == 7 and f["cut_native_id"] == "b1" and f["created_by"] == "app"
    chips = [(x["id"], x["n"]) for x in repo.session_view(scanned, A)["forks"]]
    assert chips[-1] == (fid, 3)


def test_one_run_at_a_time(svc, scanned, monkeypatch):
    from forks import actions
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "1.5")
    actions.ask(scanned, svc.runs, {"id": C, "question": "slow one"}, "thread_follow_up")
    with pytest.raises(actions.Conflict):
        actions.ask(scanned, svc.runs, {"id": C, "question": "second"}, "thread_follow_up")
    wait_runs(svc)
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    actions.ask(scanned, svc.runs, {"id": C, "question": "third"}, "thread_follow_up")
    wait_runs(svc)
    assert [r[0] for r in scanned.execute("SELECT status FROM run WHERE session_id = ? ORDER BY run_id", (C,))] == \
        ["succeeded", "succeeded"]
    assert one(scanned, "SELECT model FROM session_pref WHERE session_id = ?", C) is None


def test_failed_run_reports_error(svc, scanned, monkeypatch):
    from forks import actions, repo
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "3")
    actions.ask(scanned, svc.runs, {"id": A, "question": "fail please"}, "continue")
    wait_runs(svc)
    act = repo.activity(scanned, A)
    assert act["lastRunStatus"] == "failed" and "fake failure" in act["error"]


def test_new_session_and_images(svc, scanned, env, tmp_path):
    import base64
    from forks import actions, repo
    from forks.providers.claude_code import ingest
    work = tmp_path / "work"
    work.mkdir()
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    res = actions.new_session(scanned, svc.runs, {"cwd": str(work), "prompt": "hello new", "model": "haiku",
                                                  "images": [{"media_type": "image/png", "data": png}]})
    wait_runs(svc)
    ingest.tail_sessions(scanned, [res["id"]])
    r = scanned.execute("SELECT * FROM run WHERE session_id = ?", (res["id"],)).fetchone()
    assert r["mode"] == "new" and r["stdin_format"] == "stream-json" and "$attachment" in r["stdin_payload"]
    assert "--session-id" in json.loads(r["argv_json"])
    assert one(scanned, "SELECT count(*) FROM prompt_attachment pa JOIN app_prompt p USING (prompt_id) WHERE p.session_id = ?",
               res["id"]) == 1
    lst = {s["id"]: s for s in repo.list_sessions(scanned)}
    assert lst[res["id"]]["origin"] == "app_new" and lst[res["id"]]["fork"]["root"] is True
    with pytest.raises(ValueError):
        actions.new_session(scanned, svc.runs, {"cwd": str(work), "prompt": "x", "images": [{"media_type": "text/html", "data": "x"}]})


def test_terminal_launch_records_run(svc, scanned, monkeypatch):
    from forks import actions
    from forks.providers.claude_code import runner
    seen = []
    monkeypatch.setattr(runner, "launch_terminal", lambda cmd: seen.append(cmd) or "terminal")
    monkeypatch.setattr(runner, "launch_warp", lambda sid, cwd, cmd: seen.append(cmd) or None)
    out = actions.open_in_terminal(scanned, svc.runs, {"id": C, "launch": "terminal"})
    assert out["launched"] == "terminal" and f"--resume {C}" in out["command"]
    out = actions.open_in_terminal(scanned, svc.runs, {"id": C, "launch": "warp"})
    assert out["launched"] is None
    assert [r[0] for r in scanned.execute("SELECT status FROM run WHERE session_id = ? ORDER BY run_id", (C,))] == \
        ["launched", "launch_failed"]


def test_reconciliation_orphan_then_lost(svc, scanned):
    """A run whose owner instance is dead: adopted while the child lives, then 'lost'."""
    from forks import db, instance
    from forks.ingest import files
    child = subprocess.Popen(["sleep", "30"])
    try:
        dead_owner = "dead0000-0000-4000-8000-000000000000"
        with db.write(scanned):
            scanned.execute("""INSERT INTO app_instance (instance_id, machine_id, pid, proc_started_at, entrypoint, heartbeat_at)
                               VALUES (?, ?, 999999, '2026-01-01T00:00:00.000Z', 'test', '2026-01-01T00:00:00.000Z')""",
                            (dead_owner, files.machine_id(scanned)))
            scanned.execute("""INSERT INTO run (run_uuid, provider, session_id, launch_target, mode, permission_preset, argv_json,
                               owner_instance_id, pid, proc_started_at, status, transcript_start_offset)
                               VALUES ('r-orphan', 'claude_code', ?, 'inline', 'resume', 'settings', '["claude"]', ?, ?, ?, 'running', 0)""",
                            (D, dead_owner, child.pid, instance.proc_started_iso(child.pid)))
        svc.runs.reconcile(scanned)
        r = scanned.execute("SELECT status, owner_instance_id FROM run WHERE run_uuid = 'r-orphan'").fetchone()
        assert tuple(r) == ("orphaned", svc.instance.instance_id)
        from forks import actions
        with pytest.raises(actions.Conflict):  # still blocks while the child lives
            actions.ask(scanned, svc.runs, {"id": D, "question": "x"}, "thread_follow_up")
    finally:
        child.kill()
        child.wait()
    svc.runs.reconcile(scanned)
    r = scanned.execute("SELECT status, exit_code, ended_at FROM run WHERE run_uuid = 'r-orphan'").fetchone()
    assert r["status"] == "lost" and r["exit_code"] is None and r["ended_at"]
    from forks import actions
    actions.ask(scanned, svc.runs, {"id": D, "question": "accepted again"}, "thread_follow_up")


def test_live_owner_is_left_alone(svc, scanned):
    from forks import db
    from forks.ingest import files
    import uuid
    other = str(uuid.uuid4())
    with db.write(scanned):
        scanned.execute("""INSERT INTO app_instance (instance_id, machine_id, pid, proc_started_at, entrypoint)
                           VALUES (?, ?, ?, ?, 'test')""", (other, files.machine_id(scanned), os.getpid(),
                                                            db.now_iso(__import__("psutil").Process().create_time())))
        scanned.execute("""INSERT INTO run (run_uuid, provider, session_id, launch_target, mode, permission_preset, argv_json,
                           owner_instance_id, status) VALUES ('r-live', 'claude_code', ?, 'inline', 'resume', 'settings',
                           '["claude"]', ?, 'starting')""", (D, other))
    svc.runs.reconcile(scanned)
    assert one(scanned, "SELECT status FROM run WHERE run_uuid = 'r-live'") == "starting"


# ------------------------------------------------------------------ backup / recovery
def test_backup_and_recovery_from_backup(env, scanned):
    from forks import config, db, service
    info = db.backup(scanned)
    assert os.path.exists(info["backup"]) and os.path.exists(info["export"])
    scanned.close()
    path = config.db_path()
    for s in ("-wal", "-shm"):
        if os.path.exists(path + s):
            os.remove(path + s)
    with open(path, "wb") as f:
        f.write(b"this is not a database" * 100)
    res = service.prepare_database()
    assert res["recovery"]["state"] == "backup" and res["recovery"]["moved_to"].startswith(path + ".corrupt-")
    c = db.connect()
    assert one(c, "SELECT count(*) FROM fork WHERE created_by = 'app'") == 2
    assert one(c, "SELECT count(*) FROM anchor") == 2


def test_recovery_from_export_when_no_backup(env, scanned):
    from forks import config, db, repo, service
    from forks.instance import Instance
    from forks.providers.claude_code import ingest
    instance_id = Instance("pytest").register(scanned)
    log = {"instance_id": instance_id}
    hit = repo.search(scanned, "zebra", family=A, log=log)[0]
    repo.search_pick(scanned, hit["search_id"], hit["session_id"], hit["uuid"], 1)
    assert repo.search(scanned, "unicorn", log=log) == []
    history_sql = "SELECT * FROM search_event ORDER BY search_id"
    history = scanned.execute(history_sql).fetchall()
    assert len(history) == 2
    db.backup(scanned)
    scanned.close()
    for f in os.listdir(config.backups_dir()):
        os.remove(os.path.join(config.backups_dir(), f))
    os.remove(config.db_path())
    res = service.prepare_database()
    assert res["recovery"]["state"] == "fresh" and res["export_restore"]["rows"]["fork"] == 3  # 2 app + 1 detected
    c = db.connect()
    assert c.execute(history_sql).fetchall() == history
    ingest.full_scan(c)
    chips = [(f["id"], f["n"]) for f in repo.session_view(c, A)["forks"]]
    assert chips == [(C, 1), (D, 2)]
    from forks import legacy
    assert legacy.import_legacy(c)["state"] == "already_done"


def test_recovery_from_legacy_when_nothing_else(env, scanned):
    from forks import config, db, legacy, service
    from forks.providers.claude_code import ingest
    scanned.close()
    os.remove(config.db_path())
    res = service.prepare_database()
    assert res["recovery"]["state"] == "fresh" and res["export_restore"]["export"] is None
    c = db.connect()
    ingest.full_scan(c)
    out = legacy.import_legacy(c)
    assert out["state"] == "imported" and out["source"].endswith("forks.json.migrated")
    assert one(c, "SELECT count(*) FROM fork WHERE created_by = 'app'") == 2


def test_backup_keeps_seven(env, scanned, monkeypatch):
    from forks import config, db
    os.makedirs(config.backups_dir(), exist_ok=True)
    for d in range(1, 10):
        open(os.path.join(config.backups_dir(), f"forks-202601{d:02d}.db"), "w").close()
    db.backup(scanned)
    assert len([f for f in os.listdir(config.backups_dir()) if f.endswith(".db")]) == 7


# ------------------------------------------------------------------ HTTP
def test_http_endpoints(env, monkeypatch):
    import threading
    import urllib.request
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        server.SERVICE.scheduler.first_sweep_done.wait(30)
        deadline = time.time() + 30
        while time.time() < deadline and server.SERVICE.scheduler.sweeps < 1:
            time.sleep(0.1)

        def get(p):
            try:
                with urllib.request.urlopen(base + p) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        def post(p, body):
            req = urllib.request.Request(base + p, json.dumps(body).encode(), {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        st, sessions = get("/api/sessions")
        assert st == 200 and {s["id"] for s in sessions} >= {A, B, C, D}
        st, s = get("/api/session?path=" + env.path(A))
        assert st == 200 and [(f["id"], f["n"]) for f in s["forks"]] == [(C, 1), (D, 2)]
        assert get("/api/session?path=/etc/passwd")[0] == 400
        st, t = get("/api/thread?id=" + C)
        assert st == 200 and len(t["messages"]) == 2
        assert get("/api/thread?id=99999999-9999-4999-8999-999999999999")[0] == 404
        st, h = get("/api/health")
        assert st == 200 and h["ok"] and h["fts"]["search_fts"] == "ok"
        st, hits = get("/api/search?q=zebra")
        assert st == 200 and hits[0]["session_id"] == A and hits[0]["search_id"]
        st, old = get("/api/search?q=zebra&sort=oldest&kinds=prompt,reply&family=" + C + "&log=0")
        assert st == 200 and all(h["kind"] in ("prompt", "reply") for h in old) and "search_id" not in old[0]
        assert get("/api/search?q=zebra&sort=sideways")[0] == 400
        assert post("/api/search/pick", {"search_id": hits[0]["search_id"], "session_id": A, "uuid": hits[0]["uuid"], "rank": 1}) == (200, {"ok": True})
        assert post("/api/search/pick", {"session_id": A})[0] == 400
        assert post("/api/fork", {"path": env.path(A), "line": 6, "uuid": "nope", "question": "x"})[0] == 409
        assert post("/api/thread/ask", {"id": C, "question": "x", "perm": "nonsense"})[0] == 400
        st, out = post("/api/thread/ask", {"id": C, "question": "hi"})
        assert st == 200 and out["run_id"]
        wait_runs(server.SERVICE)
        st, runs = get(f"/api/runs?session_id={C}")
        assert runs[0]["status"] == "succeeded"
        st, r = post("/api/ingest", {})
        assert st == 200 and r["stats"]["transcript_unchanged"] >= 4
        st, r = post("/api/backup", {})
        assert st == 200 and os.path.exists(r["backup"])
        assert post("/api/settings", {"default_model": "haiku"})[0] == 200
        assert get("/api/settings")[1]["default_model"] == "haiku"
        assert post("/api/settings", {"bogus": 1})[0] == 400
    finally:
        httpd.shutdown()
        server.SERVICE.stop()


def test_detection_sibling_copies_attach_to_the_original(scanned):
    """Three undetected copies of A's prefix must all attach to A, not to each other."""
    from forks import db, detect
    with db.write(scanned):
        scanned.execute("UPDATE app_prompt SET anchor_id = NULL, is_reconstructed = 1")
        scanned.execute("DELETE FROM fork")
    found = dict(detect.detect_forks(scanned))
    assert found == {B: A, C: A, D: A}


# ---- docs/features/search-recall.md
def test_search_stems_and_falls_back_to_some_words(scanned):
    from forks import repo
    assert 3 in {h["line"] for h in repo.search(scanned, "stripes")}       # porter: stripes ~ striped
    hits = repo.search(scanned, "zebra unicorn")                        # no message has both words
    assert hits and all(h["all"] == 0 for h in hits) and {h["line"] for h in hits} >= {1, 3}
    both = repo.search(scanned, "zebra protocol")
    assert both[0]["all"] == 1 and all(h["all"] == 1 for h in both if "zebra" in h["snippet"].lower() and "protocol" in h["snippet"].lower())
    assert repo.search(scanned, "unicorn") == []
    # a reply counts the words of its prompt: "hello" is only in the question, "striped" only in the answer
    hit = next(h for h in repo.search(scanned, "hello striped") if h["kind"] == "reply")
    assert hit["line"] == 3 and hit["matched"] == 2 and hit["words"] == 2 and hit["all"] == 1
    assert repo.search(scanned, "the zebra")[0]["matched"] == 1 and repo.search(scanned, "the zebra")[0]["words"] == 1   # stop word dropped
    assert repo.search(scanned, "the") and repo.search(scanned, "the")[0]["words"] == 1                                  # unless nothing else


def test_search_sort_kinds_and_asked(scanned):
    from forks import repo
    oldest = repo.search(scanned, "zebra", sort="oldest", kinds=["prompt", "reply"])
    newest = repo.search(scanned, "zebra", sort="newest", kinds=["prompt", "reply"])
    assert [(h["session_id"], h["line"]) for h in newest] == [(h["session_id"], h["line"]) for h in reversed(oldest)]
    assert all(h["kind"] in ("prompt", "reply") for h in oldest) and all(h["ts"] for h in oldest)
    assert repo.search(scanned, "pondering", kinds=["prompt", "reply"]) == []       # thinking filtered out
    assert repo.search(scanned, "pondering")[0]["kind"] == "thinking"
    reply = next(h for h in repo.search(scanned, "striped") if h["kind"] == "reply")
    assert reply["asked"] == "Hello what is the zebra protocol?" and reply["asked_line"] == 1   # tags stripped
    assert reply["project"] and reply["title"]
    fork_reply = repo.search(scanned, "Quokkas smile")[0]
    assert fork_reply["asked"] == "about quokka?"                                   # fork preamble stripped
    with pytest.raises(ValueError):
        repo.search(scanned, "zebra", sort="sideways")


def test_search_is_logged_and_pick_recorded(scanned):
    from forks import repo
    hits = repo.search(scanned, "zebra", family=A, log={"instance_id": None})
    sid = hits[0]["search_id"]
    row = scanned.execute("SELECT * FROM search_event WHERE search_id = ?", (sid,)).fetchone()
    assert row["query"] == "zebra" and row["family"] == A and row["sort"] == "rank" and row["hit_count"] == len(hits)
    assert row["kinds"] == "prompt,reply,thinking,tool_output" and row["picked_at"] is None
    assert repo.search_pick(scanned, sid, hits[0]["session_id"], hits[0]["uuid"], 1) == {"ok": True}
    row = scanned.execute("SELECT * FROM search_event WHERE search_id = ?", (sid,)).fetchone()
    assert row["picked_session_id"] == hits[0]["session_id"] and row["picked_rank"] == 1 and row["picked_at"]
    assert repo.search_pick(scanned, 999999, A, None, 1) == {"ok": False}
    assert "search_id" not in repo.search(scanned, "zebra")[0]                    # not logged without log=
    assert "search_event" in [r[0] for r in scanned.execute("SELECT name FROM v_app_tables")]


@pytest.mark.parametrize("query", ["unicorn", "zebra unicorn pegasus", "", "*"])
def test_zero_hit_search_logged_once(scanned, query):
    from forks import repo
    assert repo.search(scanned, query, family=A, sort="oldest", kinds=["reply"]) == []
    assert repo.search(scanned, query, family=A, sort="oldest", kinds=["reply"], log={}) == []
    rows = scanned.execute("SELECT query, family, sort, kinds, hit_count, picked_at FROM search_event")
    assert [tuple(row) for row in rows] == [(query, A, "oldest", "reply", 0, None)]
