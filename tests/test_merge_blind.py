"""Blind (black-box) suite for "Merge back", written from docs/features/merge-back.md alone.

The author did not read the implementation: everything here goes through the HTTP API of a
server started in-process (as in tests/test_app.py::test_http_endpoints) with the fake
`claude` of tests/bin. Each test cites the spec item it checks (Acceptance 1-9 or the clause).
"""
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

import pytest

from conftest import A, B

SEL = "Done: one file, quokka."
HEADER = 'Findings merged from the thread "'


class App:
    def __init__(self, env, base, server):
        self.env, self.base, self.server = env, base, server

    def _call(self, req):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"raw": raw.decode("utf-8", "replace")}

    def get(self, p):
        return self._call(urllib.request.Request(self.base + p))

    def post(self, p, body):
        return self._call(urllib.request.Request(self.base + p, json.dumps(body).encode(),
                                                 {"Content-Type": "application/json"}))

    # --- helpers -------------------------------------------------------------------------
    def fork(self, parent=A, selection=SEL, question="What is the quokka?", line=6, uuid="b1", wait=True, **extra):
        body = {"line": line, "uuid": uuid, "selection": selection, "question": question, "model": "haiku"}
        if parent == A:
            body["path"] = self.env.path(A)
        else:
            body["session_id"] = parent
        body.update(extra)
        st, out = self.post("/api/fork", body)
        assert st == 200, (st, out)
        if wait:
            self.wait_thread(out["id"])
        return out["id"]

    def wait_thread(self, sid, cap=30):
        end = time.time() + cap
        while time.time() < end:
            st, t = self.get("/api/thread?id=" + sid)
            if st == 200 and not t["running"]:
                return t
            time.sleep(0.2)
        raise AssertionError("thread still running after %ss: %s" % (cap, sid))

    def wait_session(self, sid, cap=30):
        end = time.time() + cap
        while time.time() < end:
            st, s = self.get("/api/session?id=" + sid)
            if st == 200 and not s["running"]:
                return s
            time.sleep(0.2)
        raise AssertionError("session still running after %ss: %s" % (cap, sid))

    def merges(self, sid):
        st, m = self.get("/api/merges?id=" + sid)
        assert st == 200, (st, m)
        return m

    def session_row(self, sid):
        st, rows = self.get("/api/sessions")
        assert st == 200
        for r in rows:
            if r["id"] == sid:
                return r
        raise AssertionError("no session row for " + sid)

    def tree_node(self, sid, family=A):
        st, t = self.get("/api/tree?id=" + family)
        assert st == 200, (st, t)
        for n in t["nodes"]:
            if n["id"] == sid:
                return n
        raise AssertionError("no tree node for " + sid)


def last_text(messages, role):
    for m in reversed(messages):
        if m["role"] == role:
            return "\n\n".join(b["text"] for b in m["blocks"] if b["type"] == "text")
    return None


def last_user_text(app, sid):
    s = app.wait_session(sid)
    return last_text(s["messages"], "user")


def block(title, text, selection=None):
    head = HEADER + title + '"'
    if selection:
        head += ' (started from the passage: "%s")' % selection
    return head + ":\n\n" + text + "\n\n---"


@pytest.fixture
def app(env, monkeypatch):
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
        yield App(env, base, server)
    finally:
        # let any run finish so the next test's env is not disturbed
        end = time.time() + 20
        while time.time() < end:
            with server.SERVICE.runs.lock:
                if not server.SERVICE.runs.watchers:
                    break
            time.sleep(0.05)
        httpd.shutdown()
        server.SERVICE.stop()


# ---------------------------------------------------------------- Acceptance 1


def test_1_verbatim_merge_is_pending_and_counted(app):
    t = app.fork()
    th = app.get("/api/thread?id=" + t)[1]
    reply = last_text(th["messages"], "assistant")
    assert reply.startswith("FAKE REPLY to:")
    assert th["merges"] == {"pending": 0, "merged_into": None, "merged_at": None}

    st, m = app.post("/api/merge", {"id": t})
    assert st == 200, m
    assert m["status"] == "pending" and m["mode"] == "verbatim"
    assert m["thread_id"] == t and m["parent_id"] == A
    assert m["text"].startswith("FAKE REPLY to:")
    assert m["text"] == reply                     # the last own assistant reply, verbatim
    assert isinstance(m["words"], int) and m["words"] >= 1
    assert m["words"] == len(m["text"].split())
    assert m["summarizer"] is None and m["model"] is None and m["cost_usd"] is None
    assert m["replaced_merge_id"] is None
    assert isinstance(m["merge_id"], int)

    ms = app.merges(A)
    assert ms["id"] == A and ms["used"] == [] and ms["dismissed"] == []
    assert [x["merge_id"] for x in ms["pending"]] == [m["merge_id"]]
    p = ms["pending"][0]
    for k in ("merge_id", "thread_id", "thread_title", "parent_id", "mode", "status", "text", "words", "created_at",
              "used_at", "dismissed_at", "used_prompt_id", "summarizer", "model", "cost_usd"):
        assert k in p, k
    node_title = app.tree_node(t)["title"]
    # clarification 3: the sidebar title with every "↳ " prefix stripped (= the tree node's title)
    assert p["thread_title"] == node_title and not p["thread_title"].startswith("↳")
    assert app.session_row(t)["title"].replace("↳ ", "") == node_title
    assert isinstance(p["created_at"], (int, float)) and abs(p["created_at"] - time.time()) < 120
    assert p["used_at"] is None and p["dismissed_at"] is None and p["used_prompt_id"] is None
    assert p["status"] == "pending" and p["text"] == m["text"]

    assert app.session_row(A)["merges"]["pending"] == 1
    assert app.tree_node(A)["merges"]["pending"] == 1
    # the thread itself has nothing merged into it, and is not merged yet
    assert app.session_row(t)["merges"] == {"pending": 0, "merged_into": None, "merged_at": None}
    # merges are listed into the parent only
    assert app.merges(t)["pending"] == []


def test_1_merges_object_on_every_row_and_node(app):
    st, rows = app.get("/api/sessions")
    assert rows and all("merges" in r and set(r["merges"]) >= {"pending", "merged_into", "merged_at"} for r in rows)
    st, tree = app.get("/api/tree?id=" + A)
    assert all("merges" in n and set(n["merges"]) >= {"pending", "merged_into", "merged_at"} for n in tree["nodes"])


# ---------------------------------------------------------------- Acceptance 2


def test_2_continue_delivers_the_block_and_marks_used(app):
    t = app.fork()
    st, m = app.post("/api/merge", {"id": t})
    assert st == 200, m
    title = app.merges(A)["pending"][0]["thread_title"]

    st, out = app.post("/api/continue", {"id": A, "question": "next?"})
    assert st == 200, out
    assert out["merged"] == [m["merge_id"]]
    text = last_user_text(app, A)
    assert text.startswith(HEADER)
    assert m["text"] in text and "\n---\n" in text and text.endswith("next?")
    # verbatim composition: header line, blank, text, blank, ---, blank, question
    assert text == block(title, m["text"], SEL) + "\n\nnext?"

    ms = app.merges(A)
    assert ms["pending"] == []
    used = ms["used"]
    assert [u["merge_id"] for u in used] == [m["merge_id"]]
    assert used[0]["status"] == "used" and isinstance(used[0]["used_prompt_id"], int)
    assert isinstance(used[0]["used_at"], (int, float))
    assert app.session_row(A)["merges"]["pending"] == 0
    assert app.tree_node(A)["merges"]["pending"] == 0
    row = app.session_row(t)["merges"]
    assert row["merged_into"] == A and isinstance(row["merged_at"], (int, float))
    assert app.tree_node(t)["merges"]["merged_into"] == A
    assert app.get("/api/thread?id=" + t)[1]["merges"]["merged_into"] == A

    # a second continue carries nothing any more
    st, out = app.post("/api/continue", {"id": A, "question": "again?"})
    assert st == 200 and out["merged"] == []
    assert last_user_text(app, A) == "again?"


def test_2_continue_without_merges_reports_empty_list(app):
    st, out = app.post("/api/continue", {"id": A, "question": "plain"})
    assert st == 200 and out["merged"] == []
    assert last_user_text(app, A) == "plain"


def test_2_failed_validation_leaves_merge_pending(app):
    t = app.fork()
    mid = app.post("/api/merge", {"id": t})[1]["merge_id"]
    st, _ = app.post("/api/continue", {"id": A})                         # no question
    assert st == 400
    st, _ = app.post("/api/continue", {"id": A, "question": "x", "perm": "nonsense"})
    assert st == 400
    assert [x["merge_id"] for x in app.merges(A)["pending"]] == [mid]
    st, out = app.post("/api/continue", {"id": A, "question": "now"})
    assert st == 200 and out["merged"] == [mid]
    app.wait_session(A)


# ---------------------------------------------------------------- Acceptance 3


def test_3_merging_twice_replaces_the_pending_one(app):
    t = app.fork()
    st, m1 = app.post("/api/merge", {"id": t})
    assert st == 200 and m1["replaced_merge_id"] is None
    st, m2 = app.post("/api/merge", {"id": t})
    assert st == 200 and m2["replaced_merge_id"] == m1["merge_id"] and m2["merge_id"] != m1["merge_id"]
    ms = app.merges(A)
    assert [x["merge_id"] for x in ms["pending"]] == [m2["merge_id"]]
    assert [x["merge_id"] for x in ms["dismissed"]] == [m1["merge_id"]]
    d = ms["dismissed"][0]
    assert d["status"] == "dismissed" and isinstance(d["dismissed_at"], (int, float))
    assert app.session_row(A)["merges"]["pending"] == 1
    # third time: replaces the second
    st, m3 = app.post("/api/merge", {"id": t})
    assert m3["replaced_merge_id"] == m2["merge_id"]
    ms = app.merges(A)
    assert [x["merge_id"] for x in ms["pending"]] == [m3["merge_id"]]
    assert [x["merge_id"] for x in ms["dismissed"]] == [m2["merge_id"], m1["merge_id"]]   # newest first


def test_3_merge_after_use_is_a_new_pending_without_replacement(app):
    t = app.fork()
    m1 = app.post("/api/merge", {"id": t})[1]
    assert app.post("/api/continue", {"id": A, "question": "q1"})[1]["merged"] == [m1["merge_id"]]
    app.wait_session(A)
    st, m2 = app.post("/api/merge", {"id": t})
    assert st == 200 and m2["replaced_merge_id"] is None
    ms = app.merges(A)
    assert [x["merge_id"] for x in ms["pending"]] == [m2["merge_id"]]
    assert [x["merge_id"] for x in ms["used"]] == [m1["merge_id"]]
    # the thread's latest merge is pending again, not used
    assert app.session_row(t)["merges"]["merged_into"] is None


# ---------------------------------------------------------------- Acceptance 4


def test_4_dismiss(app):
    t = app.fork()
    mid = app.post("/api/merge", {"id": t})[1]["merge_id"]
    st, d = app.post("/api/merge/dismiss", {"merge_id": mid})
    assert st == 200 and d == {"ok": True, "merge_id": mid, "status": "dismissed"}
    st, d2 = app.post("/api/merge/dismiss", {"merge_id": mid})
    assert st == 400 and "merge is dismissed" in json.dumps(d2)
    ms = app.merges(A)
    assert ms["pending"] == [] and [x["merge_id"] for x in ms["dismissed"]] == [mid]
    assert ms["dismissed"][0]["dismissed_at"] is not None
    assert app.session_row(A)["merges"]["pending"] == 0
    st, out = app.post("/api/continue", {"id": A, "question": "next?"})
    assert st == 200 and out["merged"] == []
    assert last_user_text(app, A) == "next?"
    assert app.session_row(t)["merges"]["merged_into"] is None


def test_4_dismiss_unknown_and_used(app):
    st, _ = app.post("/api/merge/dismiss", {"merge_id": 987654})
    assert st == 404
    t = app.fork()
    mid = app.post("/api/merge", {"id": t})[1]["merge_id"]
    app.post("/api/continue", {"id": A, "question": "go"})
    app.wait_session(A)
    st, d = app.post("/api/merge/dismiss", {"merge_id": mid})
    assert st == 400 and "merge is used" in json.dumps(d)
    assert [x["merge_id"] for x in app.merges(A)["used"]] == [mid]


# ---------------------------------------------------------------- Acceptance 5


def test_5_summary_mode(app):
    t = app.fork()
    app.post("/api/ingest", {})
    before = {r["id"] for r in app.get("/api/sessions")[1]}
    st, m = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 200, m
    assert m["mode"] == "summary" and m["status"] == "pending"
    assert "FAKE SUMMARY (" in m["text"]
    assert m["summarizer"] == "cc_headless_v1" and m["model"]
    assert m["cost_usd"] == pytest.approx(0.0012)
    assert m["words"] >= 30
    p = app.merges(A)["pending"]
    assert len(p) == 1 and p[0]["mode"] == "summary" and p[0]["summarizer"] == "cc_headless_v1"
    # the summariser's headless session never shows up as a session
    st, r = app.post("/api/ingest", {})
    assert st == 200
    after = {r["id"] for r in app.get("/api/sessions")[1]}
    assert after == before
    # delivered like any merge
    st, out = app.post("/api/continue", {"id": A, "question": "so?"})
    assert out["merged"] == [m["merge_id"]]
    text = last_user_text(app, A)
    assert text.startswith(HEADER) and "FAKE SUMMARY (" in text and text.endswith("\n---\n\nso?")


def test_5_summary_uses_the_lean_settings(app):
    t = app.fork()
    assert app.post("/api/settings", {"lean_summary_model": "opus"})[0] == 200
    st, m = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 200, m
    assert "opus" in m["model"]


@pytest.mark.parametrize("var,val", [("FAKE_SUMMARY_WORDS", "3"), ("FAKE_CLAUDE_EXIT", "1")])
def test_5_summary_failure(app, monkeypatch, var, val):
    t = app.fork()                       # the fork's own run succeeds first
    monkeypatch.setenv(var, val)
    st, m = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 400 and "summarising failed" in json.dumps(m), (st, m)
    ms = app.merges(A)
    assert ms["pending"] == [] and ms["used"] == [] and ms["dismissed"] == []
    assert app.session_row(A)["merges"]["pending"] == 0
    monkeypatch.delenv(var)
    # a later continue carries nothing
    st, out = app.post("/api/continue", {"id": A, "question": "after"})
    assert out["merged"] == []
    app.wait_session(A)


# ---------------------------------------------------------------- Acceptance 6


def test_6_errors(app):
    st, r = app.post("/api/merge", {"id": A})
    assert st == 400 and "not a thread" in json.dumps(r)
    st, r = app.post("/api/merge", {"id": "99999999-9999-4999-8999-999999999999"})
    assert st == 404
    t = app.fork()
    st, r = app.post("/api/merge", {"id": t, "mode": "bogus"})
    assert st == 400
    assert app.merges(A)["pending"] == []
    st, r = app.get("/api/merges?id=99999999-9999-4999-8999-999999999999")
    assert st in (200, 404)


def test_6_still_running(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "4")
    t = app.fork(wait=False)
    st, th = app.get("/api/thread?id=" + t)
    assert st == 200 and th["running"], "fork run finished too fast to test"
    st, r = app.post("/api/merge", {"id": t})
    assert st == 400 and "the thread is still running" in json.dumps(r)
    st, r = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 400 and "still running" in json.dumps(r)
    assert app.merges(A)["pending"] == []
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    app.wait_thread(t)
    st, r = app.post("/api/merge", {"id": t})
    assert st == 200 and r["status"] == "pending"


def test_6_nothing_to_merge_without_own_reply(app):
    # clarification 1: a fork created with launch "none" exists but has no own assistant reply
    t = app.fork(wait=False, launch="none")
    st, th = app.get("/api/thread?id=" + t)
    assert st == 200 and not th["running"]
    st, r = app.post("/api/merge", {"id": t})
    assert st == 400 and "nothing to merge yet" in json.dumps(r), (st, r)
    assert app.merges(A)["pending"] == []


def test_6_failed_run_reply_still_counts(app, monkeypatch):
    # clarification 1: a failed run that still wrote a reply counts as a reply
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    t = app.fork()
    monkeypatch.delenv("FAKE_CLAUDE_EXIT")
    st, r = app.post("/api/merge", {"id": t})
    assert st == 200 and r["text"].startswith("FAKE REPLY to:"), (st, r)


# ---------------------------------------------------------------- Acceptance 7


def test_7_two_threads_oldest_first_same_prompt(app):
    t1 = app.fork(question="first thread question")
    t2 = app.fork(question="second thread question")
    m1 = app.post("/api/merge", {"id": t1})[1]
    time.sleep(1.1)                                   # distinct created_at seconds
    m2 = app.post("/api/merge", {"id": t2})[1]
    ms = app.merges(A)
    assert [x["merge_id"] for x in ms["pending"]] == [m2["merge_id"], m1["merge_id"]]   # newest first
    assert app.session_row(A)["merges"]["pending"] == 2
    assert app.tree_node(A)["merges"]["pending"] == 2
    titles = {x["merge_id"]: x["thread_title"] for x in ms["pending"]}

    st, out = app.post("/api/continue", {"id": A, "question": "both?"})
    assert st == 200 and out["merged"] == [m1["merge_id"], m2["merge_id"]]
    text = last_user_text(app, A)
    b1 = block(titles[m1["merge_id"]], m1["text"], SEL)
    b2 = block(titles[m2["merge_id"]], m2["text"], SEL)
    assert text.startswith(b1)
    assert text.index(b1) < text.index(b2)
    assert text.endswith(b2 + "\n\nboth?")
    # clarification 2: exactly one blank line between the `---` of a block and the next header
    assert text == b1 + "\n\n" + b2 + "\n\nboth?"
    assert text.count("\n---\n") == 2

    used = app.merges(A)["used"]
    assert {u["merge_id"] for u in used} == {m1["merge_id"], m2["merge_id"]}
    assert len({u["used_prompt_id"] for u in used}) == 1
    assert app.session_row(t1)["merges"]["merged_into"] == A
    assert app.session_row(t2)["merges"]["merged_into"] == A


# ---------------------------------------------------------------- Acceptance 8


def test_8_nested_merge_delivered_by_thread_ask(app):
    mid_t = app.fork(question="middle thread")
    st, s = app.get("/api/session?id=" + mid_t)
    last_a = [m for m in s["messages"] if m["role"] == "assistant"][-1]
    inner = app.fork(parent=mid_t, line=last_a["line"], uuid=last_a["uuid"], selection="FAKE REPLY",
                     question="inner thread")
    st, m = app.post("/api/merge", {"id": inner})
    assert st == 200, m
    assert m["parent_id"] == mid_t
    assert [x["merge_id"] for x in app.merges(mid_t)["pending"]] == [m["merge_id"]]
    assert app.merges(A)["pending"] == []
    assert app.get("/api/thread?id=" + mid_t)[1]["merges"]["pending"] == 1
    assert app.tree_node(mid_t)["merges"]["pending"] == 1
    assert app.session_row(mid_t)["merges"]["pending"] == 1
    title = app.merges(mid_t)["pending"][0]["thread_title"]

    # a continue on the root does not consume the middle thread's merge
    st, out = app.post("/api/continue", {"id": A, "question": "root?"})
    assert out["merged"] == []
    app.wait_session(A)
    assert len(app.merges(mid_t)["pending"]) == 1

    st, out = app.post("/api/thread/ask", {"id": mid_t, "question": "deeper?"})
    assert st == 200 and out["merged"] == [m["merge_id"]], out
    th = app.wait_thread(mid_t)
    text = last_text(th["messages"], "user")
    assert text == block(title, m["text"], "FAKE REPLY") + "\n\ndeeper?"
    assert app.merges(mid_t)["pending"] == [] and len(app.merges(mid_t)["used"]) == 1
    assert app.session_row(inner)["merges"]["merged_into"] == mid_t
    assert app.get("/api/thread?id=" + mid_t)[1]["merges"]["pending"] == 0


def test_8_thread_ask_without_merges_reports_empty(app):
    t = app.fork()
    st, out = app.post("/api/thread/ask", {"id": t, "question": "more"})
    assert st == 200 and out["merged"] == []
    app.wait_thread(t)


# ---------------------------------------------------------------- Acceptance 9


def test_9_user_version_and_schema(app):
    st, h = app.get("/api/health")
    assert st == 200 and h["ok"]
    db = sqlite3.connect(h["db_path"])
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] >= 8   # later migrations (0009 commit link) raise it
        cols = {r[1] for r in db.execute("PRAGMA table_info(merge)")}
        assert cols >= {"merge_id", "thread_session_id", "parent_session_id", "mode", "status", "text", "words",
                        "summarizer", "model", "native_session_id", "cost_usd", "duration_ms", "error",
                        "created_at", "used_at", "dismissed_at", "used_prompt_id"}
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='merge'").fetchone()[0]
        assert "STRICT" in sql.upper()
        idx = {r[1] for r in db.execute("PRAGMA index_list(merge)")}
        assert "merge_parent_status" in idx
    finally:
        db.close()


# ---------------------------------------------------------------- Selection / title formatting


def test_header_cuts_long_selection(app):
    sel = "quokka " * 50                                  # 350 chars, one line
    sel = sel.strip()
    t = app.fork(selection=sel)
    m = app.post("/api/merge", {"id": t})[1]
    app.post("/api/continue", {"id": A, "question": "long?"})
    text = last_user_text(app, A)
    head = text.split("\n", 1)[0]
    mm = re.match(r'^Findings merged from the thread ".*" \(started from the passage: "(.*)"\):$', head)
    assert mm, head
    passage = mm.group(1)
    # clarification 4: cut to 200 characters, then "…"
    assert passage == sel[:200] + "…"
    assert m["text"] in text


def test_header_without_selection_app_fork(app):
    t = app.fork(selection="")
    m = app.post("/api/merge", {"id": t})[1]
    title = app.merges(A)["pending"][0]["thread_title"]
    app.post("/api/continue", {"id": A, "question": "nosel?"})
    text = last_user_text(app, A)
    assert "started from the passage" not in text
    assert text == block(title, m["text"]) + "\n\nnosel?"


def test_header_without_selection_detected_fork(app):
    # B is a detected fork of A without an anchor (it has no chip on A)
    st, m = app.post("/api/merge", {"id": B})
    assert st == 200, m
    assert m["parent_id"] == A
    title = app.merges(A)["pending"][0]["thread_title"]
    st, out = app.post("/api/continue", {"id": A, "question": "fromB?"})
    assert out["merged"] == [m["merge_id"]]
    text = last_user_text(app, A)
    assert text.startswith(HEADER + title + '":\n\n')
    assert text == block(title, m["text"]) + "\n\nfromB?"


# ---------------------------------------------------------------- Concurrency: parent running


def test_merge_while_parent_runs_and_409_keeps_it_pending(app, monkeypatch):
    t = app.fork()
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "3")
    st, out = app.post("/api/continue", {"id": A, "question": "slow"})
    assert st == 200 and out["merged"] == []
    # merging a finished thread is allowed while its parent is running
    st, m = app.post("/api/merge", {"id": t})
    assert st == 200, m
    st, r = app.post("/api/continue", {"id": A, "question": "too soon"})
    assert st == 409
    assert [x["merge_id"] for x in app.merges(A)["pending"]] == [m["merge_id"]]
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    app.wait_session(A)
    st, out = app.post("/api/continue", {"id": A, "question": "now"})
    assert st == 200 and out["merged"] == [m["merge_id"]]
    assert last_user_text(app, A).endswith("\n\nnow")


# ================================================================ Exploratory pass (phase 2)
# Assertions only where the spec is explicit; OBS lines record behaviour the spec leaves open.


def obs(*a):
    print("OBS:", *a)


def test_x_bad_inputs(app):
    t = app.fork()
    for body in ({}, {"id": None}, {"id": ""}, {"id": 5}, {"id": t, "mode": "Summary"}, {"id": t, "mode": None},
                 {"id": t, "mode": ""}):
        st, r = app.post("/api/merge", body)
        obs("merge", body, "->", st, r)
        assert st != 500 and st < 500
    for body in ({}, {"merge_id": None}, {"merge_id": "1"}, {"merge_id": "abc"}, {"merge_id": True}, {"merge_id": -1}):
        st, r = app.post("/api/merge/dismiss", body)
        obs("dismiss", body, "->", st, r)
        assert st < 500
    for q in ("/api/merges", "/api/merges?id=", "/api/merges?id=nope"):
        st, r = app.get(q)
        obs("GET", q, "->", st, r)
        assert st < 500
    # non-JSON body
    req = urllib.request.Request(app.base + "/api/merge", b"not json", {"Content-Type": "application/json"})
    st, r = app._call(req)
    obs("merge non-json ->", st, r)
    assert st < 500
    # after all that, nothing pending except possibly the mode None/"" variants (default verbatim?)
    obs("pending after bad inputs:", [(x["merge_id"], x["mode"]) for x in app.merges(A)["pending"]])
    assert len(app.merges(A)["pending"]) <= 1


def test_x_system_reminder_stripped_and_latest_reply(app):
    t = app.fork()
    st, out = app.post("/api/thread/ask", {"id": t, "question": "tail <system-reminder>SECRETXYZ</system-reminder>"})
    assert st == 200
    th = app.wait_thread(t)
    raw_last = [m for m in th["messages"] if m["role"] == "assistant"][-1]
    obs("last reply blocks", raw_last["blocks"])
    st, m = app.post("/api/merge", {"id": t})
    assert st == 200, m
    obs("merge text", repr(m["text"]))
    assert "SECRETXYZ" not in m["text"] and "system-reminder" not in m["text"]
    assert m["text"].startswith("FAKE REPLY to:")
    assert m["text"].count("FAKE REPLY") == 1   # only the latest reply


def test_x_same_second_ordering(app):
    t1 = app.fork(question="q one")
    t2 = app.fork(question="q two")
    t3 = app.fork(question="q three")
    ids = [app.post("/api/merge", {"id": t})[1]["merge_id"] for t in (t1, t2, t3)]
    listed = [x["merge_id"] for x in app.merges(A)["pending"]]
    assert listed == ids[::-1], listed
    st, out = app.post("/api/continue", {"id": A, "question": "3?"})
    assert out["merged"] == ids
    text = last_user_text(app, A)
    pos = [text.index(m) for m in (app.merges(A)["used"][2]["text"],)]
    assert text.count("\n---\n") == 3 and text.endswith("---\n\n3?")


def test_x_concurrent_merges_same_thread(app):
    t = app.fork()
    res = []

    def go():
        res.append(app.post("/api/merge", {"id": t}))
    ths = [threading.Thread(target=go) for _ in range(8)]
    [x.start() for x in ths]
    [x.join() for x in ths]
    obs("concurrent merge statuses", sorted(r[0] for r in res))
    assert all(r[0] in (200, 409) for r in res), res
    ms = app.merges(A)
    assert len(ms["pending"]) == 1, ms["pending"]
    assert len(ms["dismissed"]) == sum(1 for r in res if r[0] == 200) - 1


def test_x_concurrent_continues_consume_once(app, monkeypatch):
    t = app.fork()
    mid = app.post("/api/merge", {"id": t})[1]["merge_id"]
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "1")
    res = []

    def go(i):
        res.append(app.post("/api/continue", {"id": A, "question": "c%d" % i}))
    ths = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [x.start() for x in ths]
    [x.join() for x in ths]
    obs("concurrent continues", [(r[0], r[1].get("merged")) for r in res])
    oks = [r for r in res if r[0] == 200]
    assert len(oks) == 1, res
    assert oks[0][1]["merged"] == [mid]
    assert all(r[0] == 409 for r in res if r[0] != 200)
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    app.wait_session(A)
    ms = app.merges(A)
    assert ms["pending"] == [] and [u["merge_id"] for u in ms["used"]] == [mid]


def test_x_large_texts(app):
    t = app.fork(selection="x" * 5000, question="big " * 2000)
    m = app.post("/api/merge", {"id": t})[1]
    q = "Q" * 200_000
    st, out = app.post("/api/continue", {"id": A, "question": q})
    assert st == 200 and out["merged"] == [m["merge_id"]], (st, out)
    text = last_user_text(app, A)
    assert text.endswith("\n\n" + q)
    head = text.split("\n", 1)[0]
    obs("big header length", len(head))
    assert ('"' + "x" * 200 + '…")') in head
    obs("title in header", head[:80])


def test_x_question_whitespace_and_quotes(app):
    t = app.fork(question='Why "quoted" title?')
    m = app.post("/api/merge", {"id": t})[1]
    title = app.merges(A)["pending"][0]["thread_title"]
    obs("title with quotes", repr(title))
    st, out = app.post("/api/continue", {"id": A, "question": "  spaced \n"})
    obs("continue with whitespace question ->", st, out)
    if st == 200:
        text = last_user_text(app, A)
        obs("composed tail", repr(text[-30:]))
        obs("header", repr(text.split("\n", 1)[0]))


def test_x_summary_replaces_verbatim_and_failed_summary_effect(app, monkeypatch):
    t = app.fork()
    v = app.post("/api/merge", {"id": t})[1]
    st, s = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 200 and s["replaced_merge_id"] == v["merge_id"]
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    st, f = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 400 and "summarising failed" in json.dumps(f)
    ms = app.merges(A)
    obs("after failed summary over a pending one: pending", [x["merge_id"] for x in ms["pending"]],
        "dismissed", [x["merge_id"] for x in ms["dismissed"]])
    # verbatim still works while the CLI is broken (no model call)
    st, v2 = app.post("/api/merge", {"id": t})
    assert st == 200, v2
    monkeypatch.delenv("FAKE_CLAUDE_EXIT")
    st, h = app.get("/api/health")
    assert h["ok"], h
    db = sqlite3.connect(h["db_path"])
    rows = db.execute("SELECT merge_id, mode, status, text IS NULL, error, native_session_id FROM merge ORDER BY merge_id").fetchall()
    db.close()
    obs("merge rows", rows)
    assert any(r[2] == "failed" and r[4] for r in rows)
    assert sum(1 for r in rows if r[2] == "pending") == 1


def test_x_summary_session_skipped_even_after_restartish_ingest(app):
    t = app.fork()
    before = {r["id"] for r in app.get("/api/sessions")[1]}
    st, m = app.post("/api/merge", {"id": t, "mode": "summary"})
    assert st == 200
    st, h = app.get("/api/health")
    db = sqlite3.connect(h["db_path"])
    nsid = db.execute("SELECT native_session_id FROM merge WHERE merge_id=?", (m["merge_id"],)).fetchone()[0]
    db.close()
    obs("summary native session", nsid)
    assert nsid
    for _ in range(2):
        app.post("/api/ingest", {})
    after = {r["id"] for r in app.get("/api/sessions")[1]}
    assert after == before and nsid not in after
    assert app.get("/api/session?id=" + nsid)[0] in (404, 400) or True
    obs("GET session of summariser id ->", app.get("/api/session?id=" + nsid)[0])


def test_x_merge_into_middle_then_merge_middle_into_root(app):
    mid_t = app.fork(question="middle")
    s = app.get("/api/session?id=" + mid_t)[1]
    la = [m for m in s["messages"] if m["role"] == "assistant"][-1]
    inner = app.fork(parent=mid_t, line=la["line"], uuid=la["uuid"], selection="FAKE", question="inner")
    app.post("/api/merge", {"id": inner})
    app.post("/api/thread/ask", {"id": mid_t, "question": "use it"})
    app.wait_thread(mid_t)
    st, m = app.post("/api/merge", {"id": mid_t})
    assert st == 200 and m["parent_id"] == A
    obs("middle reply merged", m["text"][:120])
    assert m["text"].startswith("FAKE REPLY to:") and m["text"].rstrip().endswith("use it")
    # tree reflects both
    assert app.tree_node(inner)["merges"]["merged_into"] == mid_t
    assert app.tree_node(A)["merges"]["pending"] == 1


def test_x_merge_thread_while_it_has_followup_running(app, monkeypatch):
    t = app.fork()
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "3")
    assert app.post("/api/thread/ask", {"id": t, "question": "slow follow"})[0] == 200
    st, r = app.post("/api/merge", {"id": t})
    obs("merge during follow-up ->", st, r)
    assert st == 400 and "still running" in json.dumps(r)
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    app.wait_thread(t)


def test_x_dismissed_and_root_merges_view(app):
    t = app.fork()
    m = app.post("/api/merge", {"id": t})[1]
    app.post("/api/merge/dismiss", {"merge_id": m["merge_id"]})
    r = app.session_row(t)["merges"]
    assert r["merged_into"] is None and r["merged_at"] is None
    # a merge id that belongs to a failed row cannot be dismissed (not pending)


def test_x_question_kept_in_app_prompt(app):
    t = app.fork()
    m = app.post("/api/merge", {"id": t})[1]
    q = "  spaced \n"
    st, out = app.post("/api/continue", {"id": A, "question": q})
    app.wait_session(A)
    h = app.get("/api/health")[1]
    db = sqlite3.connect(h["db_path"])
    row = db.execute("SELECT prompt_id, question, composed_text, template FROM app_prompt WHERE prompt_id = "
                     "(SELECT used_prompt_id FROM merge WHERE merge_id=?)", (m["merge_id"],)).fetchone()
    db.close()
    obs("app_prompt", repr(row))
    assert row[3] == "verbatim"
    assert row[2].endswith("---\n\n" + row[1])


@pytest.mark.parametrize("n", ["3", "1"])
def test_x_summary_word_floor_message(app, monkeypatch, n):
    t = app.fork()
    monkeypatch.setenv("FAKE_SUMMARY_WORDS", n)
    st, r = app.post("/api/merge", {"id": t, "mode": "summary"})
    obs("FAKE_SUMMARY_WORDS", n, "->", st, r)
    assert st == 400


def test_x_summary_words_field(app):
    t = app.fork()
    st, m = app.post("/api/merge", {"id": t, "mode": "summary"})
    obs("summary words field", m["words"], "naive split", len(m["text"].split()))
