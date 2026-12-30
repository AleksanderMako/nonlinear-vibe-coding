"""Blind (black-box) suite for "Outcome labels", written from docs/features/outcome-labels.md alone.

The author did not read the implementation: everything goes through the HTTP API of a server
started in-process (as in tests/test_app.py::test_http_endpoints and tests/test_merge_blind.py)
with the fake `claude` of tests/bin. The database is read directly only for what the spec names
(`session_label_event`, `v_session_label`, `v_app_tables`, `PRAGMA user_version`, `run` rows);
it is written only to prove that the CHECK constraints reject invalid rows. Each test cites the
spec item it checks: "Acceptance n" or "Rule n" (the normative rules), or the Interface clause.
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from conftest import A, B, C, D, REPO

UNKNOWN = "99999999-9999-4999-8999-999999999999"
ERR_ID = "id is required"
ERR_UNKNOWN = "unknown session"
ERR_LABEL = "label must be one of adopted, dead_end, open"
ERR_NOTE = "note must be a string of at most 500 characters"
OUTCOME_KEYS = ("label", "outcome", "outcome_inherited")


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

    def post_raw(self, p, data):
        return self._call(urllib.request.Request(self.base + p, data, {"Content-Type": "application/json"}))

    # --- helpers -------------------------------------------------------------------------
    def fork(self, parent=A, selection="Done: one file, quokka.", question="What is the quokka?", line=6,
             uuid="b1", wait=True, **extra):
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

    def fork_grandchild(self, parent=C, question="grandchild question"):
        """A thread anchored on the last assistant reply of `parent` (Acceptance 3)."""
        st, s = self.get("/api/session?id=" + parent)
        assert st == 200, (st, s)
        last_a = [m for m in s["messages"] if m["role"] == "assistant"][-1]
        return self.fork(parent=parent, line=last_a["line"], uuid=last_a["uuid"], selection="Quokkas smile",
                         question=question)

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

    def label(self, sid, value, note=None, expect=200):
        body = {"id": sid, "label": value}
        if note is not None:
            body["note"] = note
        st, out = self.post("/api/label", body)
        assert st == expect, (st, out)
        return out

    def get_label(self, sid):
        st, out = self.get("/api/label?id=" + sid)
        assert st == 200, (st, out)
        return out

    def history(self, sid):
        return self.get_label(sid)["history"]

    def merges(self, sid):
        st, m = self.get("/api/merges?id=" + sid)
        assert st == 200, (st, m)
        return m

    def merge(self, thread):
        st, m = self.post("/api/merge", {"id": thread, "mode": "verbatim"})
        assert st == 200, (st, m)
        return m["merge_id"]

    def cont(self, sid=A, question="next?"):
        st, out = self.post("/api/continue", {"id": sid, "question": question})
        assert st == 200, (st, out)
        self.wait_session(sid)
        return out

    def rows(self):
        st, rows = self.get("/api/sessions")
        assert st == 200, (st, rows)
        return rows

    def session_row(self, sid):
        for r in self.rows():
            if r["id"] == sid:
                return r
        raise AssertionError("no session row for " + sid)

    def tree(self, family=A):
        st, t = self.get("/api/tree?id=" + family)
        assert st == 200, (st, t)
        return t

    def tree_node(self, sid, family=A):
        for n in self.tree(family)["nodes"]:
            if n["id"] == sid:
                return n
        raise AssertionError("no tree node for " + sid)

    def thread(self, sid):
        st, t = self.get("/api/thread?id=" + sid)
        assert st == 200, (st, t)
        return t

    def session(self, sid):
        st, s = self.get("/api/session?id=" + sid)
        assert st == 200, (st, s)
        return s

    def db(self):
        st, h = self.get("/api/health")
        assert st == 200, (st, h)
        return sqlite3.connect(h["db_path"])


def last_text(messages, role):
    for m in reversed(messages):
        if m["role"] == role:
            return "\n\n".join(b["text"] for b in m["blocks"] if b["type"] == "text")
    return None


def err(out):
    return out.get("error") if isinstance(out, dict) else None


def assert_label_obj(obj, value, note, set_by):
    """The label object of the Interface section."""
    assert isinstance(obj, dict), obj
    assert set(obj) >= {"value", "note", "set_by", "set_at"}, obj
    assert obj["value"] == value and obj["note"] == note and obj["set_by"] == set_by, obj
    assert isinstance(obj["set_at"], (int, float)) and abs(obj["set_at"] - time.time()) < 300, obj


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
        end = time.time() + 20
        while time.time() < end:
            with server.SERVICE.runs.lock:
                if not server.SERVICE.runs.watchers:
                    break
            time.sleep(0.05)
        httpd.shutdown()
        server.SERVICE.stop()


# ---------------------------------------------------------------- Acceptance 1: set and read


def test_a1_post_dead_end_reply_shape(app):
    """Acceptance 1, Interface POST /api/label 200 shape, Rule 3 (note stripped), Rule 4 (set_by user)."""
    out = app.label(C, "dead_end", " dup of D ")
    assert set(out) >= {"ok", "id", "label", "outcome", "outcome_inherited", "previous", "event_id",
                        "dismissed_merges"}, out
    assert out["ok"] is True and out["id"] == C
    assert out["previous"] == "open"
    assert_label_obj(out["label"], "dead_end", "dup of D", "user")
    assert out["outcome"] == "dead_end" and out["outcome_inherited"] is False
    assert out["dismissed_merges"] == []
    assert isinstance(out["event_id"], int)


def test_a1_label_appears_everywhere(app):
    """Acceptance 1 + Interface "Where the label appears": sessions row, tree node, /api/thread, /api/session."""
    app.label(C, "dead_end", " dup of D ")
    places = {
        "sessions": app.session_row(C),
        "tree": app.tree_node(C),
        "thread": app.thread(C),
        "session": app.session(C),
    }
    for where, obj in places.items():
        for k in OUTCOME_KEYS:
            assert k in obj, (where, k)
        assert_label_obj(obj["label"], "dead_end", "dup of D", "user")
        assert obj["outcome"] == "dead_end", where
        assert obj["outcome_inherited"] is False, where
    # thread top level carries it beside fork, merges, usage
    assert {"fork", "merges", "usage"} <= set(places["thread"])


def test_a1_thread_outcomes_for_parent(app):
    """Acceptance 1 + Interface "Counts for parents": A's row and node count B, D open and C dead."""
    app.label(C, "dead_end", "dup of D")
    want = {"open": 2, "adopted": 0, "dead_end": 1}
    assert app.session_row(A)["thread_outcomes"] == want
    assert app.tree_node(A)["thread_outcomes"] == want
    # a leaf has zeros
    zero = {"open": 0, "adopted": 0, "dead_end": 0}
    assert app.session_row(D)["thread_outcomes"] == zero
    assert app.tree_node(D)["thread_outcomes"] == zero


def test_a1_every_row_and_node_carries_fields(app):
    """Interface: every /api/sessions row and every tree node carries label, outcome, outcome_inherited, thread_outcomes."""
    for r in app.rows():
        for k in OUTCOME_KEYS + ("thread_outcomes",):
            assert k in r, (r["id"], k)
        assert r["label"] is None and r["outcome"] == "open" and r["outcome_inherited"] is False
        assert set(r["thread_outcomes"]) == {"open", "adopted", "dead_end"}
    for n in app.tree()["nodes"]:
        for k in OUTCOME_KEYS + ("thread_outcomes",):
            assert k in n, (n["id"], k)
    assert app.session_row(A)["thread_outcomes"] == {"open": 3, "adopted": 0, "dead_end": 0}


def test_a1_get_label_and_second_event(app):
    """Acceptance 1 + Interface GET /api/label shape; Rule 1 (append-only, newest first)."""
    first = app.label(C, "dead_end", " dup of D ")
    g = app.get_label(C)
    assert set(g) >= {"id", "label", "outcome", "outcome_inherited", "inherited_from", "history"}, g
    assert g["id"] == C and g["outcome"] == "dead_end" and g["outcome_inherited"] is False
    assert g["inherited_from"] is None
    assert_label_obj(g["label"], "dead_end", "dup of D", "user")
    assert len(g["history"]) == 1
    ev = g["history"][0]
    assert set(ev) >= {"event_id", "label", "note", "set_by", "reason", "merge_id", "set_at"}, ev
    assert ev["event_id"] == first["event_id"] and ev["label"] == "dead_end" and ev["note"] == "dup of D"
    assert ev["set_by"] == "user" and ev["reason"] is None and ev["merge_id"] is None

    second = app.label(C, "adopted")
    assert second["previous"] == "dead_end"
    assert_label_obj(second["label"], "adopted", None, "user")
    assert second["outcome"] == "adopted"
    h = app.history(C)
    assert [e["event_id"] for e in h] == [second["event_id"], first["event_id"]]
    assert [e["label"] for e in h] == ["adopted", "dead_end"]
    assert app.session_row(C)["label"]["value"] == "adopted"
    assert app.session_row(A)["thread_outcomes"] == {"open": 2, "adopted": 1, "dead_end": 0}


def test_r1_same_value_again_appends(app):
    """Rule 1: setting the label to its current value again appends another event (the note may differ)."""
    app.label(C, "adopted", "first")
    out = app.label(C, "adopted", "second")
    assert out["previous"] == "adopted"
    h = app.history(C)
    assert len(h) == 2 and [e["note"] for e in h] == ["second", "first"]
    assert app.get_label(C)["label"]["note"] == "second"


# ---------------------------------------------------------------- Acceptance 2: open clears


def test_a2_open_clears_and_stores_null_note(app):
    """Acceptance 2, Rule 1 (latest open = no label), Rule 3 (note ignored with open)."""
    app.label(C, "dead_end", "x")
    out = app.label(C, "open", "x")
    assert out["label"] is None and out["outcome"] == "open" and out["outcome_inherited"] is False
    assert out["previous"] == "dead_end"
    h = app.history(C)
    assert len(h) == 2 and h[0]["label"] == "open" and h[0]["note"] is None
    row = app.session_row(C)
    assert row["label"] is None and row["outcome"] == "open"
    assert app.get_label(C)["label"] is None
    assert app.tree_node(C)["label"] is None


def test_r3_note_whitespace_only_is_null(app):
    """Rule 3: leading/trailing whitespace stripped; an empty string is null."""
    out = app.label(C, "adopted", "   \n ")
    assert out["label"]["note"] is None
    out = app.label(D, "dead_end", "")
    assert out["label"]["note"] is None
    assert app.history(D)[0]["note"] is None


# ---------------------------------------------------------------- Acceptance 3: inheritance


def test_a3_inheritance_two_levels(app):
    """Acceptance 3, Rule 2: grandchild inherits dead_end from C; own label wins; open falls back."""
    g = app.fork_grandchild()
    assert app.get_label(g)["outcome"] == "open"

    app.label(C, "dead_end")
    lg = app.get_label(g)
    assert lg["label"] is None and lg["outcome"] == "dead_end" and lg["outcome_inherited"] is True
    assert lg["inherited_from"] == C
    for where, obj in (("row", app.session_row(g)), ("node", app.tree_node(g)), ("thread", app.thread(g)),
                       ("session", app.session(g))):
        assert obj["label"] is None and obj["outcome"] == "dead_end" and obj["outcome_inherited"] is True, where

    out = app.label(g, "adopted")
    assert out["previous"] == "dead_end"
    assert out["outcome"] == "adopted" and out["outcome_inherited"] is False
    lg = app.get_label(g)
    assert lg["outcome"] == "adopted" and lg["outcome_inherited"] is False and lg["inherited_from"] is None

    out = app.label(g, "open")
    assert out["label"] is None and out["outcome"] == "dead_end" and out["outcome_inherited"] is True
    assert app.get_label(g)["inherited_from"] == C

    app.label(C, "open")
    lg = app.get_label(g)
    assert lg["outcome"] == "open" and lg["outcome_inherited"] is False and lg["inherited_from"] is None


def test_a3_root_label_propagates(app):
    """Acceptance 3 (labels on A propagate to C, D and the grandchild), Rule 7 (roots allowed)."""
    g = app.fork_grandchild()
    out = app.label(A, "dead_end", "abandon")
    assert out["outcome"] == "dead_end" and out["outcome_inherited"] is False
    for sid in (C, D, B, g):
        lab = app.get_label(sid)
        assert lab["outcome"] == "dead_end" and lab["outcome_inherited"] is True, sid
        assert lab["label"] is None, sid
    # nearest dead-end ancestor
    assert app.get_label(C)["inherited_from"] == A
    assert app.get_label(g)["inherited_from"] == A
    assert app.session_row(A)["thread_outcomes"] == {"open": 0, "adopted": 0, "dead_end": 3}
    # nearest: C also dead_end -> grandchild names C
    app.label(C, "dead_end")
    assert app.get_label(g)["inherited_from"] == C


def test_r2_adopted_does_not_propagate(app):
    """Rule 2: `adopted` does not propagate."""
    g = app.fork_grandchild()
    app.label(C, "adopted")
    lg = app.get_label(g)
    assert lg["outcome"] == "open" and lg["outcome_inherited"] is False and lg["inherited_from"] is None
    app.label(A, "adopted")
    assert app.get_label(D)["outcome"] == "open"


def test_r2_own_adopted_beats_dead_end_parent(app):
    """Rule 2: an adopted thread under a dead-end parent is adopted (own label wins)."""
    app.label(D, "adopted", "kept")
    app.label(A, "dead_end")
    lab = app.get_label(D)
    assert lab["outcome"] == "adopted" and lab["outcome_inherited"] is False and lab["inherited_from"] is None
    assert app.session_row(D)["outcome"] == "adopted"
    assert app.session_row(A)["thread_outcomes"] == {"open": 0, "adopted": 1, "dead_end": 2}


def test_a3_thread_outcomes_direct_children_only(app):
    """Interface "Counts for parents": only direct children, by effective outcome (inherited counts)."""
    g = app.fork_grandchild()
    app.label(C, "dead_end")
    assert app.session_row(C)["thread_outcomes"] == {"open": 0, "adopted": 0, "dead_end": 1}
    assert app.tree_node(C)["thread_outcomes"] == {"open": 0, "adopted": 0, "dead_end": 1}
    # the grandchild is not counted under A
    assert app.session_row(A)["thread_outcomes"] == {"open": 2, "adopted": 0, "dead_end": 1}
    app.label(g, "adopted")
    assert app.session_row(C)["thread_outcomes"] == {"open": 0, "adopted": 1, "dead_end": 0}


def test_chips_carry_outcome(app):
    """Interface: thread chips (`forks` of /api/session and /api/thread) carry `outcome`."""
    g = app.fork_grandchild()
    app.label(C, "dead_end")
    app.label(D, "adopted")
    chips = {c["id"]: c for c in app.session(A)["forks"]}
    assert C in chips and D in chips, list(chips)
    assert chips[C]["outcome"] == "dead_end" and chips[D]["outcome"] == "adopted"
    tchips = {c["id"]: c for c in app.thread(C)["forks"]}
    assert g in tchips and tchips[g]["outcome"] == "dead_end"   # inherited
    schips = {c["id"]: c for c in app.session(C)["forks"]}
    assert g in schips and schips[g]["outcome"] == "dead_end"
    app.label(C, "open")
    assert {c["id"]: c for c in app.thread(C)["forks"]}[g]["outcome"] == "open"


# ---------------------------------------------------------------- Acceptance 4: dead end dismisses merges


def test_a4_dead_end_dismisses_pending_merge(app):
    """Acceptance 4, Rule 5: dismissed in the same reply, listed dismissed with dismissed_at, nothing delivered."""
    mid = app.merge(C)
    assert app.session_row(A)["merges"]["pending"] == 1
    out = app.label(C, "dead_end")
    assert out["dismissed_merges"] == [mid]
    ms = app.merges(A)
    assert ms["pending"] == []
    d = [x for x in ms["dismissed"] if x["merge_id"] == mid]
    assert d and d[0]["status"] == "dismissed" and d[0]["dismissed_at"] is not None
    assert app.session_row(A)["merges"]["pending"] == 0
    assert app.tree_node(A)["merges"]["pending"] == 0
    out = app.cont(A, "plain question")
    assert out["merged"] == []
    assert last_text(app.wait_session(A)["messages"], "user") == "plain question"


def test_a4_used_merge_untouched_by_dead_end(app):
    """Acceptance 4 (a merge already used is untouched), Rule 5 (other states untouched)."""
    mid = app.merge(C)
    out = app.cont(A, "go")
    assert out["merged"] == [mid]
    used_before = [x for x in app.merges(A)["used"] if x["merge_id"] == mid][0]
    out = app.label(C, "dead_end")
    assert out["dismissed_merges"] == []
    ms = app.merges(A)
    used_after = [x for x in ms["used"] if x["merge_id"] == mid]
    assert used_after and used_after[0]["status"] == "used"
    assert used_after[0]["used_at"] == used_before["used_at"] and used_after[0]["dismissed_at"] is None
    assert ms["dismissed"] == []


def test_r5_adopted_and_open_dismiss_nothing(app):
    """Rule 5: `adopted` and `open` dismiss nothing."""
    mid = app.merge(C)
    assert app.label(C, "adopted")["dismissed_merges"] == []
    assert app.label(C, "open")["dismissed_merges"] == []
    assert [x["merge_id"] for x in app.merges(A)["pending"]] == [mid]


def test_r5_only_the_labelled_sessions_merges(app):
    """Rule 5: only pending merges whose thread_session_id is the labelled session; not D's, not the
    parent's incoming merges, not descendants' merges (they merely inherit the outcome)."""
    mc = app.merge(C)
    md = app.merge(D)
    out = app.label(D, "dead_end")
    assert out["dismissed_merges"] == [md]
    assert [x["merge_id"] for x in app.merges(A)["pending"]] == [mc]
    # labelling the parent A dead_end does not dismiss merges *into* A
    out = app.label(A, "dead_end")
    assert out["dismissed_merges"] == []
    assert [x["merge_id"] for x in app.merges(A)["pending"]] == [mc]


def test_r5_grandchild_merge_not_dismissed_by_parent_dead_end(app):
    """Rule 5: a descendant's merge (thread_session_id = grandchild) survives labelling C dead_end."""
    g = app.fork_grandchild()
    mg = app.merge(g)
    out = app.label(C, "dead_end")
    assert out["dismissed_merges"] == []
    assert [x["merge_id"] for x in app.merges(C)["pending"]] == [mg]


def test_r5_nested_thread_dead_end_dismisses_its_merge(app):
    """Rule 5 on a nested thread: the grandchild's pending merge into C is dismissed by labelling the
    grandchild dead_end, and C's thread `merges` object reflects it immediately."""
    g = app.fork_grandchild()
    mg = app.merge(g)
    out = app.label(g, "dead_end")
    assert out["dismissed_merges"] == [mg]
    assert app.merges(C)["pending"] == []
    assert app.thread(C)["merges"]["pending"] == 0       # the merges object reflects it immediately


# ---------------------------------------------------------------- Acceptance 5: merge adopts


def test_a5_merge_used_writes_auto_adopted(app):
    """Acceptance 5, Rule 4, Interface "Merge hook": continue on A consumes C's merge -> auto adopted."""
    mid = app.merge(C)
    out = app.cont(A, "use it")
    assert out["merged"] == [mid]
    g = app.get_label(C)
    assert_label_obj(g["label"], "adopted", None, "auto")
    assert g["outcome"] == "adopted" and g["outcome_inherited"] is False
    assert len(g["history"]) == 1
    ev = g["history"][0]
    assert ev["label"] == "adopted" and ev["set_by"] == "auto" and ev["reason"] == "merge_used"
    assert ev["merge_id"] == mid
    row = app.session_row(C)
    assert row["label"]["value"] == "adopted" and row["label"]["set_by"] == "auto" and row["outcome"] == "adopted"
    node = app.tree_node(C)
    assert node["label"]["value"] == "adopted" and node["label"]["set_by"] == "auto"
    assert app.session_row(A)["thread_outcomes"]["adopted"] == 1


def test_a5_user_dead_end_first_nothing_changes(app):
    """Acceptance 5: C labelled dead_end by the user first -> merge dismissed, nothing sent, nothing changes."""
    mid = app.merge(C)
    app.label(C, "dead_end", "no")
    out = app.cont(A, "after dead end")
    assert out["merged"] == []
    g = app.get_label(C)
    assert len(g["history"]) == 1
    assert_label_obj(g["label"], "dead_end", "no", "user")
    assert [x["merge_id"] for x in app.merges(A)["dismissed"]] == [mid]


def test_a5_user_adopted_first_no_auto_event(app):
    """Acceptance 5, Rule 4: user labels C adopted with a note before the merge is used -> no auto event."""
    mid = app.merge(C)
    app.label(C, "adopted", "taken by hand")
    out = app.cont(A, "use it")
    assert out["merged"] == [mid]
    g = app.get_label(C)
    assert len(g["history"]) == 1
    assert_label_obj(g["label"], "adopted", "taken by hand", "user")


def test_a5_second_auto_event_after_earlier_auto(app):
    """Acceptance 5, Rule 4: an earlier auto adopted and a new merge used -> a second auto event."""
    m1 = app.merge(C)
    app.cont(A, "first")
    m2 = app.merge(C)
    assert m2 != m1
    out = app.cont(A, "second")
    assert out["merged"] == [m2]
    h = app.history(C)
    assert len(h) == 2
    assert [e["merge_id"] for e in h] == [m2, m1]
    assert all(e["set_by"] == "auto" and e["reason"] == "merge_used" and e["label"] == "adopted" for e in h)


def test_r4_auto_event_after_user_open(app):
    """Rule 4: an auto event is made when the latest event is `open` (even a user's open)."""
    app.label(C, "dead_end")
    app.label(C, "open")
    mid = app.merge(C)
    app.cont(A, "use")
    h = app.history(C)
    assert len(h) == 3 and h[0]["set_by"] == "auto" and h[0]["merge_id"] == mid
    assert app.get_label(C)["outcome"] == "adopted"


def test_r4_user_event_replaces_auto(app):
    """Rule 4: a later user event replaces the auto one like any other; history keeps both."""
    app.merge(C)
    app.cont(A, "use")
    out = app.label(C, "dead_end", "on reflection")
    assert out["previous"] == "adopted"
    h = app.history(C)
    assert [e["set_by"] for e in h] == ["user", "auto"]
    assert app.get_label(C)["label"]["set_by"] == "user"


def test_r4_user_dead_end_blocks_auto_on_later_merge(app):
    """Rule 4: user's latest dead_end (not open/auto) -> a merge created afterwards and used writes no auto event."""
    app.label(C, "dead_end")
    st, m = app.post("/api/merge", {"id": C, "mode": "verbatim"})
    if st != 200:
        pytest.skip("merge of a dead end refused (spec is silent on creating merges after the label)")
    app.cont(A, "use")
    h = app.history(C)
    assert len(h) == 1 and h[0]["label"] == "dead_end" and h[0]["set_by"] == "user"


def test_a5_thread_ask_hook_on_inherited_dead_end(app):
    """Interface "Merge hook" via POST /api/thread/ask; Rule 4 (latest event absent -> auto) and Rule 2
    (own auto adopted beats the inherited dead_end)."""
    g = app.fork_grandchild()
    mg = app.merge(g)
    app.label(A, "dead_end")                       # g inherits dead_end, has no event of its own
    assert app.get_label(g)["outcome"] == "dead_end"
    st, out = app.post("/api/thread/ask", {"id": C, "question": "deeper?"})
    assert st == 200 and out["merged"] == [mg], (st, out)
    app.wait_thread(C)
    lg = app.get_label(g)
    assert lg["outcome"] == "adopted" and lg["outcome_inherited"] is False
    assert lg["history"][0]["set_by"] == "auto" and lg["history"][0]["merge_id"] == mg


# ---------------------------------------------------------------- Acceptance 6: validation


def _snapshot(app):
    return {"C": app.history(C), "A": app.history(A),
            "pending": [x["merge_id"] for x in app.merges(A)["pending"]]}


def test_a6_missing_or_bad_id(app):
    """Acceptance 6, Interface: missing id / non-UUID id -> 400 "id is required"; unknown UUID -> 404."""
    app.merge(C)
    before = _snapshot(app)
    for body in ({"label": "dead_end"}, {"id": "", "label": "dead_end"}, {"id": "not-a-uuid", "label": "dead_end"},
                 {"id": 42, "label": "dead_end"}):
        st, out = app.post("/api/label", body)
        assert st == 400 and err(out) == ERR_ID, (body, st, out)
    st, out = app.post("/api/label", {"id": UNKNOWN, "label": "dead_end"})
    assert st == 404 and err(out) == ERR_UNKNOWN, (st, out)
    assert _snapshot(app) == before


def test_a6_bad_label(app):
    """Acceptance 6: label missing, "parked", or another value -> 400 with the verbatim message; nothing written."""
    app.merge(C)
    before = _snapshot(app)
    for body in ({"id": C}, {"id": C, "label": "parked"}, {"id": C, "label": None}, {"id": C, "label": "DEAD_END"},
                 {"id": C, "label": ""}, {"id": C, "label": ["dead_end"]}):
        st, out = app.post("/api/label", body)
        assert st == 400 and err(out) == ERR_LABEL, (body, st, out)
    assert _snapshot(app) == before


def test_a6_bad_note(app):
    """Acceptance 6, Rule 3: note of 501 chars or a number -> 400; a dead_end with a bad note dismisses nothing."""
    app.merge(C)
    before = _snapshot(app)
    for note in ("x" * 501, 7, ["a"], {"a": 1}, True):
        st, out = app.post("/api/label", {"id": C, "label": "dead_end", "note": note})
        assert st == 400 and err(out) == ERR_NOTE, (note, st, out)
    assert _snapshot(app) == before
    assert app.session_row(A)["merges"]["pending"] == 1


def test_a6_500_chars_accepted_and_length_after_strip(app):
    """Acceptance 6 (500 chars accepted), Rule 3 (length counted after stripping)."""
    out = app.label(C, "adopted", "y" * 500)
    assert out["label"]["note"] == "y" * 500
    out = app.label(D, "dead_end", "   " + "z" * 500 + "  \n")
    assert out["label"]["note"] == "z" * 500
    assert app.history(D)[0]["note"] == "z" * 500


def test_a6_body_not_a_json_object(app):
    """Acceptance 6: a body that is not a JSON object -> 400, nothing written."""
    before = _snapshot(app)
    for raw in (b"[1, 2]", b'"dead_end"', b"not json", b"null"):
        st, out = app.post_raw("/api/label", raw)
        assert st == 400, (raw, st, out)
    assert _snapshot(app) == before


def test_a6_get_label_errors(app):
    """Interface GET /api/label: 400 / 404 as for POST."""
    st, out = app.get("/api/label")
    assert st == 400 and err(out) == ERR_ID, (st, out)
    st, out = app.get("/api/label?id=garbage")
    assert st == 400 and err(out) == ERR_ID, (st, out)
    st, out = app.get("/api/label?id=" + UNKNOWN)
    assert st == 404 and err(out) == ERR_UNKNOWN, (st, out)


def test_a6_get_label_unlabelled(app):
    """Rule 1 / Interface: a session with no event -> label null, outcome open, empty history."""
    g = app.get_label(D)
    assert g["id"] == D and g["label"] is None and g["outcome"] == "open"
    assert g["outcome_inherited"] is False and g["inherited_from"] is None and g["history"] == []


# ---------------------------------------------------------------- Rule 7: any session


def test_r7_detected_fork_and_root(app):
    """Rule 7: a detected fork (B, no app fork row of its own making) and a root (A) can be labelled."""
    out = app.label(B, "dead_end", "detected")
    assert out["outcome"] == "dead_end"
    assert app.session_row(B)["outcome"] == "dead_end"
    assert app.tree_node(B)["label"]["value"] == "dead_end"
    out = app.label(A, "adopted")
    assert out["outcome"] == "adopted"
    assert app.session_row(A)["label"]["value"] == "adopted"
    assert app.session(A)["outcome"] == "adopted"
    # adopted root does not propagate to B, whose own label stays
    assert app.get_label(B)["outcome"] == "dead_end"


# ---------------------------------------------------------------- Acceptance 7 / Rule 6: no side effects


def _claude_dir_state(root):
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def test_a7_no_side_effects(app):
    """Acceptance 7, Rule 6: no change to ordering fields, sidebar order, titles, tree children order,
    transcript sizes, run rows, or anything in ~/.claude."""
    g = app.fork_grandchild()                      # creates a run row and a 3-level family
    app.wait_thread(g)
    rows_before = app.rows()
    tree_before = app.tree()["nodes"]
    sizes_before = {s: os.path.getsize(app.env.path(s)) for s in (A, C, D)}
    claude_before = _claude_dir_state(str(app.env.claude))
    db = app.db()
    try:
        runs_before = db.execute("SELECT * FROM run ORDER BY 1").fetchall()
    finally:
        db.close()
    assert runs_before, "the fork should have left a run row"

    app.label(C, "dead_end", "n")
    app.label(D, "adopted")
    app.label(g, "adopted")
    app.label(A, "dead_end")
    app.label(B, "open")

    rows_after = app.rows()
    assert [r["id"] for r in rows_after] == [r["id"] for r in rows_before]
    ba = {r["id"]: r for r in rows_before}
    for r in rows_after:
        b = ba[r["id"]]
        for k in ("last_interacted_at", "effective_last_interacted_at", "title", "mtime"):
            assert r[k] == b[k], (r["id"], k, b[k], r[k])
    tree_after = app.tree()["nodes"]
    assert [n["id"] for n in tree_after] == [n["id"] for n in tree_before]
    tb = {n["id"]: n for n in tree_before}
    for n in tree_after:
        for k in ("children", "title", "last_interacted_at", "effective_last_interacted_at", "running"):
            assert n[k] == tb[n["id"]][k], (n["id"], k)
    assert {s: os.path.getsize(app.env.path(s)) for s in (A, C, D)} == sizes_before
    assert _claude_dir_state(str(app.env.claude)) == claude_before
    db = app.db()
    try:
        assert db.execute("SELECT * FROM run ORDER BY 1").fetchall() == runs_before
    finally:
        db.close()
    assert not app.session_row(A)["running"]


# ---------------------------------------------------------------- Acceptance 8: schema


def test_a8_user_version_and_table(app):
    """Acceptance 8, Data: user_version >= 10 (0011 came later); session_label_event STRICT with the specified columns and index."""
    db = app.db()
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] >= 10
        cols = [r[1] for r in db.execute("PRAGMA table_info(session_label_event)")]
        assert cols == ["event_id", "session_id", "label", "note", "set_by", "reason", "merge_id", "set_at"], cols
        info = {r[1]: r for r in db.execute("PRAGMA table_info(session_label_event)")}
        assert info["event_id"][5] == 1                   # primary key
        assert info["session_id"][3] == 1 and info["label"][3] == 1 and info["set_by"][3] == 1 and info["set_at"][3] == 1
        assert info["note"][3] == 0 and info["reason"][3] == 0 and info["merge_id"][3] == 0
        sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='session_label_event'").fetchone()[0]
        assert "STRICT" in sql.upper()
        idx = db.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='session_label_event_session'"
                         ).fetchone()
        assert idx is not None
        idx_cols = [r[2] for r in db.execute("PRAGMA index_info(session_label_event_session)")]
        assert idx_cols == ["session_id", "event_id"]
    finally:
        db.close()


@pytest.mark.parametrize("values", [
    ("open", "a note", "user", None, None),          # CHECK (label <> 'open' OR note IS NULL)
    ("adopted", None, "auto", None, None),           # auto without reason
    ("adopted", None, "user", "merge_used", None),   # user with reason
    ("parked", None, "user", None, None),            # label CHECK
    ("adopted", None, "robot", None, None),          # set_by CHECK
    ("adopted", "n" * 501, "user", None, None),      # note length CHECK
    ("adopted", None, "user", None, "not-an-int"),   # STRICT: merge_id must be INTEGER
])
def test_a8_check_constraints_reject(app, values):
    """Acceptance 8, Data: the CHECK constraints (and STRICT typing) reject invalid rows."""
    db = app.db()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO session_label_event (session_id, label, note, set_by, reason, merge_id) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (C,) + values)
        db.rollback()
        assert db.execute("SELECT count(*) FROM session_label_event").fetchone()[0] == 0
    finally:
        db.close()


def test_a8_view_latest_event_and_set_at_default(app):
    """Acceptance 8, Data: v_session_label shows the latest event per session (two events -> the second);
    set_at defaults to an ISO timestamp."""
    e1 = app.label(C, "dead_end", "one")["event_id"]
    e2 = app.label(C, "adopted", "two")["event_id"]
    e3 = app.label(D, "dead_end")["event_id"]
    assert e1 < e2
    db = app.db()
    try:
        db.row_factory = sqlite3.Row
        rows = {r["session_id"]: dict(r) for r in db.execute("SELECT * FROM v_session_label")}
        assert set(rows) == {C, D}
        assert set(rows[C]) >= {"event_id", "session_id", "label", "note", "set_by", "reason", "merge_id", "set_at"}
        assert rows[C]["event_id"] == e2 and rows[C]["label"] == "adopted" and rows[C]["note"] == "two"
        assert rows[C]["set_by"] == "user" and rows[C]["reason"] is None and rows[C]["merge_id"] is None
        assert rows[D]["event_id"] == e3 and rows[D]["label"] == "dead_end"
        raw = db.execute("SELECT event_id, label, note, set_by, set_at FROM session_label_event ORDER BY event_id"
                         ).fetchall()
        assert [r["event_id"] for r in raw] == [e1, e2, e3]
        assert raw[0]["note"] == "one" and raw[0]["set_by"] == "user"
        assert raw[0]["set_at"].endswith("Z") and "T" in raw[0]["set_at"]
    finally:
        db.close()


def test_a8_auto_row_in_table(app):
    """Data / Rule 4: the merge hook's row has set_by 'auto', reason 'merge_used' and the merge id."""
    mid = app.merge(C)
    app.cont(A, "use")
    db = app.db()
    try:
        rows = db.execute("SELECT session_id, label, note, set_by, reason, merge_id FROM session_label_event").fetchall()
        assert rows == [(C, "adopted", None, "auto", "merge_used", mid)]
        st = db.execute("SELECT status FROM merge WHERE merge_id = ?", (mid,)).fetchone()[0]
        assert st == "used"
    finally:
        db.close()


def test_a8_dismissal_in_db(app):
    """Rule 5 / Acceptance 4: the merge row is `dismissed` with dismissed_at, alongside the event."""
    mid = app.merge(C)
    app.label(C, "dead_end")
    db = app.db()
    try:
        st, at = db.execute("SELECT status, dismissed_at FROM merge WHERE merge_id = ?", (mid,)).fetchone()
        assert st == "dismissed" and at is not None
        assert db.execute("SELECT count(*) FROM session_label_event WHERE session_id = ?", (C,)).fetchone()[0] == 1
    finally:
        db.close()


def test_a8_v_app_tables(app):
    """Acceptance 8, Data: v_app_tables includes session_label_event."""
    db = app.db()
    try:
        names = {r[0] for r in db.execute("SELECT name FROM v_app_tables")}
        assert "session_label_event" in names
    finally:
        db.close()


def test_a8_export_includes_table(app):
    """Acceptance 8, Interface: `python -m forks export` output includes session_label_event (with the rows)."""
    ev = app.label(C, "dead_end", "exported")["event_id"]
    out = os.path.join(str(app.env.tmp), "export.json")
    r = subprocess.run([sys.executable, "-m", "forks", "export", out], cwd=REPO, env=os.environ.copy(),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    with open(out, encoding="utf-8") as f:
        text = f.read()
    assert "session_label_event" in text
    data = json.loads(text)
    tables = data.get("tables", data)
    assert "session_label_event" in tables
    dumped = json.dumps(tables["session_label_event"])
    assert C in dumped and "exported" in dumped and str(ev) in dumped


def test_a8_purge_still_runs(app):
    """Interface: purge still runs (`python -m forks purge` lists without error)."""
    app.label(C, "dead_end")
    r = subprocess.run([sys.executable, "-m", "forks", "purge"], cwd=REPO, env=os.environ.copy(),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    json.loads(r.stdout)


# ---------------------------------------------------------------- Acceptance 9: health


def test_a9_health_migrations(app):
    """Acceptance 9, Interface: /api/health keeps working and its migrations include 0010.outcome-labels (0011 came later)."""
    app.label(C, "dead_end")
    st, h = app.get("/api/health")
    assert st == 200 and h["ok"] is True, h
    assert "0010.outcome-labels" in h["migrations"] and h["migrations"][-1] == "0013.attention-inbox", h["migrations"]
