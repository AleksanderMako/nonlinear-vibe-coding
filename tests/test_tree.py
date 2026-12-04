"""GET /api/tree (docs/features/tree-view.md): one fork family, every node once, siblings by effective time."""
import json
import threading
import time
import urllib.error
import urllib.request

from conftest import A, B, C, D, E
from test_last_interacted import add_view, append_line, fork_none

FIELDS = {"id", "parent_id", "title", "last_interacted_at", "effective_last_interacted_at", "last_model", "selection",
          "last_message_preview", "message_count", "running", "last_run_status", "cut_line", "usage", "lean", "merges"}


def check_family(t, sessions):
    nodes = t["nodes"]
    ids = [n["id"] for n in nodes]
    assert len(ids) == len(set(ids)), "every node exactly once"
    assert nodes[0]["id"] == t["root_id"] and nodes[0]["parent_id"] is None
    by = {n["id"]: n for n in nodes}
    for n in nodes:
        assert FIELDS <= set(n)
        if n["parent_id"] is not None:
            assert n["parent_id"] in by
            assert n["id"] in by[n["parent_id"]]["children"]
        # children ordered by effective_last_interacted_at, newest first
        eff = [by[c]["effective_last_interacted_at"] or 0 for c in n["children"]]
        assert eff == sorted(eff, reverse=True)
    # parent ids agree with /api/sessions, and the family is complete
    listed = {s["id"]: s for s in sessions}
    for n in nodes:
        if n["id"] in listed:
            assert ((listed[n["id"]]["fork"] or {}).get("source")) == n["parent_id"]
    fam = {s["id"] for s in sessions if s["rootSessionId"] == t["root_id"]}
    assert fam <= set(ids)
    # depth-first: every node comes after its parent
    pos = {i: k for k, i in enumerate(ids)}
    assert all(pos[n["parent_id"]] < pos[n["id"]] for n in nodes if n["parent_id"])


def test_tree_family(scanned, env):
    from forks import repo
    gc = fork_none(scanned, env, C, 8, "r-3333", "grandchild")      # depth 2 under C
    sessions = repo.list_sessions(scanned)
    t_root = repo.tree(scanned, A)
    t_fork = repo.tree(scanned, gc)
    assert t_root["root_id"] == t_fork["root_id"] == A
    assert t_root["nodes"] == t_fork["nodes"]
    assert {n["id"] for n in t_root["nodes"]} == {A, B, C, D, gc}
    check_family(t_root, sessions)
    by = {n["id"]: n for n in t_root["nodes"]}
    assert by[gc]["parent_id"] == C and by[gc]["depth"] == 2 and by[gc]["cut_line"] == 8
    assert by[C]["selection"] and by[A]["selection"] is None
    assert by[C]["last_message_preview"] == "Quokkas smile." and by[C]["last_model"]
    assert by[A]["message_count"] > 0 and by[A]["running"] is False
    # a view does not move a sibling; a new prompt does
    from forks.providers.claude_code import ingest
    order_before = repo.tree(scanned, A)["nodes"][0]["children"]
    add_view(scanned, D, "2026-11-25T10:00:00.000Z", "thread")
    assert repo.tree(scanned, A)["nodes"][0]["children"] == order_before
    append_line(env.path(D), D, "d-p2", "2026-11-25T10:00:00.000Z", parent="r-4444", text="which file again?")
    ingest.full_scan(scanned)
    order = repo.tree(scanned, A)["nodes"][0]["children"]
    assert order[0] == D
    append_line(env.path(gc), gc, "gc-p1", "2026-11-26T10:00:00.000Z", parent="r-3333", text="grandchild prompt")
    ingest.full_scan(scanned)
    order = repo.tree(scanned, D)["nodes"][0]["children"]
    assert order[0] == C   # inherited from its child
    # a session outside the family is not included; a lone root is its own family
    assert [n["id"] for n in repo.tree(scanned, E)["nodes"]] in ([E], [])


def test_http_tree(env, monkeypatch):
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(p):
        try:
            with urllib.request.urlopen(base + p) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        server.SERVICE.scheduler.first_sweep_done.wait(30)
        deadline = time.time() + 30
        while time.time() < deadline and server.SERVICE.scheduler.sweeps < 1:
            time.sleep(0.1)
        st, sessions = get("/api/sessions")
        assert sessions[0]["usage"]["context_tokens"] == 1110 and sessions[0]["usage"]["context_pct"] == 0
        st, t1 = get("/api/tree?id=" + A)
        assert st == 200 and t1["root_id"] == A and t1["nodes"][0]["usage"]["context_window"] == 1_000_000
        st, t2 = get("/api/tree?id=" + C)
        assert st == 200 and t2["root_id"] == A and t2["nodes"] == t1["nodes"]
        check_family(t1, sessions)
        assert {n["id"] for n in t1["nodes"]} == {s["id"] for s in sessions if s["rootSessionId"] == A}
        assert get("/api/tree")[0] == 400
        st, hits = get("/api/search?q=zebra&family=" + C)      # the tree's find box: scoped to the family
        assert st == 200 and hits and {h["session_id"] for h in hits} == {A}
        assert get("/api/search?q=zebra&family=nope")[0] == 400
        assert get("/api/tree?id=nope")[0] == 404
        assert get("/api/tree?id=99999999-9999-4999-8999-999999999999")[0] == 404
    finally:
        httpd.shutdown()
        server.SERVICE.stop()
