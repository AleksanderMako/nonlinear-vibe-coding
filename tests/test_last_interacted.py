"""last_interacted_at / effective_last_interacted_at (docs/features/last-interacted-ordering.md)."""
import json
import os
import threading
import time
import urllib.request

from conftest import A, B, C, D, wait_runs


def ep(iso):
    from forks import db
    return db.iso_to_epoch(iso)


def lst(conn):
    from forks import repo
    return {s["id"]: s for s in repo.list_sessions(conn)}


def append_line(path, sid, uuid, ts, parent=None, text="hello from the terminal", role="user"):
    """Append a prompt (role 'user') or a reply (role 'assistant') line to a transcript."""
    content = text if role == "user" else [{"type": "text", "text": text}]
    with open(path, "a") as f:
        f.write(json.dumps({"type": role, "uuid": uuid, "parentUuid": parent, "timestamp": ts, "sessionId": sid,
                            "message": {"role": role, "content": content}}) + "\n")


def fork_none(conn, env, parent, line, uuid, question):
    """A thread created through the app without launching a run: its transcript is only the copied prefix."""
    from forks import actions
    from forks.providers.claude_code import ingest
    fid = actions.fork(conn, None, {"path": env.path(parent), "line": line, "uuid": uuid, "selection": "x",
                                    "question": question, "launch": "none"})["id"]
    ingest.full_scan(conn)
    return fid


def roots(sessions):
    """Root ids in list order (the sidebar's top level)."""
    return [x["id"] for x in (sessions.values() if isinstance(sessions, dict) else sessions)
            if not (x["fork"] or {}).get("source")]


def add_view(conn, sid, iso, kind="main"):
    from forks import db
    with db.write(conn):
        conn.execute("INSERT INTO view_event (session_id, kind, viewed_at) VALUES (?, ?, ?)", (sid, kind, iso))


def check_invariants(sessions):
    by = {s["id"]: s for s in sessions}
    for s in sessions:
        if s["last_interacted_at"] is not None:
            assert s["effective_last_interacted_at"] >= s["last_interacted_at"]
        parent = (s["fork"] or {}).get("source")
        if parent in by and s["effective_last_interacted_at"] is not None:
            assert by[parent]["effective_last_interacted_at"] >= s["effective_last_interacted_at"]
    keys = [(s["effective_last_interacted_at"] is not None, s["effective_last_interacted_at"] or 0, s["mtime"] or 0)
            for s in sessions]
    assert keys == sorted(keys, reverse=True)


# ------------------------------------------------------------------ computation
def test_own_prompts_and_inheritance(scanned):
    """Own = last main-thread prompt, not the reply after it (A: u2 at 10:00:10, c1 at :11 does not
    count; forks: their own question lines); a parent's effective value is the max over its descendants."""
    s = lst(scanned)
    assert s[A]["last_interacted_at"] == ep("2026-11-01T10:00:10.000Z")
    assert s[B]["last_interacted_at"] == ep("2026-11-01T10:00:30.000Z")
    assert s[C]["last_interacted_at"] == s[D]["last_interacted_at"] == ep("2026-11-01T10:00:40.000Z")
    assert s[A]["effective_last_interacted_at"] == ep("2026-11-01T10:00:40.000Z")
    for x in (B, C, D):
        assert s[x]["effective_last_interacted_at"] == s[x]["last_interacted_at"]


def test_replies_do_not_count_prompts_do(scanned, env):
    """A later assistant line leaves the time alone; a later prompt line moves it."""
    from forks.providers.claude_code import ingest
    before = lst(scanned)
    append_line(env.path(B), B, "d2", "2026-11-03T09:00:00.000Z", parent="d1", text="more digging", role="assistant")
    ingest.full_scan(scanned)
    s = lst(scanned)
    assert s[B]["last_interacted_at"] == before[B]["last_interacted_at"]
    assert s[A]["effective_last_interacted_at"] == before[A]["effective_last_interacted_at"]
    assert list(s) == list(before)
    append_line(env.path(B), B, "u4", "2026-11-03T09:01:00.000Z", parent="d2", text="and the burrows?")
    ingest.full_scan(scanned)
    s = lst(scanned)
    assert s[B]["last_interacted_at"] == ep("2026-11-03T09:01:00.000Z")
    assert s[A]["effective_last_interacted_at"] == ep("2026-11-03T09:01:00.000Z")
    assert [x for x in s if (s[x]["fork"] or {}).get("source") == A][0] == B
    check_invariants(list(s.values()))


def test_inherited_prefix_does_not_count(scanned, env):
    fid = fork_none(scanned, env, A, 11, "c1", "only the copied prefix")
    from forks import repo
    i = repo.interaction(scanned, fid)
    assert i["last_prompt_at"] is None and i["last_run_at"] is None and i["last_view_at"] is None
    assert i["last_interacted_at"] is None and i["effective_last_interacted_at"] is None
    s = lst(scanned)
    assert s[fid]["last_interacted_at"] is None
    assert list(s)[-1] == fid  # unknown sorts last
    # one own line in the fork counts, the copied one with the same timestamp did not
    append_line(env.path(fid), fid, "own-1", "2026-11-05T09:00:00.000Z", parent="c1")
    from forks.providers.claude_code import ingest
    ingest.full_scan(scanned)
    assert lst(scanned)[fid]["last_interacted_at"] == ep("2026-11-05T09:00:00.000Z")


def test_view_is_recorded_but_does_not_count(scanned):
    """Opening a session or a thread must not change the order (migration 0004)."""
    from forks import repo
    before = lst(scanned)
    add_view(scanned, B, "2026-11-10T12:00:00.000Z", "thread")
    add_view(scanned, A, "2026-11-10T12:00:01.000Z", "main")
    s = lst(scanned)
    assert repo.interaction(scanned, B)["last_view_at"] == ep("2026-11-10T12:00:00.000Z")
    assert s[B]["last_interacted_at"] == before[B]["last_interacted_at"] == ep("2026-11-01T10:00:30.000Z")
    assert s[A]["last_interacted_at"] == before[A]["last_interacted_at"]
    assert s[A]["effective_last_interacted_at"] == before[A]["effective_last_interacted_at"]
    assert list(s) == list(before)
    children = [x for x in s if (s[x]["fork"] or {}).get("source") == A]
    assert children[0] != B   # still behind C and D
    check_invariants(list(s.values()))


def test_run_start_counts_end_does_not(svc, scanned, monkeypatch):
    from forks import actions, repo
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "0.6")
    before = time.time()
    actions.ask(scanned, svc.runs, {"id": D, "question": "follow-up"}, "thread_follow_up")
    i = repo.interaction(scanned, D)       # the run has started: its started_at counts at once
    started = scanned.execute("SELECT started_at FROM run WHERE session_id = ?", (D,)).fetchone()[0]
    assert i["last_run_at"] == ep(started) and i["last_run_at"] >= before - 1
    assert lst(scanned)[A]["effective_last_interacted_at"] == i["last_interacted_at"]
    assert roots(lst(scanned))[0] == A
    wait_runs(svc)
    i2 = repo.interaction(scanned, D)
    ended = scanned.execute("SELECT ended_at FROM run WHERE session_id = ?", (D,)).fetchone()[0]
    assert ended is not None and i2["last_run_at"] == i["last_run_at"]   # the end of the run is not an interaction


def test_inheritance_two_levels(scanned, env):
    from forks.providers.claude_code import ingest
    other = "66666666-6666-4666-8666-666666666666"   # a second root, touched after everything in A's tree
    append_line(env.path(other), other, "o-1", "2026-11-15T08:00:00.000Z", text="another root session")
    gc = fork_none(scanned, env, C, 8, "r-3333", "grandchild")
    s = lst(scanned)
    assert s[gc]["depth"] == 2 and s[gc]["fork"]["source"] == C
    assert roots(s)[:2] == [other, A]
    append_line(env.path(gc), gc, "gc-1", "2026-11-20T08:00:00.000Z", parent="r-3333")
    ingest.full_scan(scanned)     # an outside append is picked up by a scan, nothing else
    s = lst(scanned)
    t = ep("2026-11-20T08:00:00.000Z")
    assert s[gc]["last_interacted_at"] == t
    assert s[C]["effective_last_interacted_at"] == t and s[C]["last_interacted_at"] < t
    assert s[A]["effective_last_interacted_at"] == t
    assert roots(s)[:2] == [A, other]
    assert [x for x in s if (s[x]["fork"] or {}).get("source") == A][0] == C
    check_invariants(list(s.values()))


def test_ties_break_by_mtime(scanned):
    """C and D have the same effective time; the one with the later mtime comes first."""
    from forks import db
    with db.write(scanned):   # make D's last activity (mtime) later without changing its last message
        scanned.execute("""INSERT INTO entry (file_id, seq, session_id, native_id, native_type, role, timestamp)
                           SELECT file_id, 99, session_id, 'sys-late', 'system', 'system', '2026-11-01T10:00:50.000Z'
                           FROM session WHERE session_id = ?""", (D,))
    s = lst(scanned)
    assert s[C]["effective_last_interacted_at"] == s[D]["effective_last_interacted_at"] == ep("2026-11-01T10:00:40.000Z")
    assert s[D]["mtime"] > s[C]["mtime"]
    order = list(s)
    assert order.index(D) < order.index(C)
    check_invariants(list(s.values()))


# ------------------------------------------------------------------ export / restore
def test_views_survive_export_restore(env, scanned):
    from forks import config, db, service
    from forks.providers.claude_code import ingest
    add_view(scanned, C, "2026-11-12T07:00:00.000Z", "thread")
    add_view(scanned, B, "2026-11-11T07:00:00.000Z", "main")
    order_before = list(lst(scanned))
    info = db.backup(scanned)
    with open(info["export"]) as f:
        doc = json.load(f)
    assert {(r["session_id"], r["kind"]) for r in doc["tables"]["view_event"]} == {(C, "thread"), (B, "main")}
    scanned.close()
    for f in os.listdir(config.backups_dir()):
        os.remove(os.path.join(config.backups_dir(), f))
    os.remove(config.db_path())
    res = service.prepare_database()
    assert res["recovery"]["state"] == "fresh" and res["export_restore"]["rows"]["view_event"] == 2
    c = db.connect()
    try:
        ingest.full_scan(c)
        from forks import repo
        assert repo.interaction(c, C)["last_view_at"] == ep("2026-11-12T07:00:00.000Z")
        assert list(lst(c)) == order_before
    finally:
        c.close()


def test_migration_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 8   # 0009 (commit link) came later
    assert "view_event" in [r[0] for r in conn.execute("SELECT name FROM v_app_tables")]


# ------------------------------------------------------------------ HTTP
def test_http_sort_order_and_view(env, monkeypatch):
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(p, body=None):
        req = urllib.request.Request(base + p, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        server.SERVICE.scheduler.first_sweep_done.wait(30)
        deadline = time.time() + 30
        while time.time() < deadline and server.SERVICE.scheduler.sweeps < 1:
            time.sleep(0.1)
        st, sessions = call("/api/sessions")
        assert st == 200 and all("last_interacted_at" in s and "effective_last_interacted_at" in s for s in sessions)
        check_invariants(sessions)
        assert call("/api/view", {"id": B, "kind": "bogus"})[0] == 400
        assert call("/api/view", {"kind": "main"})[0] == 400          # id missing: bad input, not 404
        assert call("/api/view", {"id": B, "kind": ""})[0] == 400      # empty / null kind is not "main"
        assert call("/api/view", {"id": B, "kind": None})[0] == 400
        assert call("/api/view", {"id": "99999999-9999-4999-8999-999999999999", "kind": "main"})[0] == 404
        order_before = [s["id"] for s in sessions]
        st, v = call("/api/view", {"id": B, "kind": "thread"})
        assert st == 200 and v["ok"] and v["kind"] == "thread" and v["last_view_at"] == v["viewed_at"]
        assert v["last_interacted_at"] == ep("2026-11-01T10:00:30.000Z") < v["viewed_at"]   # the view did not count
        st, sessions = call("/api/sessions")
        check_invariants(sessions)
        assert [s["id"] for s in sessions] == order_before   # opening a thread does not reorder
        assert [i for i in order_before if i in (B, C, D)][0] != B
        from forks import db
        with db.connection() as c:
            last = c.execute("SELECT * FROM view_event ORDER BY view_id DESC LIMIT 1").fetchone()
        assert (last["session_id"], last["kind"], last["instance_id"]) == (B, "thread", server.SERVICE.instance.instance_id)
    finally:
        httpd.shutdown()
        server.SERVICE.stop()
