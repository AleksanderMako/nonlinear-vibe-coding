"""Regression tests for the findings of docs/data-model/05-test-report.md."""
import json
import os
import signal
import subprocess
import sys
import time

from conftest import A, C, REPO, wait_runs


def one(c, sql, *a):
    r = c.execute(sql, a).fetchone()
    return r[0] if r else None


def _new_thread_after_legacy(conn, env, question):
    """A thread created through the app after the legacy import (launch 'none': no run)."""
    from forks import actions
    return actions.fork(conn, None, {"path": env.path(A), "line": 11, "uuid": "c1", "selection": "Llamas",
                                     "question": question, "launch": "none"})["id"]


# ------------------------------------------------------------------ M1
def test_recovery_skips_unreadable_newest_export(env, scanned):
    from forks import config, db, service
    from forks.providers.claude_code import ingest
    late = _new_thread_after_legacy(scanned, env, "created after the legacy import")
    info = db.backup(scanned)                       # writes export/app-<today>.json (valid)
    scanned.close()
    os.rename(info["export"], os.path.join(config.export_dir(), "app-20200101.json"))   # the older, valid one
    with open(os.path.join(config.export_dir(), "app-29991231.json"), "w") as f:      # the newest, unreadable
        f.write("{not json")
    for f in os.listdir(config.backups_dir()):
        os.remove(os.path.join(config.backups_dir(), f))
    path = config.db_path()
    for s in ("-wal", "-shm"):
        if os.path.exists(path + s):
            os.remove(path + s)
    with open(path, "w") as f:
        f.write("garbage")
    res = service.prepare_database()                # must not raise
    r = res["export_restore"]
    assert res["recovery"]["state"] == "fresh" and r["export"].endswith("app-20200101.json")
    assert [s["export"].rsplit("/", 1)[1] for s in r["skipped"]] == ["app-29991231.json"]
    c = db.connect()
    assert one(c, "SELECT count(*) FROM fork WHERE session_id = ?", late) == 1
    assert one(c, "SELECT question FROM app_prompt WHERE session_id = ?", late) == "created after the legacy import"
    ingest.full_scan(c)
    from forks import legacy, repo
    assert legacy.import_legacy(c)["state"] == "already_done"   # the export, not the legacy file, won
    assert late in [f["id"] for f in repo.session_view(c, A)["forks"]]
    assert json.loads(one(c, "SELECT value_json FROM app_setting WHERE key = 'last_recovery'"))["export_restore"]["skipped"]


def test_recovery_with_only_unreadable_exports_falls_back_to_legacy(env, scanned):
    from forks import config, db, legacy, service
    from forks.providers.claude_code import ingest
    scanned.close()
    for f in os.listdir(config.backups_dir()) if os.path.isdir(config.backups_dir()) else []:
        os.remove(os.path.join(config.backups_dir(), f))
    os.makedirs(config.export_dir(), exist_ok=True)
    with open(os.path.join(config.export_dir(), "app-29991231.json"), "w") as f:
        f.write('{"format": "something else"}')
    os.remove(config.db_path())
    res = service.prepare_database()
    assert res["export_restore"]["export"] is None and len(res["export_restore"]["skipped"]) == 1
    c = db.connect()
    ingest.full_scan(c)
    assert legacy.import_legacy(c)["state"] == "imported"


def test_cli_migrate_survives_unreadable_export(env, scanned):
    from forks import config
    scanned.close()
    os.makedirs(config.export_dir(), exist_ok=True)
    with open(os.path.join(config.export_dir(), "app-29991231.json"), "w") as f:
        f.write("{not json")
    os.remove(config.db_path())
    r = subprocess.run([sys.executable, "-m", "forks", "migrate"], cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["recovery"]["state"] == "fresh"
    assert "skipping unusable export" in r.stderr


def test_interrupted_rebuild_leaves_no_database(env, scanned, monkeypatch):
    """A crash while rebuilding must not leave a half-built database that the next start takes as healthy."""
    from forks import config, db, service
    db.backup(scanned)
    scanned.close()
    for f in os.listdir(config.backups_dir()):
        os.remove(os.path.join(config.backups_dir(), f))
    os.remove(config.db_path())
    monkeypatch.setattr(db, "restore_newest_usable_export", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        service.prepare_database()
    except KeyboardInterrupt:
        pass
    assert not os.path.exists(config.db_path())
    monkeypatch.undo()


# ------------------------------------------------------------------ m1
def test_terminal_command_sets_config_dir_for_claude(svc, scanned, env, monkeypatch):
    from forks import actions
    from forks.providers.claude_code import runner
    monkeypatch.setattr(runner, "launch_terminal", lambda cmd: "terminal")
    out = actions.open_in_terminal(scanned, svc.runs, {"id": C, "launch": "terminal"})
    cd, rest = out["command"].split(" && ", 1)
    assert cd.startswith("cd ") and rest.startswith("CLAUDE_CONFIG_DIR=") and " claude --resume " in rest
    res = actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "x",
                                           "question": "q", "launch": "none"})
    assert res["command"].split(" && ", 1)[1].startswith("CLAUDE_CONFIG_DIR=")


# ------------------------------------------------------------------ m2
def test_unclosed_system_reminder_never_leaks(conn, env):
    from forks import repo
    from forks.providers.claude_code import ingest
    with open(env.path(A), "a") as f:
        f.write(json.dumps({"type": "assistant", "uuid": "leak1", "parentUuid": "c1", "timestamp": "2026-11-02T00:00:00.000Z",
                            "sessionId": A, "message": {"id": "msg_leak", "model": "m", "role": "assistant",
                                                        "content": [{"type": "text", "text": "visible part <system-reminder>\n<task-notification>hiddenword"}]}}) + "\n")
    ingest.full_scan(conn)
    assert repo.search(conn, "system-reminder") == [] and repo.search(conn, "hiddenword") == []
    assert repo.search(conn, "visible")[0]["uuid"] == "leak1"
    text = json.dumps(repo.session_view(conn, A)["messages"])
    assert "system-reminder" not in text and "hiddenword" not in text and "visible part" in text


def test_reminder_backfill_on_old_rows(conn):
    from forks import db
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    with db.write(conn):  # as an older ingester would have stored it
        conn.execute("UPDATE search_doc SET body = body || ' <system-reminder>oldleak' WHERE kind = 'reply'")
    assert one(conn, "SELECT count(*) FROM search_doc WHERE body LIKE '%<system-reminder>%'") > 0
    ingest.full_scan(conn)
    assert one(conn, "SELECT count(*) FROM search_doc WHERE body LIKE '%<system-reminder>%'") == 0
    assert db.fts_integrity(conn, "search_fts") == "ok"


# ------------------------------------------------------------------ m3
def test_slash_command_session_is_listed_and_searchable(conn, env):
    from forks import repo
    from forks.providers.claude_code import ingest
    sid = "66666666-6666-4666-8666-666666666666"
    lines = [
        {"type": "user", "uuid": "k1", "parentUuid": None, "timestamp": "2026-11-05T00:00:00.000Z", "sessionId": sid,
         "cwd": env.cwd, "message": {"role": "user", "content": "<command-message>review</command-message>\n"
                                     "<command-name>/review</command-name>\n<command-args>PR 42 please check numbatword</command-args>"}},
        {"type": "assistant", "uuid": "k2", "parentUuid": "k1", "timestamp": "2026-11-05T00:00:01.000Z", "sessionId": sid,
         "message": {"id": "msg_k", "model": "m", "role": "assistant", "content": [{"type": "text", "text": "Reviewed."}]}},
    ]
    with open(env.path(sid), "w") as f:
        f.write("".join(json.dumps(o) + "\n" for o in lines))
    ingest.full_scan(conn)
    lst = {s["id"]: s for s in repo.list_sessions(conn)}
    assert lst[sid]["title"] == "/review PR 42 please check numbatword" and lst[sid]["titleSource"] == "first_prompt"
    assert [h["session_id"] for h in repo.search(conn, "numbatword")] == [sid]


# ------------------------------------------------------------------ m4
def test_app_runs_cost_uses_deltas_of_cumulative_cost(svc, scanned, monkeypatch):
    from forks import actions, repo
    for cost in ("0.001", "0.003"):     # the CLI reports the session's cumulative cost on --resume
        monkeypatch.setenv("FAKE_CLAUDE_COST", cost)
        actions.ask(scanned, svc.runs, {"id": C, "question": "q" + cost}, "thread_follow_up")
        wait_runs(svc)
    assert abs(repo.costs(scanned, C)["app_runs_cost_usd"] - 0.003) < 1e-12


def test_app_runs_cost_against_cost_state_before_first_run(svc, scanned, monkeypatch):
    from forks import actions, repo
    monkeypatch.setenv("FAKE_CLAUDE_COST", "0.7")   # A's transcript already says 0.5 (cost-state line)
    actions.ask(scanned, svc.runs, {"id": A, "question": "q"}, "continue")
    wait_runs(svc)
    assert abs(repo.costs(scanned, A)["app_runs_cost_usd"] - 0.2) < 1e-12


# ------------------------------------------------------------------ m5
def test_app_browser_marks_instance_stopped_on_sigterm(env):
    e = dict(os.environ, BROWSER="true")
    p = subprocess.Popen([sys.executable, "app.py", "--browser"], cwd=REPO, env=e, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    try:
        url = p.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:")
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=20) == 0
    finally:
        if p.poll() is None:
            p.kill()
    from forks import db
    c = db.connect()
    r = c.execute("SELECT stopped_at FROM app_instance WHERE entrypoint = 'app.py --browser'").fetchone()
    assert r["stopped_at"] is not None


# ------------------------------------------------------------------ notes
def test_user_version(conn):
    from forks import migrate
    n = len([f for f in os.listdir(migrate.MIGRATIONS_DIR) if f.endswith(".sql")])
    assert one(conn, "PRAGMA user_version") == n == 11   # = number of the latest migration


def test_index_tool_output_backfills_and_removes(conn):
    from forks import db, repo
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    kinds = lambda: {h["kind"] for h in repo.search(conn, "file.txt")}
    assert "tool_output" not in kinds()
    db.set_setting(conn, "index_tool_output", True)
    st = ingest.Ingester(conn).maintain_search_docs()
    assert st["tool_output_added"] >= 1
    assert "tool_output" in kinds()
    db.set_setting(conn, "index_tool_output", False)
    assert ingest.Ingester(conn).maintain_search_docs()["tool_output_removed"] >= 1
    assert "tool_output" not in kinds()
    assert db.fts_integrity(conn, "search_fts") == "ok"


def test_long_first_prompt_title_is_capped():
    from forks import present
    t = present.short_title("word " * 200)
    assert len(t) == present.TITLE_MAX and t.endswith("…")
    assert present.short_title("short <b>x</b>") == "short x"


def test_default_model_follows_settings(svc, scanned):
    """'Default' passes the settings model (fixture settings.json: haiku); an explicit pick wins."""
    from forks import actions
    actions.ask(scanned, svc.runs, {"id": C, "question": "default model"}, "thread_follow_up")
    wait_runs(svc)
    actions.ask(scanned, svc.runs, {"id": C, "question": "explicit", "model": "sonnet"}, "thread_follow_up")
    wait_runs(svc)
    rows = scanned.execute("SELECT model_requested, argv_json FROM run WHERE session_id = ? ORDER BY run_id", (C,)).fetchall()
    a0, a1 = json.loads(rows[0]["argv_json"]), json.loads(rows[1]["argv_json"])
    assert rows[0]["model_requested"] is None and a0[a0.index("--model") + 1] == "haiku"
    assert rows[1]["model_requested"] == "sonnet" and a1[a1.index("--model") + 1] == "sonnet"
