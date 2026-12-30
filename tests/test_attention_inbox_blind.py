"""Blind (black-box) suite for "Attention inbox", written from docs/features/attention-inbox.md and
docs/features/review-fixes.md alone.

The author did not read the implementation. Everything goes through the HTTP API of a server started
in-process, with the helpers of the permission-approval and commit-link blind suites. The database is
touched directly only to age or flip rows of documented tables, and to check `inbox_dismissal`. Each test
cites its clause; the readings assumed where the spec is open are in docs/features/attention-inbox.test-plan.md.
"""
import datetime as dt
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

import pytest

from conftest import A, B, C, D, REPO
from test_commit_link_blind import Repo, Session, g  # noqa: F401 (g is a fixture)
from test_permission_approval_blind import (App, bash, edit, err, free_port, poll, server_process, start_server,
                                            use_plans)

UNKNOWN = "99999999-9999-4999-8999-999999999999"
KINDS = ("approval", "failed", "denied", "merge", "finished", "unshipped")
RUN_KINDS = {"failed", "denied", "finished"}
DISMISSABLE = RUN_KINDS | {"unshipped"}
NONE = dict.fromkeys(KINDS, 0)
ITEM_KEYS = {"kind", "session_id", "root_id", "parent_id", "title", "project", "at", "count", "detail", "dismissable",
             "files"}
HOUR, DAY = 3600, 86400
DENIAL = "Claude requested permissions to read from /x/y.log, but you haven't granted it yet."


def iso(epoch):
    at = dt.datetime.fromtimestamp(epoch, dt.timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (at.microsecond // 1000)


def epoch(value):
    if isinstance(value, (int, float)):
        return value
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def utc(seconds_ago=0):
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds_ago)


def near(a, b):
    return abs(a - b) < 0.0015


class Transcript(Session):
    """A Session whose save() appends, so it also works on a transcript the fake CLI writes to."""
    saved = 0

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            for line in self.lines[self.saved:]:
                f.write(json.dumps(line) + "\n")
        self.saved = len(self.lines)
        return self


class Inbox(App):
    def read(self):
        """GET /api/inbox, with every invariant the spec puts on any answer checked."""
        body = self.ok(self.get("/api/inbox"))
        assert set(body) >= {"count", "counts", "items"}, body
        items, counts = body["items"], body["counts"]
        assert set(counts) == set(KINDS), counts
        assert body["count"] == sum(counts.values()), body
        assert len(items) == min(200, body["count"])
        for i in items:
            assert set(i) >= ITEM_KEYS, ITEM_KEYS - set(i)
            assert i["dismissable"] is (i["kind"] in DISMISSABLE), i
            assert isinstance(i["at"], (int, float)) and isinstance(i["detail"], str), i
            assert i["kind"] == "unshipped" or i["files"] == [], i
        assert len({(i["session_id"], i["kind"]) for i in items}) == len(items)
        run_items = [i["session_id"] for i in items if i["kind"] in RUN_KINDS]
        assert len(run_items) == len(set(run_items)), "more than one of failed / denied / finished for a session"
        assert items == sorted(items, key=lambda i: (KINDS.index(i["kind"]), -i["at"], i["session_id"]))
        if body["count"] <= 200:
            assert counts == {k: sum(i["kind"] == k for i in items) for k in KINDS}
        return body

    def items(self, sid=None):
        return [i for i in self.read()["items"] if sid is None or i["session_id"] == sid]

    def kinds(self, sid):
        return [i["kind"] for i in self.items(sid)]

    def item(self, sid, kind):
        found = [i for i in self.items(sid) if i["kind"] == kind]
        assert len(found) == 1, (kind, self.read())
        return found[0]

    def dismiss(self, sid, kind):
        return self.dismissed({"session_id": sid, "kind": kind})

    def dismissed(self, body):
        out = self.ok(self.post("/api/inbox/dismiss", body))
        assert out["ok"] is True and out["count"] == self.read()["count"], out
        return out

    def view(self, sid, kind="main"):
        return self.ok(self.post("/api/view", {"id": sid, "kind": kind}))

    def row(self, sid):
        return next(r for r in self.ok(self.get("/api/sessions")) if r["id"] == sid)

    def node(self, sid):
        return next(n for n in self.ok(self.get("/api/tree?id=" + sid))["nodes"] if n["id"] == sid)

    def assert_identity(self, item, root, parent):
        row = self.row(item["session_id"])
        assert (item["title"], item["project"]) == (row["title"], row["project"])
        assert (item["root_id"], item["parent_id"]) == (root, parent)
        assert row["rootSessionId"] == root and self.node(item["session_id"])["parent_id"] == parent

    def ingest(self):
        self.ok(self.post("/api/ingest", {}))

    def finish(self, sid, *steps):
        """A prompted run on `sid` that ended without waiting for the user."""
        return self.wait_run(self.ask(sid, *steps))

    def fail(self, sid, monkeypatch, *steps):
        monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
        run = self.finish(sid, *steps)
        monkeypatch.delenv("FAKE_CLAUDE_EXIT")
        assert run["status"] == "failed"
        return run

    def deny_by_cli(self, sid, times=1):
        """A run whose transcript got the CLI's own denials while it ran."""
        run_id = self.ask(sid, bash("held"))
        request = self.one_pending(sid)
        with open(self.env.path(sid), "a", encoding="utf-8") as f:
            for n in range(times):
                f.write(json.dumps({
                    "type": "user", "uuid": "deny-%s-%d-%d" % (sid[:4], run_id, n), "parentUuid": None, "sessionId": sid,
                    "timestamp": iso(time.time()), "message": {"role": "user", "content": [{
                        "type": "tool_result", "tool_use_id": "toolu_x", "content": DENIAL, "is_error": True}]}}) + "\n")
        self.answer(request, "allow")
        run = self.wait_run(run_id)
        assert self.ok(self.get("/api/session?id=" + sid))["deniedCount"] == times
        return run

    def merge(self, thread):
        return self.ok(self.post("/api/merge", {"id": thread}))["merge_id"]

    def label(self, sid, label):
        self.ok(self.post("/api/label", {"id": sid, "label": label}))

    def unshipped(self, sid):
        return self.ok(self.get("/api/commits?unshipped=" + sid))["edits"]

    def wait_unshipped(self, sid, n):
        poll(lambda: len(self.unshipped(sid)) == n, "%d unshipped edits" % n)

    def sql(self, statement, *args):
        c = sqlite3.connect(os.path.join(str(self.env.home), "forks.db"), timeout=20)
        c.row_factory = sqlite3.Row
        try:
            with c:
                return c.execute(statement, args).fetchall()
        finally:
            c.close()

    def end_run_at(self, run_id, at):
        self.sql("UPDATE run SET started_at = ?, ended_at = ? WHERE run_id = ?", iso(at - 60), iso(at), run_id)

    def set_run(self, run_id, status, result_status):
        self.sql("UPDATE run SET status = ?, result_status = ?, exit_code = ? WHERE run_id = ?", status, result_status,
                 0 if status == "succeeded" else 1, run_id)

    def dismissals(self):
        return {(r["session_id"], r["kind"]): r["dismissed_at"]
                for r in self.sql("SELECT session_id, kind, dismissed_at FROM inbox_dismissal")}

    def started_key(self):
        """The `inbox_started` row as (value, updated_at), or None."""
        rows = self.sql("SELECT value_json, updated_at FROM app_setting WHERE key = 'inbox_started'")
        return (json.loads(rows[0]["value_json"]), rows[0]["updated_at"]) if rows else None

    def forget_start(self):
        self.sql("DELETE FROM app_setting WHERE key = 'inbox_started'")

    def restart(self, monkeypatch, while_stopped=lambda: None):
        self.stop()
        while_stopped()
        self.base, self.stop = start_server(monkeypatch)


@pytest.fixture
def app(env, g, monkeypatch):  # noqa: F811
    base, stop = start_server(monkeypatch)
    app = Inbox(env, base)
    app.stop = stop
    use_plans(monkeypatch, app)
    try:
        yield app
    finally:
        try:
            app.finish_everything()
        finally:
            app.stop()


@pytest.fixture
def repo(tmp_path, g):  # noqa: F811
    r = Repo(tmp_path / "repo")
    r.write("seed.txt", "seed\n")
    r.commit("seed", date=utc(30 * DAY))
    return r


@pytest.fixture
def outside(tmp_path):
    """A directory in no git repository; `outside("a/b")` is a path below it."""
    root = os.path.realpath(str(tmp_path / "outside"))
    os.makedirs(root)
    parents = [root]
    while parents[-1] != os.path.dirname(parents[-1]):
        parents.append(os.path.dirname(parents[-1]))
    assert not [d for d in parents if os.path.lexists(os.path.join(d, ".git"))], "precondition: no repository above"
    return lambda path: os.path.join(root, path)


def edited(app, repo, *ages_and_paths, start_age=3 * HOUR, prompt="Please change the code"):
    """A session with one Edit per (seconds ago, repo-relative or absolute path), ingested and listed as unshipped."""
    s = Transcript(app.env, repo.path, utc(start_age), prompt=prompt)
    for n, (age, path) in enumerate(ages_and_paths):
        s.edit(repo.p(path), "old %d" % n, "new text %d of %s" % (n, path), utc(age))
    s.reply("Edited.", utc(min(age for age, _ in ages_and_paths)))
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, len(ages_and_paths))
    return s


def assert_unshipped_matches(app, sid, outside=()):
    """The table row of `unshipped` against what GET /api/commits?unshipped= lists, less the files named as `outside`
    any repository (fix 1)."""
    listed = app.unshipped(sid)
    assert set(outside) <= {e["file_path"] for e in listed}, "GET /api/commits?unshipped= still lists them"
    edits = sorted((e for e in listed if e["file_path"] not in outside), key=lambda e: epoch(e["called_at"]), reverse=True)
    item = app.item(sid, "unshipped")
    paths = list(dict.fromkeys(e["file_path"] for e in edits))
    assert item["count"] == len(edits) and near(item["at"], epoch(edits[0]["called_at"]))
    assert item["files"] == paths[:5]
    assert item["detail"] == "%d edit%s in %d file%s not in any commit" % (
        len(edits), "" if len(edits) == 1 else "s", len(paths), "" if len(paths) == 1 else "s")
    return item


# ---------------------------------------------------------------- Acceptance 1


def test_a1_empty_state(app):
    """Acceptance 1, Interface: count 0, all six keys, no items (the fixture has sessions but nothing to attend to)."""
    assert app.ok(app.get("/api/inbox")) == {"count": 0, "counts": NONE, "items": []}


# ---------------------------------------------------------------- Acceptance 2: finished


def test_a2_finished_item(app):
    """Acceptance 2, table row `finished`, Item: every field; the view removes it; a later run brings a new one."""
    run = app.finish(D)
    item = app.item(D, "finished")
    assert app.kinds(D) == ["finished"] and app.read()["counts"] == {**NONE, "finished": 1}
    assert near(item["at"], epoch(run["ended_at"])) and item["count"] == 1
    assert item["detail"] == app.node(D)["last_message_preview"] and item["detail"].startswith("FAKE REPLY to:")
    assert item["dismissable"] is True and item["files"] == []
    app.assert_identity(item, root=A, parent=A)
    app.view(D)
    assert app.items() == []
    later = app.finish(D)
    assert near(app.item(D, "finished")["at"], epoch(later["ended_at"]))


def test_a2_finished_on_a_root_and_a_nested_fork(app):
    """Item: `parent_id` null for a root; `root_id` is the root of the family, not the parent."""
    app.finish(A)
    nested = app.fork(C)
    app.wait_run(app.ok(app.get("/api/runs?session_id=" + nested))[0]["run_id"])
    app.assert_identity(app.item(A, "finished"), root=A, parent=None)
    app.assert_identity(app.item(nested, "finished"), root=A, parent=C)
    assert app.items(C) == [] and app.read()["count"] == 2


def test_new_session_run_is_a_prompted_run(app):
    """Items: a session started from the app is its own root."""
    new = app.new(app.env.cwd)
    app.wait_run(new["run_id"])
    app.ingest()
    app.assert_identity(app.item(new["id"], "finished"), root=new["id"], parent=None)


@pytest.mark.parametrize("kind", ["main", "thread"])
def test_seen_by_either_view_kind(app, kind):
    """"Seen" means a `view_event` of the session (either kind); a view of another session does not count."""
    app.finish(D)
    app.view(A, kind)
    app.view(C, kind)
    assert app.kinds(D) == ["finished"]
    app.view(D, kind)
    assert app.kinds(D) == []


def test_reading_a_session_is_not_seeing_it(app):
    """Interface: "A view of a session is what marks its run as seen": the GETs do not."""
    app.finish(D)
    app.places(D)
    assert app.kinds(D) == ["finished"]


def test_view_before_the_run_ended_does_not_count(app):
    """"at or after the run's `ended_at`": viewed while the run waited, unseen once it ended."""
    app.view(D)
    run_id = app.ask(D, bash("ls"))
    request = app.one_pending()
    app.view(D)
    app.answer(request, "allow")
    app.wait_run(run_id)
    assert app.kinds(D) == ["finished"]


def test_view_at_exactly_ended_at_is_seen(app):
    """"at or after": the boundary, to the millisecond."""
    ended = time.time() - 60
    app.end_run_at(app.finish(D)["run_id"], ended)
    app.view(D)
    app.sql("UPDATE view_event SET viewed_at = ? WHERE session_id = ?", iso(ended - 0.002), D)
    assert app.kinds(D) == ["finished"]
    app.sql("UPDATE view_event SET viewed_at = ? WHERE session_id = ?", iso(ended), D)
    assert app.kinds(D) == []


# ---------------------------------------------------------------- Acceptance 3: failed


def test_a3_failed_item(app, monkeypatch):
    """Acceptance 3, table row `failed`: not `finished`, the error text of GET /api/session; the view removes it."""
    run = app.fail(D, monkeypatch)
    item = app.item(D, "failed")
    error = app.ok(app.get("/api/session?id=" + D))["error"]
    assert app.kinds(D) == ["failed"] and error
    assert near(item["at"], epoch(run["ended_at"])) and item["count"] == 1 and item["detail"] == error[:200]
    app.assert_identity(item, root=A, parent=A)
    app.view(D)
    assert app.items() == []


def test_failed_detail_is_cut_at_200(app, monkeypatch):
    """Table row `failed`: "at most 200 characters"."""
    run = app.fail(D, monkeypatch)
    app.sql("UPDATE run SET stderr = ? WHERE run_id = ?", "boom " * 100, run["run_id"])
    error = app.ok(app.get("/api/session?id=" + D))["error"]
    assert len(error) > 200, "precondition: the session's error text comes from run.stderr"
    detail = app.item(D, "failed")["detail"]
    assert 190 <= len(detail) <= 200 and error.startswith(detail.rstrip("…").rstrip())


def test_killed_run_gives_failed(app):
    """Table row `failed`: a run that was really killed while it waited; the approval item is gone with it."""
    run_id = app.ask(D, bash("long"))
    app.one_pending()
    os.killpg(app.events("start", D)[0]["pid"], signal.SIGKILL)
    app.wait_run(run_id)
    assert app.kinds(D) == ["failed"]


def test_every_ended_status(app):
    """Table rows `failed` / `finished`: the four failure statuses, unless `result_status` is `success`."""
    run_id = app.finish(D)["run_id"]
    for status in ("failed", "lost", "killed", "launch_failed"):
        for result, kind in ((None, "failed"), ("error_during_execution", "failed"), ("success", "finished")):
            app.set_run(run_id, status, result)
            assert app.kinds(D) == [kind], (status, result)
            if kind == "failed":
                error = app.ok(app.get("/api/session?id=" + D))["error"]
                assert app.item(D, "failed")["detail"] == (error or "")[:200], (status, result)


def test_only_the_latest_prompted_run_counts(app, monkeypatch):
    """"The latest prompted run" is the newest `run` row with a prompt: the earlier failure is gone, and a terminal
    opened later (a run without a prompt) changes nothing."""
    app.fail(D, monkeypatch)
    app.finish(D)
    assert app.kinds(D) == ["finished"]
    app.fail(D, monkeypatch)
    before = app.items(D)
    assert [i["kind"] for i in before] == ["failed"]
    from forks import terminal
    monkeypatch.setattr(terminal, "launch_terminal", lambda cmd: "terminal")
    app.ok(app.post("/api/thread/open", {"id": D, "launch": "terminal"}))
    newest = app.ok(app.get("/api/runs?session_id=" + D))[0]
    assert newest["status"] == "launched" and newest["prompt_id"] is None
    assert app.items(D) == before


def test_launched_prompted_run_has_not_ended(app):
    """Items: `launched` is not among the statuses that count as ended."""
    run_id = app.finish(D)["run_id"]
    app.sql("UPDATE run SET status = 'launched', ended_at = NULL WHERE run_id = ?", run_id)
    assert app.items(D) == []


# ---------------------------------------------------------------- Acceptance 4: denied


def test_a4_cli_denials(app):
    """Acceptance 4, table row `denied`: `deniedCount` of the CLI's own refusals; the view removes it."""
    run = app.deny_by_cli(D, times=2)
    item = app.item(D, "denied")
    assert app.kinds(D) == ["denied"]
    assert near(item["at"], epoch(run["ended_at"]))
    assert (item["count"], item["detail"]) == (2, "2 denied, 0 timed out")
    app.assert_identity(item, root=A, parent=A)
    app.view(D)
    assert app.items() == []


def test_a4_timed_out_approvals(app):
    """Acceptance 4: `permissions.timed_out`; a user's deny in the same run is not in the sum."""
    run_id = app.ask(D, bash("denied by the user"), bash("times out"))
    first = app.one_pending()
    app.settings(permission_timeout_s=1)
    app.answer(first, "deny")
    app.wait_run(run_id)
    app.assert_permissions(D, timed_out=1, denied=1)
    item = app.item(D, "denied")
    assert app.kinds(D) == ["denied"] and (item["count"], item["detail"]) == (1, "0 denied, 1 timed out")


def test_a4_denials_and_timeouts_are_summed(app):
    """Table row `denied`: `count` is the sum, `detail` has both numbers."""
    app.settings(permission_timeout_s=1)
    run = app.finish(D, bash("one"))
    with open(app.env.path(D), "a", encoding="utf-8") as f:
        for n in range(2):
            f.write(json.dumps({"type": "user", "uuid": "late-%d" % n, "parentUuid": None, "sessionId": D,
                                "timestamp": iso(epoch(run["ended_at"]) + 1), "message": {"role": "user", "content": [{
                                    "type": "tool_result", "tool_use_id": "toolu_x", "content": DENIAL,
                                    "is_error": True}]}}) + "\n")
    app.ingest()
    assert app.ok(app.get("/api/session?id=" + D))["deniedCount"] == 2
    item = app.item(D, "denied")
    assert (item["count"], item["detail"]) == (3, "2 denied, 1 timed out")


def test_a4_users_own_deny_is_finished(app):
    """Acceptance 4: a user's own deny alone gives `finished`."""
    run_id = app.ask(D, bash("rm -rf x"))
    app.answer(app.one_pending(), "deny", message="no")
    app.wait_run(run_id)
    app.assert_permissions(D, denied=1)
    assert app.kinds(D) == ["finished"]


def test_failed_wins_over_denied(app, monkeypatch):
    """Table row `denied`: "is not a `failed` item"."""
    app.settings(permission_timeout_s=1)
    app.fail(D, monkeypatch, bash("times out"))
    app.assert_permissions(D, timed_out=1)
    assert app.kinds(D) == ["failed"]


def test_denials_of_an_earlier_run_do_not_count(app):
    """Table row `denied`: the numbers are of the latest prompted run."""
    app.settings(permission_timeout_s=1)
    app.finish(D, bash("times out"))
    assert app.kinds(D) == ["denied"]
    app.finish(D)
    assert app.kinds(D) == ["finished"]


# ---------------------------------------------------------------- Acceptance 5: approval


def test_a5_approval_item(app):
    """Acceptance 5, table row `approval`: every field, no run item (the previous run's is gone), gone when answered."""
    app.finish(D)
    assert app.kinds(D) == ["finished"]
    run_id = app.ask(D, bash("npm install left-pad"))
    request = app.one_pending()
    item = app.item(D, "approval")
    assert app.kinds(D) == ["approval"] and app.read()["counts"] == {**NONE, "approval": 1}
    assert near(item["at"], request["created_at"])
    assert (item["count"], item["detail"], item["dismissable"]) == (1, "Bash: npm install left-pad", False)
    app.assert_identity(item, root=A, parent=A)
    app.view(D)
    assert app.kinds(D) == ["approval"]
    app.answer(request, "allow")
    assert "approval" not in app.kinds(D)
    app.wait_run(run_id)
    assert app.kinds(D) == ["finished"]


def test_approval_counts_and_describes_the_oldest(app):
    """Table row `approval`: `count` of all pending, `at` and `detail` of the oldest. The fake CLI asks one call at
    a time, so the second request is a copied row."""
    app.ask(D, edit("/srv/oldest.py"))
    first = app.one_pending()
    columns = "run_id, session_id, input_json, status, timeout_s, expires_at"
    app.sql("INSERT INTO permission_request (%s, tool_name, tool_use_id, created_at) SELECT %s, 'Write', 'toolu_second', ? "
            "FROM permission_request WHERE request_id = ?" % (columns, columns), iso(first["created_at"] + 1),
            first["request_id"])
    item = app.item(D, "approval")
    assert (item["count"], item["detail"]) == (2, "Edit: /srv/oldest.py") and near(item["at"], first["created_at"])
    app.answer(first, "allow")
    item = app.item(D, "approval")
    assert (item["count"], item["detail"]) == (1, "Write: /srv/oldest.py")


def test_approval_is_settled_on_read(app):
    """"after settling, as `GET /api/permissions` does": an expired request is not an item, even with the shim stopped."""
    app.settings(permission_timeout_s=1)
    app.ask(D, bash("frozen"))
    request = app.one_pending()
    frozen = server_process(app, D)
    for p in frozen:
        p.suspend()
    try:
        time.sleep(max(0, request["expires_at"] - time.time()) + 0.2)
        assert app.items(D) == []
    finally:
        for p in reversed(frozen):
            p.resume()


@pytest.mark.parametrize("status", ["starting", "running", "orphaned"])
def test_active_run_gives_no_run_item(app, status):
    """Limits: "A run still active (`starting`, `running`, `orphaned`)" hides the previous run's item too."""
    app.finish(D)
    run_id = app.finish(D)["run_id"]
    app.sql("UPDATE run SET status = ?, ended_at = NULL WHERE run_id = ?", status, run_id)
    try:
        assert app.items(D) == []
    finally:
        app.sql("UPDATE run SET status = 'succeeded', ended_at = ? WHERE run_id = ?", iso(time.time()), run_id)
    assert app.kinds(D) == ["finished"]


# ---------------------------------------------------------------- Acceptance 6: merge


def test_a6_merge_item(app):
    """Acceptance 6, table row `merge`: on the parent, newest first; not cleared by a view; 400 on dismissal;
    dismissing and using the merges remove it."""
    app.merge(C)
    time.sleep(0.01)
    second = app.merge(D)
    pending = app.ok(app.get("/api/merges?id=" + A))["pending"]
    assert [m["thread_id"] for m in pending] == [D, C]
    item = app.item(A, "merge")
    assert app.read()["counts"] == {**NONE, "merge": 1}
    assert item["count"] == 2 and near(item["at"], pending[0]["created_at"])
    assert item["detail"] == ", ".join(m["thread_title"] for m in pending)
    assert item["dismissable"] is False
    app.assert_identity(item, root=A, parent=None)
    app.view(A)
    st, out = app.post("/api/inbox/dismiss", {"session_id": A, "kind": "merge"})
    assert st == 400 and err(out) == "kind cannot be dismissed", (st, out)
    assert app.item(A, "merge") == item

    app.ok(app.post("/api/merge/dismiss", {"merge_id": second}))
    item = app.item(A, "merge")
    assert (item["count"], item["detail"]) == (1, pending[1]["thread_title"])
    assert near(item["at"], pending[1]["created_at"])
    app.finish(A)
    assert app.kinds(A) == ["finished"]


def test_merge_removed_by_dismissing_the_only_one(app):
    """Acceptance 6: "dismissing the merge removes it"."""
    merge_id = app.merge(C)
    assert app.kinds(A) == ["merge"]
    app.ok(app.post("/api/merge/dismiss", {"merge_id": merge_id}))
    assert app.items() == []


def test_merge_beside_a_run_item_and_on_a_thread(app):
    """Items: "At most one item per session and kind", so one session can have several kinds; a thread is a parent too."""
    nested = app.fork(C)
    app.wait_run(app.ok(app.get("/api/runs?session_id=" + nested))[0]["run_id"])
    app.finish(C)
    app.merge(nested)
    assert app.kinds(C) == ["merge", "finished"]
    app.assert_identity(app.item(C, "merge"), root=A, parent=A)


def test_merge_detail_is_cut_at_200(app):
    """Table row `merge`: "at most 200 characters"."""
    for word in ("alpha", "beta"):
        last = [m for m in app.ok(app.get("/api/session?id=" + A))["messages"] if m["role"] == "assistant"][-1]
        fork = app.ok(app.post("/api/fork", {"session_id": A, "line": last["line"], "uuid": last["uuid"],
                                             "selection": "Llamas", "question": (word + " ") * 40}))
        app.wait_run(fork["run_id"])
        app.merge(fork["id"])
    titles = ", ".join(m["thread_title"] for m in app.ok(app.get("/api/merges?id=" + A))["pending"])
    assert len(titles) > 200, "precondition"
    detail = app.item(A, "merge")["detail"]
    assert 190 <= len(detail) <= 200 and titles.startswith(detail.rstrip("…").rstrip())


# ---------------------------------------------------------------- Acceptance 7: unshipped


def test_a7_unshipped_item(app, repo):
    """Acceptance 7, table row `unshipped`: count, detail, `at`, `files` newest first, distinct, at most 5; a view
    leaves it."""
    paths = [(3000 - 100 * n, "f%d.txt" % (n % 7)) for n in range(9)]
    s = edited(app, repo, *paths)
    item = assert_unshipped_matches(app, s.sid)
    assert item["detail"] == "9 edits in 7 files not in any commit"
    assert item["files"] == [repo.p("f%d.txt" % n) for n in (1, 0, 6, 5, 4)]
    app.assert_identity(item, root=s.sid, parent=None)
    app.view(s.sid)
    assert app.kinds(s.sid) == ["unshipped"] and app.read()["counts"] == {**NONE, "unshipped": 1}


def test_unshipped_singular_forms(app, repo):
    """Table row `unshipped`: `1 edit in 1 file …`; two edits of one file mix both numbers."""
    one = edited(app, repo, (600, "a.txt"))
    assert assert_unshipped_matches(app, one.sid)["detail"] == "1 edit in 1 file not in any commit"
    two = edited(app, repo, (600, "b.txt"), (500, "b.txt"))
    item = assert_unshipped_matches(app, two.sid)
    assert item["detail"] == "2 edits in 1 file not in any commit" and item["files"] == [repo.p("b.txt")]


def test_unshipped_ends_with_the_commit(app, repo):
    """Table row `unshipped`: only what `?unshipped=` still lists; all shipped, no item."""
    s = edited(app, repo, (900, "a.txt"), (800, "b.txt"))
    for left, path, text in ((1, "a.txt", "new text 0 of a.txt"), (0, "b.txt", "new text 1 of b.txt")):
        repo.write(path, text + "\n")
        sha, _ = repo.commit("ship " + path)
        app.ok(app.post("/api/commits", {"sha": sha, "common_dir": repo.common_dir, "toplevel": repo.path}))
        app.wait_unshipped(s.sid, left)
        if left:
            assert assert_unshipped_matches(app, s.sid)["files"] == [repo.p("b.txt")]
    assert app.items(s.sid) == []


def test_unshipped_not_while_a_run_is_active(app, repo):
    """Acceptance 7: hidden while a run is active on that session, back beside the run's item afterwards."""
    s = edited(app, repo, (600, "a.txt"))
    other = edited(app, repo, (600, "b.txt"))
    run_id = app.ask(s.sid, bash("ls"))
    request = app.one_pending()
    assert app.kinds(s.sid) == ["approval"] and app.kinds(other.sid) == ["unshipped"]
    app.answer(request, "allow")
    app.wait_run(run_id)
    assert app.kinds(s.sid) == ["finished", "unshipped"]


def test_unshipped_and_labels(app, repo):
    """Acceptance 7: `dead_end` hides it, `adopted` and `open` do not; the other kinds do not look at the label."""
    s = edited(app, repo, (600, "a.txt"))
    app.finish(s.sid)
    app.label(s.sid, "dead_end")
    assert app.kinds(s.sid) == ["finished"]
    for label in ("adopted", "open"):
        app.label(s.sid, label)
        assert app.kinds(s.sid) == ["finished", "unshipped"], label


def test_inherited_dead_end_does_not_hide_unshipped(app):
    """Table row `unshipped`: "its own outcome label"."""
    repo = Repo(app.env.cwd)
    thread = Transcript(app.env, repo.path, utc(700), sid=D)
    thread.edit(repo.p("a.txt"), "x", "inherited label", utc(600))
    thread.save()
    app.ingest()
    app.wait_unshipped(D, 1)
    app.label(A, "dead_end")
    assert app.row(D)["outcome"] == "dead_end" and app.row(D)["outcome_inherited"] is True
    assert app.kinds(D) == ["unshipped"]
    app.assert_identity(app.item(D, "unshipped"), root=A, parent=A)


# ---------------------------------------------------------------- Fix 1: only edits inside a git repository


def test_fix1_a_only_outside_edits_give_no_item(app, repo, outside, tmp_path):
    """Fix 1 (a): existing or not, and beside a repository, no item; `?unshipped=` still lists all of them."""
    open(outside("notes.md"), "w").close()
    beside = os.path.join(os.path.realpath(str(tmp_path)), "repo-notes.md")
    paths = [outside("notes.md"), outside("missing.md"), outside("no/such/dir/x.md"), beside]
    s = edited(app, repo, *((600 - n, path) for n, path in enumerate(paths)))
    assert {e["file_path"] for e in app.unshipped(s.sid)} == set(paths)
    assert app.read() == {"count": 0, "counts": NONE, "items": []}
    assert app.dismissed({"all": True}) == {"ok": True, "count": 0} and app.dismissals() == {}


def test_fix1_b_one_inside_one_outside(app, repo, outside):
    """Fix 1 (b): `count`, `detail`, `files` and `at` are of the inside edit, though the outside one is newer."""
    s = edited(app, repo, (600, "a.txt"), (300, outside("notes.md")))
    item = assert_unshipped_matches(app, s.sid, outside=[outside("notes.md")])
    assert (item["count"], item["files"]) == (1, [repo.p("a.txt")])
    assert item["detail"] == "1 edit in 1 file not in any commit"


def test_fix1_outside_files_take_no_place_in_files(app, repo, outside):
    """Fix 1: "`detail` and `files` describe the same edits": six newer outside files do not use up the five places."""
    notes = [outside("n%d.md" % n) for n in range(6)]
    s = edited(app, repo, (900, "a.txt"), (800, "b.txt"), (700, "a.txt"), *((600 - n, p) for n, p in enumerate(notes)))
    item = assert_unshipped_matches(app, s.sid, outside=notes)
    assert item["files"] == [repo.p("a.txt"), repo.p("b.txt")]
    assert item["detail"] == "3 edits in 2 files not in any commit"


@pytest.mark.parametrize("path", ["new.txt", "no/such/dir/new.txt", "src/new.txt"])
def test_fix1_c_missing_file_inside_counts(app, repo, path):
    """Fix 1 (c): judged by the nearest existing ancestor: the root, the root from far below, a subdirectory."""
    repo.write("src/kept.txt", "kept\n")
    assert not os.path.exists(repo.p(path))
    s = edited(app, repo, (600, path))
    assert assert_unshipped_matches(app, s.sid)["files"] == [repo.p(path)]


def test_fix1_linked_worktree_counts(app, repo, tmp_path):
    """Fix 1: a directory that "contains `.git`": in a linked work tree `.git` is a file."""
    tree = os.path.realpath(str(tmp_path)) + "/linked"
    repo.git("worktree", "add", "-q", "-b", "side", tree)
    assert os.path.isfile(tree + "/.git")
    s = edited(app, repo, (600, tree + "/a.txt"))
    assert assert_unshipped_matches(app, s.sid)["files"] == [tree + "/a.txt"]


def test_fix1_the_file_decides_not_the_sessions_directory(app, repo, outside):
    """Fix 1: "its file is inside a git work tree": the session itself ran outside any repository."""
    s = Transcript(app.env, outside(""), utc(700))
    s.edit(repo.p("a.txt"), "x", "from elsewhere", utc(600))
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, 1)
    assert assert_unshipped_matches(app, s.sid)["files"] == [repo.p("a.txt")]


def test_fix1_dismissal_ends_at_the_next_counted_edit(app, repo, outside):
    """Fix 1: a newer outside edit leaves the item dismissed, a newer inside edit brings it back."""
    s = edited(app, repo, (600, "a.txt"))
    app.dismiss(s.sid, "unshipped")
    time.sleep(1.1)  # transcript times are whole seconds here
    for path, listed, kinds in ((outside("notes.md"), 2, []), (repo.p("b.txt"), 3, ["unshipped"])):
        s.edit(path, "x", "newer than the dismissal", utc())
        s.save()
        app.ingest()
        app.wait_unshipped(s.sid, listed)
        assert app.kinds(s.sid) == kinds, path
    assert assert_unshipped_matches(app, s.sid, outside=[outside("notes.md")])["count"] == 2


def test_fix1_14_days_run_from_the_newest_counted_edit(app, repo, outside):
    """Fix 1 (d), Limits: `at` is the inside edit's, so a recent outside edit does not keep an old item listed."""
    s = edited(app, repo, (14 * DAY + HOUR, "a.txt"), (600, outside("notes.md")), start_age=15 * DAY)
    assert app.items(s.sid) == []


# ---------------------------------------------------------------- Acceptance 8: dismissal


def test_fix10_shell_changes_do_not_count(app, repo):
    """README: "only edits made with Claude Code's edit tools, not by shell commands"."""
    s = Transcript(app.env, repo.path, utc(700))
    s.bash("echo new > shell.txt", "", utc(600))
    s.save()
    repo.write("shell.txt", "new\n")
    app.ingest()
    assert app.row(s.sid) and app.items(s.sid) == []
    s.edit(repo.p("a.txt"), "old", "new", utc(500))
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, 1)
    assert app.item(s.sid, "unshipped")["files"] == [repo.p("a.txt")]


def test_fix10_newer_edit_does_not_bring_back_a_run(app, repo):
    """README: "a newer edit brings the edits entry back; a newer edit does not bring back a run"."""
    s = edited(app, repo, (600, "a.txt"))
    app.finish(s.sid)
    app.dismissed({"all": True})
    assert app.items(s.sid) == []
    s.edit(repo.p("b.txt"), "old", "newer", utc(-1))
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, 2)
    assert app.kinds(s.sid) == ["unshipped"]


def test_fix10_approval_goes_when_its_run_ends(app):
    """README: "An approval goes when it is answered, when it times out or when its run ends"."""
    app.ask(D, bash("ls"))
    app.one_pending()
    assert app.kinds(D) == ["approval"]
    os.killpg(app.events("start", D)[0]["pid"], signal.SIGKILL)
    poll(lambda: "approval" not in app.kinds(D), "the approval to go")


def make_run_item(app, sid, kind, monkeypatch):
    if kind == "failed":
        app.fail(sid, monkeypatch)
    elif kind == "denied":
        app.settings(permission_timeout_s=1)
        app.finish(sid, bash("times out"))
    else:
        app.finish(sid)


@pytest.mark.parametrize("kind", ["failed", "denied", "finished"])
def test_a8_dismissed_run_item_returns_with_a_newer_run(app, monkeypatch, kind):
    """Acceptance 8, POST /api/inbox/dismiss: hidden, `count` afterwards, only that session; a newer run brings it back."""
    make_run_item(app, D, kind, monkeypatch)
    make_run_item(app, C, kind, monkeypatch)
    assert app.dismiss(D, kind) == {"ok": True, "count": 1}
    assert app.kinds(D) == [] and app.kinds(C) == [kind]
    make_run_item(app, D, kind, monkeypatch)
    assert app.kinds(D) == [kind]


def test_a8_dismissed_unshipped_returns_with_a_newer_edit(app, repo):
    """Acceptance 8: a newer unshipped edit brings the item back with all edits; one called earlier does not."""
    s = edited(app, repo, (600, "a.txt"))
    assert app.dismiss(s.sid, "unshipped") == {"ok": True, "count": 0}
    s.edit(repo.p("b.txt"), "x", "older than the dismissal", utc(300))
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, 2)
    assert app.items(s.sid) == []
    time.sleep(1.1)  # transcript times are whole seconds here
    s.edit(repo.p("c.txt"), "x", "newer than the dismissal", utc())
    s.save()
    app.ingest()
    app.wait_unshipped(s.sid, 3)
    assert assert_unshipped_matches(app, s.sid)["count"] == 3


def test_dismissal_boundary(app):
    """Limits: hidden while `dismissed_at` ≥ the item's `at`."""
    ended = time.time() - 60
    app.end_run_at(app.finish(D)["run_id"], ended)
    app.dismiss(D, "finished")
    app.sql("UPDATE inbox_dismissal SET dismissed_at = ?", iso(ended))
    assert app.items(D) == []
    app.sql("UPDATE inbox_dismissal SET dismissed_at = ?", iso(ended - 0.002))
    assert app.kinds(D) == ["finished"]


def test_dismissal_is_per_kind(app, repo):
    """Limits: "a dismissal of that session and kind"."""
    s = edited(app, repo, (600, "a.txt"))
    run_id = app.finish(s.sid)["run_id"]
    app.dismiss(s.sid, "failed")
    app.dismiss(s.sid, "denied")
    assert app.kinds(s.sid) == ["finished", "unshipped"]
    app.set_run(run_id, "failed", None)
    assert app.kinds(s.sid) == ["unshipped"]
    app.dismiss(s.sid, "unshipped")
    app.set_run(run_id, "succeeded", "success")
    assert app.kinds(s.sid) == ["finished"]


def test_dismissal_without_an_item_is_recorded(app, repo):
    """POST /api/inbox/dismiss: "Records the dismissal at `now` whether or not such an item exists": it hides what is
    older when it turns up, and not what is newer."""
    s = edited(app, repo, (5 * HOUR, "a.txt"), start_age=6 * HOUR)
    app.dismiss(s.sid, "unshipped")
    before = time.time()
    for kind in sorted(DISMISSABLE):
        assert app.dismiss(D, kind) == {"ok": True, "count": 0}
    rows = app.dismissals()
    assert set(rows) == {(s.sid, "unshipped")} | {(D, k) for k in DISMISSABLE}
    assert all(before - 0.01 <= epoch(rows[(D, k)]) <= time.time() for k in DISMISSABLE)
    run = app.finish(D)
    assert app.kinds(D) == ["finished"]
    app.end_run_at(run["run_id"], before - 30)
    assert app.items(D) == []


def test_dismissal_while_the_run_is_active(app):
    """Limits: the item of a run that ends after the dismissal is newer than it."""
    run_id = app.ask(D, bash("ls"))
    request = app.one_pending()
    assert app.dismiss(D, "finished") == {"ok": True, "count": 1}
    app.answer(request, "allow")
    app.wait_run(run_id)
    assert app.kinds(D) == ["finished"]


def test_new_dismissal_replaces_the_row(app):
    """Data: "A new dismissal of the same session and kind replaces the row"."""
    app.dismiss(D, "finished")
    first = app.dismissals()
    time.sleep(0.02)
    app.dismiss(D, "finished")
    second = app.dismissals()
    assert set(first) == set(second) == {(D, "finished")}
    assert epoch(second[(D, "finished")]) > epoch(first[(D, "finished")])


def test_a8_dismiss_all(app, repo, monkeypatch):
    """Acceptance 8: `{"all": true}` empties everything dismissable, writes a row per dismissed item only, and
    leaves `approval` and `merge`."""
    s = edited(app, repo, (600, "a.txt"))
    app.fail(D, monkeypatch)
    app.settings(permission_timeout_s=1)
    app.finish(C, bash("times out"))
    app.settings(permission_timeout_s=300)
    app.finish(A)
    app.merge(C)
    app.ask(B, bash("held"))
    app.one_pending()
    assert app.read()["counts"] == dict.fromkeys(KINDS, 1)
    assert app.dismissed({"all": True}) == {"ok": True, "count": 2}
    assert [i["kind"] for i in app.items()] == ["approval", "merge"]
    assert set(app.dismissals()) == {(D, "failed"), (C, "denied"), (A, "finished"), (s.sid, "unshipped")}
    app.finish(D)
    assert app.kinds(D) == ["finished"]


def test_dismiss_all_on_an_empty_inbox(app):
    """POST /api/inbox/dismiss `{"all": true}`: the same response with nothing to dismiss."""
    assert app.dismissed({"all": True}) == {"ok": True, "count": 0}
    assert app.dismissals() == {}


# ---------------------------------------------------------------- Acceptance 9: 14 days


def test_a9_run_items_expire_after_14_days(app):
    """Acceptance 9: `failed`, `denied`, `finished` just inside and just outside the limit."""
    app.settings(permission_timeout_s=1)
    denied_id = app.finish(C, bash("times out"))["run_id"]
    run_id = app.finish(D)["run_id"]
    for age, listed in ((14 * DAY - HOUR, True), (14 * DAY + HOUR, False)):
        for each in (denied_id, run_id):
            app.end_run_at(each, time.time() - age)
        assert app.kinds(C) == (["denied"] if listed else []), age
        for status, result, kind in (("succeeded", "success", "finished"), ("failed", None, "failed")):
            app.set_run(run_id, status, result)
            assert app.kinds(D) == ([kind] if listed else []), (age, kind)


def test_a9_unshipped_expires_by_its_newest_edit(app, repo):
    """Acceptance 9: `at` is the newest edit's; an item that is listed still counts the older edits."""
    old = edited(app, repo, (14 * DAY + HOUR, "a.txt"), start_age=15 * DAY)
    inside = edited(app, repo, (14 * DAY - HOUR, "b.txt"), start_age=15 * DAY)
    mixed = edited(app, repo, (20 * DAY, "c.txt"), (DAY, "d.txt"), start_age=21 * DAY)
    assert app.items(old.sid) == []
    assert app.kinds(inside.sid) == ["unshipped"]
    assert assert_unshipped_matches(app, mixed.sid)["count"] == 2


def test_no_age_limit_for_approval_and_merge(app):
    """Limits: the 14 days are for the four kinds only."""
    app.merge(C)
    app.ask(D, bash("held"))
    app.one_pending()
    old = time.time() - 40 * DAY
    app.sql("UPDATE merge SET created_at = ?", iso(old))
    app.sql("UPDATE permission_request SET created_at = ?", iso(old))
    assert near(app.item(A, "merge")["at"], round(old, 3)) and near(app.item(D, "approval")["at"], round(old, 3))


# ---------------------------------------------------------------- Acceptance 10: order, cap


def test_a10_order(app, repo, monkeypatch):
    """Acceptance 10, Order: by kind whatever the times, inside a kind `at` descending, ties by session id."""
    now = time.time()
    oldest, newest = edited(app, repo, (900, "a.txt")), edited(app, repo, (300, "b.txt"))
    new = [app.new(app.env.cwd) for _ in range(3)]
    for n in new:
        app.wait_run(n["run_id"])
    app.ingest()
    app.end_run_at(new[0]["run_id"], now - 50)
    app.end_run_at(new[1]["run_id"], now - 100)
    app.end_run_at(new[2]["run_id"], now - 100)
    app.end_run_at(app.fail(D, monkeypatch)["run_id"], now - 4 * DAY)
    app.settings(permission_timeout_s=1)
    app.end_run_at(app.finish(C, bash("times out"))["run_id"], now - 3 * DAY)
    app.settings(permission_timeout_s=300)
    app.merge(C)
    app.sql("UPDATE merge SET created_at = ?", iso(now - 2 * DAY))
    app.ask(B, bash("held"))
    app.one_pending()
    app.sql("UPDATE permission_request SET created_at = ? WHERE status = 'pending'", iso(now - 5 * DAY))
    tied = sorted([new[1]["id"], new[2]["id"]])
    assert [(i["kind"], i["session_id"]) for i in app.items()] == [
        ("approval", B), ("failed", D), ("denied", C), ("merge", A), ("finished", new[0]["id"]),
        ("finished", tied[0]), ("finished", tied[1]), ("unshipped", newest.sid), ("unshipped", oldest.sid)]


def test_a10_cap_of_200(app, repo):
    """Acceptance 10: 200 items, the first by the order; `count` and `counts` are of all; `{"all": true}` reaches
    the ones past the cap."""
    sessions = []
    for n in range(204):
        s = Transcript(app.env, repo.path, utc(HOUR), prompt="Change %d" % n)
        s.edit(repo.p("f%d.txt" % n), "x", "never committed %d" % n, utc(3000 - 10 * n))
        sessions.append(s.save().sid)
    app.finish(D)
    app.ingest()
    app.wait_unshipped(sessions[0], 1)
    body = poll(lambda: (lambda b: b if b["counts"]["unshipped"] == 204 else None)(app.read()), "204 unshipped items")
    assert body["count"] == 205 and body["counts"] == {**NONE, "finished": 1, "unshipped": 204}
    assert [i["session_id"] for i in body["items"]] == [D] + sessions[:4:-1]
    assert app.dismiss(sessions[-1], "unshipped") == {"ok": True, "count": 204}
    assert app.dismissed({"all": True}) == {"ok": True, "count": 0}


# ---------------------------------------------------------------- Acceptance 11: status codes


def test_a11_dismiss_errors(app):
    """Acceptance 11, POST /api/inbox/dismiss: every documented 400 and 404; nothing is recorded."""
    app.finish(D)

    def refused(status, **body):
        st, out = app.post("/api/inbox/dismiss", body)
        assert st == status and err(out), (body, st, out)
        return err(out)
    for kind in ("approval", "merge"):
        assert refused(400, session_id=D, kind=kind) == "kind cannot be dismissed"
    for kind in ("bogus", "", None, 7, ["finished"]):
        refused(400, session_id=D, kind=kind)
    refused(400, session_id=D)
    for sid in ("not-an-id", "", None, 7, D[:-1]):
        refused(400, session_id=sid, kind="finished")
    refused(400, kind="finished")
    refused(400)
    refused(400, all=False)
    refused(404, session_id=UNKNOWN, kind="finished")
    assert app.kinds(D) == ["finished"] and app.dismissals() == {}


def test_view_is_unchanged(app):
    """Interface: `POST /api/view` keeps its response and its errors."""
    app.finish(D)
    out = app.view(D, "thread")
    assert set(out) == {"ok", "id", "kind", "viewed_at", "last_prompt_at", "last_run_at", "last_view_at",
                        "last_interacted_at", "effective_last_interacted_at"}
    assert out["ok"] is True and (out["id"], out["kind"]) == (D, "thread")
    assert app.post("/api/view", {"id": D, "kind": "inbox"})[0] == 400
    assert app.post("/api/view", {"id": UNKNOWN})[0] == 404


# ---------------------------------------------------------------- Settings


def test_inbox_notify_setting(app):
    """Settings: `true` / `false`, default false, 400 for other types and nothing changed by them."""
    assert app.ok(app.get("/api/settings")).get("inbox_notify", False) is False
    app.settings(inbox_notify=True)
    for bad in ("true", 1, 0, None, [], {}, ""):
        st, out = app.post("/api/settings", {"inbox_notify": bad})
        assert st == 400 and err(out), (bad, st, out)
    assert app.ok(app.get("/api/settings"))["inbox_notify"] is True
    app.settings(inbox_notify=False)
    assert app.ok(app.get("/api/settings"))["inbox_notify"] is False


# ---------------------------------------------------------------- Data


def test_dismissal_table(app):
    """Data: migration 0013, the STRICT table with its columns, primary key and CHECK, an app table."""
    app.dismiss(D, "finished")
    assert "0013.attention-inbox" in app.ok(app.get("/api/health"))["migrations"]
    assert app.sql("PRAGMA user_version")[0][0] >= 13
    columns = {r["name"]: (r["type"], r["notnull"], r["pk"]) for r in app.sql("PRAGMA table_info(inbox_dismissal)")}
    assert columns == {"session_id": ("TEXT", 1, 1), "kind": ("TEXT", 1, 2), "dismissed_at": ("TEXT", 1, 0)}
    assert app.sql("SELECT strict FROM pragma_table_list WHERE name = 'inbox_dismissal'")[0][0] == 1
    assert "inbox_dismissal" in {r["name"] for r in app.sql("SELECT name FROM v_app_tables")}
    stored = app.dismissals()[(D, "finished")]
    assert "T" in stored and stored.endswith("Z")
    for kind in ("approval", "merge", "other"):
        with pytest.raises(sqlite3.IntegrityError):
            app.sql("INSERT INTO inbox_dismissal VALUES (?, ?, ?)", C, kind, stored)
    with pytest.raises(sqlite3.IntegrityError):
        app.sql("INSERT INTO inbox_dismissal VALUES (?, 'finished', ?)", D, stored)


def test_export_and_restore(env, g, monkeypatch):  # noqa: F811
    """Data: "app data (in the export and its restore)": a dismissed item stays hidden in a rebuilt database."""
    base, stop = start_server(monkeypatch)
    app = Inbox(env, base)
    use_plans(monkeypatch, app)
    try:
        app.finish(C)
        app.finish(D)
        app.dismiss(D, "finished")
        dismissals = app.dismissals()
        saved = app.ok(app.post("/api/backup", {}))
        db_path = app.ok(app.get("/api/health"))["db_path"]
    finally:
        app.finish_everything()
        stop()
    with open(saved["export"], encoding="utf-8") as f:
        rows = json.load(f)["tables"]["inbox_dismissal"]
    assert rows == [{"session_id": D, "kind": "finished", "dismissed_at": dismissals[(D, "finished")]}]
    shutil.rmtree(os.path.dirname(saved["backup"]))
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    app.base, stop = start_server(monkeypatch)
    try:
        assert app.dismissals() == dismissals
        assert app.kinds(C) == ["finished"] and app.kinds(D) == []
    finally:
        app.finish_everything()
        stop()


# ---------------------------------------------------------------- Fix 7: first use of the inbox


def assert_started_since(app, before):
    """The key holds an ISO string of a time between `before` and now."""
    key = app.started_key()
    assert key is not None, "no `inbox_started` row in app_setting"
    assert isinstance(key[0], str) and before - 1 <= epoch(key[0]) <= time.time() + 1, key


def test_fix7_a_first_start_dismisses_old_run_items(app, repo, monkeypatch):
    """Fix 7 (a): the unseen failed, denied and finished runs are dismissed at `now`, `unshipped` stays, the key is set."""
    s = edited(app, repo, (600, "a.txt"))
    app.fail(B, monkeypatch)
    app.deny_by_cli(C)
    app.finish(D)
    unshipped = app.item(s.sid, "unshipped")
    assert app.read()["counts"] == {**NONE, "failed": 1, "denied": 1, "finished": 1, "unshipped": 1}
    assert app.dismissals() == {}
    before = time.time()
    app.restart(monkeypatch, app.forget_start)
    assert app.items() == [unshipped]
    dismissals = app.dismissals()
    assert set(dismissals) == {(B, "failed"), (C, "denied"), (D, "finished")}
    assert all(before - 1 <= epoch(at) <= time.time() + 1 for at in dismissals.values()), dismissals
    assert_started_since(app, before)


def test_fix7_only_items_the_inbox_would_show(app, monkeypatch):
    """Fix 7, "every item the inbox would show": a seen, an expired and an already dismissed run get no new dismissal."""
    app.finish(A)
    app.view(A)
    app.end_run_at(app.finish(B)["run_id"], time.time() - 15 * DAY)
    app.finish(C)
    app.dismiss(C, "finished")
    app.finish(D)
    earlier = app.dismissals()
    app.restart(monkeypatch, app.forget_start)
    assert app.items() == []
    after = app.dismissals()
    assert set(after) == {(C, "finished"), (D, "finished")} and after[(C, "finished")] == earlier[(C, "finished")]


def test_fix7_items_past_the_cap_are_dismissed_too(app, repo, monkeypatch):
    """Fix 7, "every": also the items beyond the 200 that one answer lists. The runs are copied rows."""
    run_id = app.finish(D)["run_id"]
    app.view(D)
    sessions = [Transcript(app.env, repo.path, utc(HOUR), prompt="Old %d" % n).save().sid for n in range(205)]
    app.ingest()
    c = sqlite3.connect(os.path.join(str(app.env.home), "forks.db"), timeout=20)
    with c:
        for sid in sessions:
            prompt = c.execute("INSERT INTO app_prompt (session_id, kind, template, question, composed_text) "
                               "VALUES (?, 'continue', 'verbatim', 'q', 'q')", (sid,)).lastrowid
            c.execute("INSERT INTO run (run_uuid, provider, session_id, prompt_id, launch_target, mode, permission_preset, "
                      "argv_json, status, result_status, exit_code, started_at, ended_at) SELECT ?, provider, ?, ?, "
                      "launch_target, mode, permission_preset, argv_json, status, result_status, exit_code, ?, ? "
                      "FROM run WHERE run_id = ?",
                      (str(uuid.uuid4()), sid, prompt, iso(time.time() - 120), iso(time.time() - 60), run_id))
    c.close()
    assert app.read()["counts"] == {**NONE, "finished": 205}
    app.restart(monkeypatch, app.forget_start)
    assert app.read()["count"] == 0
    assert set(app.dismissals()) == {(sid, "finished") for sid in sessions}


def test_fix7_bc_later_runs_and_a_second_restart(app, monkeypatch):
    """Fix 7 (b), (c): runs that end after the first start give their items; a restart with the key dismisses nothing."""
    app.finish(D)
    app.restart(monkeypatch, app.forget_start)
    assert app.items() == [] and set(app.dismissals()) == {(D, "finished")}
    app.finish(D)
    app.fail(C, monkeypatch)
    items, dismissals, key = app.items(), app.dismissals(), app.started_key()
    assert [(i["kind"], i["session_id"]) for i in items] == [("failed", C), ("finished", D)]
    app.restart(monkeypatch)
    assert app.items() == items
    assert app.dismissals() == dismissals and app.started_key() == key


def test_fix7_approval_and_merge_survive(env, g, monkeypatch):  # noqa: F811
    """Fix 7: `approval` and `merge` are untouched. A clean stop kills the waiting run, so the app is a process that is
    killed; the fake CLI and its request live on."""
    app = Inbox(env, None)
    use_plans(monkeypatch, app)
    servers = []

    def launch():
        port = free_port()
        app.base = "http://127.0.0.1:%d" % port
        servers.append(subprocess.Popen([sys.executable, os.path.join(REPO, "server.py"), "--port", str(port)], cwd=REPO,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

        def up():
            try:
                return app.get("/api/thread?id=" + D)[0] == 200
            except OSError:
                return False
        poll(up, "server.py on port %d" % port, 30)

    def kill():
        servers[-1].kill()
        servers[-1].wait()
    try:
        launch()
        app.finish(C)
        app.merge(C)
        app.ask(D, bash("still waiting"))
        app.one_pending()
        approval, merge = app.item(D, "approval"), app.item(A, "merge")
        assert app.read()["counts"] == {**NONE, "approval": 1, "merge": 1, "finished": 1}
        kill()
        app.forget_start()
        launch()
        poll(app.started_key, "the `inbox_started` row")
        assert app.items() == [approval, merge]
        assert set(app.dismissals()) == {(C, "finished")}
    finally:
        try:
            app.finish_everything()
        finally:
            kill()


def test_fix7_fresh_database(app):
    """Fix 7: the first start of a new database sets the key and dismisses nothing."""
    assert_started_since(app, time.time() - 60)
    assert app.dismissals() == {} and app.items() == []


def test_fix7_d_key_is_not_settable(app):
    """Fix 7 (d): 400 for any value, the stored one unchanged."""
    stored = app.started_key()
    assert stored is not None, "no `inbox_started` row in app_setting"
    for value in (iso(time.time() - DAY), None, True, ""):
        st, out = app.post("/api/settings", {"inbox_started": value})
        assert st == 400 and err(out), (value, st, out)
    assert app.started_key() == stored


def test_fix7_export_and_restore(app, monkeypatch):
    """Fix 7: the key is in the export and restored from it, so the start after a restore dismisses nothing."""
    app.finish(C)
    app.finish(D)
    key, items = app.started_key(), app.items()
    assert key is not None, "no `inbox_started` row in app_setting"
    saved = app.ok(app.post("/api/backup", {}))
    with open(saved["export"], encoding="utf-8") as f:
        rows = [r for r in json.load(f)["tables"]["app_setting"] if r["key"] == "inbox_started"]
    assert [json.loads(r["value_json"]) for r in rows] == [key[0]]

    def lose_database():
        shutil.rmtree(os.path.dirname(saved["backup"]))
        for suffix in ("", "-wal", "-shm"):
            path = os.path.join(str(app.env.home), "forks.db" + suffix)
            if os.path.exists(path):
                os.remove(path)
    app.restart(monkeypatch, lose_database)
    assert app.started_key()[0] == key[0]
    assert app.dismissals() == {}
    assert [(i["kind"], i["session_id"]) for i in app.items()] == [(i["kind"], i["session_id"]) for i in items]
