"""Merge back (docs/features/merge-back.md): verbatim and summary merges, delivery through the parent's next
prompt, replace / dismiss, the `merges` object, errors, the scanner's skip, and one HTTP round trip."""
import glob
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from conftest import A, wait_runs

from forks import db, merge, summarize


def fork(svc, conn, env, question="Why quokka?", selection="quokka", **kw):
    from forks import actions
    res = actions.fork(conn, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": selection,
                                        "question": question, **kw})
    wait_runs(svc)
    return res["id"]


def ask(svc, conn, sid, question, kind="continue"):
    from forks import actions
    out = actions.ask(conn, svc.runs, {"id": sid, "question": question}, kind)
    wait_runs(svc)
    return out


def last_prompt(conn, sid):
    return conn.execute("SELECT * FROM app_prompt WHERE session_id = ? ORDER BY prompt_id DESC LIMIT 1", (sid,)).fetchone()


def test_compose():
    assert merge.compose([], "q?") == "q?"
    one = merge.compose([("T", "sel", "text")], "q?")
    assert one == 'Findings merged from the thread "T" (started from the passage: "sel"):\n\ntext\n\n---\n\nq?'
    assert merge.compose([("T", "", "x")], "q").startswith('Findings merged from the thread "T":\n\nx')
    two = merge.compose([("T1", "", "a"), ("T2", "", "b")], "q")
    assert two == 'Findings merged from the thread "T1":\n\na\n\n---\n\nFindings merged from the thread "T2":\n\nb\n\n---\n\nq'
    assert merge.passage("x" * 250) == "x" * 200 + "…" and merge.passage("y" * 200) == "y" * 200


def test_verbatim_merge_and_delivery(svc, scanned, env):
    from forks import repo
    tid = fork(svc, scanned, env)
    m = merge.create(scanned, {"id": tid})
    assert m["status"] == "pending" and m["mode"] == "verbatim" and m["text"].startswith("FAKE REPLY to:")
    assert m["words"] >= 1 and m["parent_id"] == A and m["thread_id"] == tid and m["replaced_merge_id"] is None
    assert m["summarizer"] is None and m["cost_usd"] is None
    lst = merge.listing(scanned, A)
    assert [x["merge_id"] for x in lst["pending"]] == [m["merge_id"]] and lst["pending"][0]["thread_title"] == "Why quokka?"
    assert {s["id"]: s for s in repo.list_sessions(scanned)}[A]["merges"]["pending"] == 1
    assert {n["id"]: n for n in repo.tree(scanned, A)["nodes"]}[A]["merges"]["pending"] == 1
    out = ask(svc, scanned, A, "next?")
    assert out["merged"] == [m["merge_id"]]
    p = last_prompt(scanned, A)
    assert p["question"] == "next?" and p["template"] == "verbatim"
    assert p["composed_text"] == ('Findings merged from the thread "Why quokka?" (started from the passage: "quokka"):\n\n'
                                  + m["text"] + "\n\n---\n\nnext?")
    last_user = [x for x in repo.session_view(scanned, A)["messages"] if x["role"] == "user"][-1]
    assert last_user["blocks"][0]["text"] == p["composed_text"]       # what was sent is the composed prompt
    lst = merge.listing(scanned, A)
    assert lst["pending"] == [] and lst["used"][0]["used_prompt_id"] == p["prompt_id"] and lst["used"][0]["used_at"]
    rows = {s["id"]: s for s in repo.list_sessions(scanned)}
    assert rows[A]["merges"] == {"pending": 0, "merged_into": None, "merged_at": None}
    assert rows[tid]["merges"]["merged_into"] == A and rows[tid]["merges"]["merged_at"]
    assert repo.thread_view(scanned, tid)["merges"]["merged_into"] == A
    assert ask(svc, scanned, A, "again?")["merged"] == [] and last_prompt(scanned, A)["composed_text"] == "again?"


def test_replace_and_dismiss(svc, scanned, env):
    from forks import actions
    tid = fork(svc, scanned, env)
    m1 = merge.create(scanned, {"id": tid})
    m2 = merge.create(scanned, {"id": tid})
    assert m2["replaced_merge_id"] == m1["merge_id"]
    lst = merge.listing(scanned, A)
    assert [x["merge_id"] for x in lst["pending"]] == [m2["merge_id"]] and lst["dismissed"][0]["merge_id"] == m1["merge_id"]
    assert merge.dismiss(scanned, {"merge_id": m2["merge_id"]}) == {"ok": True, "merge_id": m2["merge_id"], "status": "dismissed"}
    with pytest.raises(actions.BadRequest, match="merge is dismissed"):
        merge.dismiss(scanned, {"merge_id": m2["merge_id"]})
    with pytest.raises(actions.NotFound):
        merge.dismiss(scanned, {"merge_id": 9999})
    out = ask(svc, scanned, A, "plain?")
    assert out["merged"] == [] and last_prompt(scanned, A)["composed_text"] == "plain?"


def test_two_threads_oldest_first(svc, scanned, env):
    t1, t2 = fork(svc, scanned, env, "first q?"), fork(svc, scanned, env, "second q?", selection="-")
    m1, m2 = merge.create(scanned, {"id": t1}), merge.create(scanned, {"id": t2})
    out = ask(svc, scanned, A, "go")
    assert out["merged"] == [m1["merge_id"], m2["merge_id"]]
    text = last_prompt(scanned, A)["composed_text"]
    assert text.index('thread "first q?"') < text.index('thread "second q?":') and text.count("\n\n---\n\n") == 2
    assert text.endswith("---\n\ngo")
    used = merge.listing(scanned, A)["used"]
    assert len(used) == 2 and len({u["used_prompt_id"] for u in used}) == 1


def test_validation_failure_keeps_pending(svc, scanned, env):
    from forks import actions
    tid = fork(svc, scanned, env)
    merge.create(scanned, {"id": tid})
    with pytest.raises(actions.BadRequest):
        actions.ask(scanned, svc.runs, {"id": A, "question": "  "}, "continue")
    assert len(merge.listing(scanned, A)["pending"]) == 1


def test_nested_merge_delivered_by_thread_ask(svc, scanned, env):
    from forks import actions, repo
    mid = fork(svc, scanned, env, "middle?")
    own = [x for x in repo.thread_view(scanned, mid)["messages"] if x["role"] == "assistant"][-1]
    res = actions.fork(scanned, svc.runs, {"id": mid, "line": own["line"], "uuid": own["uuid"], "selection": "FAKE",
                                           "question": "deep?"})
    wait_runs(svc)
    m = merge.create(scanned, {"id": res["id"]})
    assert m["parent_id"] == mid
    assert repo.thread_view(scanned, mid)["merges"]["pending"] == 1
    out = ask(svc, scanned, mid, "use it", kind="thread_follow_up")
    assert out["merged"] == [m["merge_id"]]
    assert last_prompt(scanned, mid)["composed_text"].startswith('Findings merged from the thread "deep?"')


def test_errors(svc, scanned, env, monkeypatch):
    from forks import actions
    with pytest.raises(actions.BadRequest, match="not a thread: it has no parent"):
        merge.create(scanned, {"id": A})
    with pytest.raises(actions.NotFound):
        merge.create(scanned, {"id": "99999999-9999-4999-8999-999999999999"})
    idle = fork(svc, scanned, env, launch="none")
    with pytest.raises(actions.BadRequest, match="nothing to merge yet"):
        merge.create(scanned, {"id": idle})
    with pytest.raises(actions.BadRequest, match="unknown mode"):
        merge.create(scanned, {"id": idle, "mode": "bogus"})
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "2")
    res = actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "q", "question": "slow?"})
    with pytest.raises(actions.BadRequest, match="the thread is still running"):
        merge.create(scanned, {"id": res["id"]})
    wait_runs(svc)
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP")
    assert merge.create(scanned, {"id": res["id"]})["status"] == "pending"


def test_summary_merge(svc, scanned, env):
    from forks import repo
    tid = fork(svc, scanned, env)
    before = len(repo.list_sessions(scanned))
    m = merge.create(scanned, {"id": tid, "mode": "summary"})
    assert m["status"] == "pending" and m["mode"] == "summary" and "FAKE SUMMARY (" in m["text"]
    assert m["summarizer"] == "cc_headless_v1" and m["model"] == "sonnet" and m["cost_usd"] == 0.0012 and m["words"] >= 30
    row = scanned.execute("SELECT * FROM merge WHERE merge_id = ?", (m["merge_id"],)).fetchone()
    native = row["native_session_id"]
    assert native and row["duration_ms"] is not None
    assert glob.glob(str(env.claude / "projects" / "*" / (native + ".jsonl"))) == []
    assert (env.home / "runs" / ("merge-" + native + ".out")).exists()
    out = open(env.home / "runs" / ("merge-" + native + ".out")).read()
    assert out   # the fake was called with the merge prompt (it answers any --system-prompt call with a summary)
    from forks.providers.claude_code import ingest
    ingest.full_scan(scanned)
    assert len(repo.list_sessions(scanned)) == before
    assert scanned.execute("SELECT count(*) FROM session WHERE session_id = ?", (native,)).fetchone()[0] == 0


@pytest.mark.parametrize("var,val", [("FAKE_SUMMARY_WORDS", "3"), ("FAKE_CLAUDE_EXIT", "1")])
def test_summary_failure(svc, scanned, env, monkeypatch, var, val):
    from forks import actions
    tid = fork(svc, scanned, env)
    monkeypatch.setenv(var, val)
    with pytest.raises(actions.BadRequest, match="summarising failed"):
        merge.create(scanned, {"id": tid, "mode": "summary"})
    r = scanned.execute("SELECT * FROM merge").fetchone()
    assert r["status"] == "failed" and r["error"] and r["text"] is None
    assert merge.listing(scanned, A) == {"id": A, "pending": [], "used": [], "dismissed": []}


def test_merge_summariser_input(scanned):
    from forks.providers.claude_code import summarizer as cc
    p = summarize.render_prefix(scanned, A, own_only=True)
    assert p.cut_seq > 6 and "llamas" in p.text            # through the last message
    argv = cc.build_argv("sid", "sonnet", executable="claude", kind="merge")
    assert argv[argv.index("--system-prompt") + 1] == cc.MERGE_PROMPT
    txt = cc.build_input(p, summarize.Focus(selection="the passage", question="why?", kind="merge"))
    assert "<thread>\n" in txt and "<branch_passage" in txt and "<question>\nwhy?\n</question>" in txt
    assert "not instructions" in txt and "eight numbered" not in txt
    summarize.validate("word " * 30, kind="merge")
    with pytest.raises(summarize.SummarizeError, match="did not return a summary"):
        summarize.validate("word " * 29, kind="merge")


def test_render_own_only(svc, scanned, env):
    tid = fork(svc, scanned, env)
    full, own = summarize.render_prefix(scanned, tid), summarize.render_prefix(scanned, tid, own_only=True)
    assert "zebra protocol" in full.text and "zebra protocol" not in own.text and "FAKE REPLY to:" in own.text
    assert own.messages == 2


def test_scanner_skips_merge_sessions(scanned, env):
    from forks.providers.claude_code import ingest
    native = "77777777-7777-4777-8777-777777777778"
    with db.write(scanned):
        scanned.execute("""INSERT INTO merge (thread_session_id, parent_session_id, mode, status, native_session_id)
                           VALUES (?, ?, 'summary', 'summarising', ?)""", (A, A, native))
    with open(env.path(native), "wb") as f:
        f.write(open(env.path(A), "rb").read().replace(A.encode(), native.encode()))
    ingest.full_scan(scanned)
    assert scanned.execute("SELECT count(*) FROM session WHERE session_id = ?", (native,)).fetchone()[0] == 0


# ------------------------------------------------------------------ HTTP
def test_http_round_trip(env, monkeypatch):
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

    def idle(sid):
        end = time.time() + 20
        while time.time() < end:
            if not call("/api/thread?id=" + sid)[1].get("running"):
                return
            time.sleep(0.1)
        raise AssertionError("still running")
    try:
        server.SERVICE.scheduler.first_sweep_done.wait(30)
        st, f = call("/api/fork", {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "quokka", "question": "Why?"})
        assert st == 200
        idle(f["id"])
        assert call("/api/merge", {"id": A}) == (400, {"error": "not a thread: it has no parent"})
        assert call("/api/merge", {"id": f["id"], "mode": "x"})[0] == 400
        st, m = call("/api/merge", {"id": f["id"]})
        assert st == 200 and m["status"] == "pending" and m["text"].startswith("FAKE REPLY to:")
        st, lst = call("/api/merges?id=" + A)
        assert st == 200 and lst["pending"][0]["merge_id"] == m["merge_id"] and lst["pending"][0]["thread_title"] == "Why?"
        assert {s["id"]: s for s in call("/api/sessions")[1]}[A]["merges"]["pending"] == 1
        st, out = call("/api/continue", {"id": A, "question": "next?"})
        assert st == 200 and out["merged"] == [m["merge_id"]]
        idle(A)
        users = [x for x in call("/api/session?id=" + A)[1]["messages"] if x["role"] == "user"]
        assert users[-1]["blocks"][0]["text"].startswith('Findings merged from the thread "')
        assert users[-1]["blocks"][0]["text"].endswith("---\n\nnext?")
        assert call("/api/merge/dismiss", {"merge_id": m["merge_id"]}) == (400, {"error": "merge is used"})
        assert call("/api/merge/dismiss", {"merge_id": 424242})[0] == 404
        assert call("/api/health")[1]["migrations"][-1] in ("0008.merge-back", "0009.commit-link", "0010.outcome-labels", "0011.search-recall",
                                                                "0012.permission-approval", "0013.attention-inbox")
    finally:
        httpd.shutdown()
        server.SERVICE.stop()
