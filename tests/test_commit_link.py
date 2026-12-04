"""Commit link (docs/features/commit-link.md): the three acquisition methods, enrichment, attribution, edit
outcomes, the hooks, the HTTP API and the CLI. Real `git init` repositories in tmp_path; git runs with a temporary
global config (GIT_CONFIG_GLOBAL) so the real one is never read or written."""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

import pytest
from conftest import REPO

from forks import commits, db, hooks

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
T0 = NOW - dt.timedelta(minutes=30)
MIN = dt.timedelta(minutes=1)
DAY = dt.timedelta(days=1)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


@pytest.fixture
def gitenv(env, tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "Tester")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "tester@example.invalid")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.delenv(k, raising=False)
    return cfg


def git(cwd, *args, date=None, check=True):
    e = dict(os.environ)
    if date is not None:
        e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = "@%d +0000" % int(date.timestamp())
    p = subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid",
                        "-c", "commit.gpgsign=false", *args], cwd=cwd, env=e, capture_output=True, text=True, timeout=60)
    if check:
        assert p.returncode == 0, (args, p.stdout, p.stderr)
    return p


class Repo:
    def __init__(self, path):
        os.makedirs(path, exist_ok=True)
        self.path = os.path.realpath(str(path))
        git(self.path, "init", "-q", "-b", "main")

    def p(self, rel):
        return os.path.join(self.path, rel)

    def write(self, rel, text):
        os.makedirs(os.path.dirname(self.p(rel)), exist_ok=True)
        with open(self.p(rel), "w") as f:
            f.write(text)

    def commit(self, msg, date=None):
        git(self.path, "add", "-A")
        out = git(self.path, "commit", "-m", msg, date=date).stdout
        return git(self.path, "rev-parse", "HEAD").stdout.strip(), out

    @property
    def common_dir(self):
        return os.path.realpath(os.path.join(self.path, ".git"))


class Transcript:
    def __init__(self, env, cwd, start):
        self.sid, self.cwd, self.lines, self.prev, self.n = str(uuid.uuid4()), cwd, [], None, 0
        self.path = os.path.join(str(env.claude), "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd), self.sid + ".jsonl")
        self._line(start, type="user", message={"role": "user", "content": "do the work"})

    def _line(self, at, **kw):
        self.n += 1
        u = f"{self.sid[:8]}-{self.n}"
        o = {"parentUuid": self.prev, "isSidechain": False, "cwd": self.cwd, "sessionId": self.sid, "version": "2.1.326",
             "gitBranch": "main", "uuid": u, "timestamp": iso(at)}
        o.update(kw)
        self.prev = u
        self.lines.append(o)
        return u

    def tool(self, name, inp, result, at, is_error=False):
        cid = "toolu_" + uuid.uuid4().hex[:20]
        mid = "msg_" + uuid.uuid4().hex[:12]
        self._line(at, type="assistant", message={"model": "claude-haiku-5-5", "id": mid, "role": "assistant",
                                                  "content": [{"type": "tool_use", "id": cid, "name": name, "input": inp}],
                                                  "usage": {"input_tokens": 1, "output_tokens": 1}})
        blk = {"type": "tool_result", "tool_use_id": cid, "content": result}
        if is_error:
            blk["is_error"] = True
        self._line(at + dt.timedelta(seconds=1), type="user", message={"role": "user", "content": [blk]},
                   toolUseResult={"stdout": result} if name == "Bash" else {"filePath": inp.get("file_path")})
        return cid

    def bash(self, cmd, out, at, is_error=False):
        return self.tool("Bash", {"command": cmd}, out, at, is_error)

    def edit(self, path, old, new, at):
        return self.tool("Edit", {"file_path": path, "old_string": old, "new_string": new}, "updated", at)

    def write(self, path, content, at):
        return self.tool("Write", {"file_path": path, "content": content}, "written", at)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            for o in self.lines:
                f.write(json.dumps(o) + "\n")
        return self


@pytest.fixture
def c(gitenv, conn):
    return conn


def ingest(conn):
    from forks.providers.claude_code import ingest as cc
    return cc.full_scan(conn)


def tc_id(conn, sid, call_id):
    return db.one(conn, "SELECT tool_call_id FROM tool_call WHERE session_id = ? AND call_id = ?", sid, call_id)


def outcome(conn, sid, call_id):
    r = conn.execute("""SELECT c.sha, o.survived FROM edit_outcome o JOIN tool_call t USING (tool_call_id)
                        LEFT JOIN "commit" c ON c.commit_id = o.commit_id WHERE t.session_id = ? AND t.call_id = ?""",
                     (sid, call_id)).fetchone()
    return tuple(r) if r else None


def link_method(conn, sid, sha):
    return db.one(conn, """SELECT sc.method FROM session_commit sc JOIN "commit" c USING (commit_id)
                           WHERE sc.session_id = ? AND c.sha LIKE ? || '%'""", sid, sha[:7])


def bracket(out):
    return next(l for l in out.splitlines() if l.startswith("["))


# ------------------------------------------------------------------ unit: parsing and survival
def test_commit_line_and_command_parsing():
    out = "[main (root-commit) 1a2b3c4] first\n 1 file changed\n[feature/x 0fedcba9] second one"
    got = [(m["branch"], m["sha"], m["subject"]) for m in commits.COMMIT_LINE_RE.finditer(out)]
    assert got == [("main", "1a2b3c4", "first"), ("feature/x", "0fedcba9", "second one")]
    assert [m["branch"] for m in commits.COMMIT_LINE_RE.finditer("[detached HEAD abcdef1] x")] == ["detached HEAD"]
    for cmd in ('git commit -m "x"', "git add -A && git commit -am x", "cd sub && git commit --amend --no-edit",
                "git -c user.name=a commit -m 'y'", "git commit -F - <<'EOF'\nmsg\nEOF"):
        assert commits.GIT_COMMIT_RE.search(cmd), cmd
    assert commits._command_dir('cd "/a b" && git commit -m x', "/w") == "/a b"
    assert commits._command_dir("cd sub && git commit -m x", "/w") == "/w/sub"
    assert commits._command_dir("git -C ../other commit -m x", "/w/x") == "/w/other"
    assert commits._command_dir("git commit -m x", "/w") is None


def test_survival_rules():
    e = lambda tool, inp, path="/r/a.py": {"tool": tool, "input": inp, "path": path}
    f = "def f():\n    return 1   \n\nx = 2\n"
    assert commits.survives(e("Edit", {"old_string": "return 0", "new_string": "    return 1\n"}), f)
    assert not commits.survives(e("Edit", {"old_string": "a", "new_string": "    return 3"}), f)
    assert commits.survives(e("Edit", {"old_string": "y = 3\n", "new_string": ""}), f)          # deletion kept
    assert not commits.survives(e("Edit", {"old_string": "x = 2", "new_string": ""}), f)        # deletion undone
    assert commits.survives(e("MultiEdit", {"edits": [{"old_string": "a", "new_string": "def f():"},
                                                       {"old_string": "b", "new_string": "x = 2"}]}), f)
    assert not commits.survives(e("MultiEdit", {"edits": [{"old_string": "a", "new_string": "def f():"},
                                                           {"old_string": "b", "new_string": "x = 9"}]}), f)
    assert commits.survives(e("Write", {"content": "def f():\n\n    return 1\n"}), f)
    assert not commits.survives(e("Write", {"content": "anything"}), None)                     # deleted file
    nb = json.dumps({"cells": [{"source": ["print(\"hi\")\n", "x = 1"]}]})
    assert commits.survives(e("NotebookEdit", {"new_source": 'print("hi")\nx = 1'}, "/r/n.ipynb"), nb)


# ------------------------------------------------------------------ A1 + A2: method 1, enrichment, outcomes
def test_agent_commit_on_ingest_enriched_with_outcomes(c, env, tmp_path):
    r = Repo(tmp_path / "r")
    r.write("a.txt", "alpha\n")
    r.write("b.txt", "bee\n")
    r.commit("base", date=T0 - 2 * dt.timedelta(hours=1))
    s = Transcript(env, r.path, T0 - 10 * MIN)
    kept = s.edit(r.p("a.txt"), "alpha", "alpha\nkept line", T0 - 9 * MIN)
    lost = s.edit(r.p("b.txt"), "bee", "bee\nlost line", T0 - 8 * MIN)
    other = s.write(r.p("c.txt"), "never committed\n", T0 - 8 * MIN)
    r.write("a.txt", "alpha\nkept line\n")
    r.write("b.txt", "bee\nhand-fixed instead\n")
    sha, out = r.commit("Ship it", date=T0 - 5 * MIN)
    os.remove(r.p("c.txt")) if os.path.exists(r.p("c.txt")) else None
    call = s.bash('git add a.txt b.txt && git commit -m "Ship it"', out, T0 - 5 * MIN)
    failed = s.bash('git commit -m "again"', "nothing to commit, working tree clean", T0 - 4 * MIN, is_error=True)
    s.save()
    ingest(c)

    row = c.execute('SELECT * FROM "commit"').fetchall()
    assert len(row) == 1
    row = row[0]
    assert row["sha"] == sha and row["discovered_via"] == "bash_output" and row["enriched"] == 1
    assert row["branch"] == "main" and row["subject"] == "Ship it" and row["author_name"] == "Tester"
    assert row["committed_at"] == (T0 - 5 * MIN).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert json.loads(row["parents_json"]) and len(json.loads(row["parents_json"])[0]) == 40
    files = {f["path"]: f["change"] for f in c.execute("SELECT * FROM commit_file WHERE commit_id = ?", (row["commit_id"],))}
    assert files == {"a.txt": "modified", "b.txt": "modified"}
    sc = c.execute("SELECT * FROM session_commit").fetchall()
    assert [(x["session_id"], x["method"], x["tool_call_id"]) for x in sc] == [(s.sid, "agent_commit", tc_id(c, s.sid, call))]
    assert sc[0]["matched_files"] == 2 and sc[0]["matched_edits"] == 1
    assert outcome(c, s.sid, kept) == (sha, 1)
    assert outcome(c, s.sid, lost) == (sha, 0)
    assert outcome(c, s.sid, other) == (None, None)
    assert tc_id(c, s.sid, failed) and not c.execute("SELECT 1 FROM session_commit WHERE tool_call_id = ?",
                                                     (tc_id(c, s.sid, failed),)).fetchone()
    # idempotent: a second ingest / a full link changes nothing
    before = [tuple(x) for x in c.execute("SELECT session_id, commit_id, method, matched_files, matched_edits FROM session_commit")]
    commits.link_all(c)
    ingest(c)
    assert [tuple(x) for x in c.execute("SELECT session_id, commit_id, method, matched_files, matched_edits FROM session_commit")] == before
    assert db.one(c, 'SELECT count(*) FROM "commit"') == 1


def test_cd_prefix_decides_the_repo_and_pr_links(c, env, tmp_path):
    home = Repo(tmp_path / "home")
    sub = Repo(tmp_path / "home" / "nested")
    sub.write("x.txt", "x\n")
    sha, out = sub.commit("nested work")
    git(home.path, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    s = Transcript(env, home.path, T0)
    s.bash(f"cd {sub.path} && git commit -m 'nested work'", out, T0 + MIN)
    s.bash("gh pr create --fill", "Creating pull request\nhttps://github.com/acme/widgets/pull/42\n", T0 + 2 * MIN)
    s.bash("gh pr create --fill", "https://github.com/other/repo/pull/7\n", T0 + 3 * MIN)
    s.save()
    ingest(c)
    rid = db.one(c, 'SELECT git_repo_id FROM "commit" WHERE sha = ?', sha)
    assert db.one(c, "SELECT common_dir FROM git_repo WHERE git_repo_id = ?", rid) == sub.common_dir
    prs = c.execute("SELECT repository, pr_number, url, session_id FROM pr_link").fetchall()
    assert [tuple(p) for p in prs] == [("acme/widgets", 42, "https://github.com/acme/widgets/pull/42", s.sid)]


# ------------------------------------------------------------------ A5 + A9: scan, short sha upgrade
def test_scan_and_short_sha_upgrade_in_place(c, env, tmp_path):
    r = Repo(tmp_path / "moving")
    r.write("a.txt", "one\n")
    base, _ = r.commit("before the session", date=T0 - 2 * dt.timedelta(hours=1))
    r.write("a.txt", "one\ntwo\n")
    sha, out = r.commit("by the agent", date=T0)
    s = Transcript(env, r.path, T0 - MIN)
    s.bash("git commit -am 'by the agent'", out, T0)
    s.save()
    away = str(tmp_path / "away")
    shutil.move(r.path, away)                 # the repo is not on disk at ingest
    ingest(c)
    rows = c.execute('SELECT commit_id, sha, enriched FROM "commit"').fetchall()
    assert len(rows) == 1 and len(rows[0]["sha"]) < 40 and rows[0]["enriched"] == 0 and sha.startswith(rows[0]["sha"])
    cid = rows[0]["commit_id"]
    assert commits.scan_now(c)["scanned"] == 0               # not on disk: skipped silently
    shutil.move(away, r.path)
    r.write("b.txt", "outside\n")
    outside, _ = r.commit("outside any session")
    out = commits.scan_now(c)
    assert out["scanned"] == 1 and out["new_commits"] == 2   # base + outside; the agent's commit is not new
    row = c.execute('SELECT * FROM "commit" WHERE commit_id = ?', (cid,)).fetchone()
    assert row["sha"] == sha and row["discovered_via"] == "bash_output" and row["enriched"] == 1
    assert link_method(c, s.sid, sha) == "agent_commit"
    assert {x[0]: x[1] for x in c.execute('SELECT sha, discovered_via FROM "commit"')} == {
        base: "scan", sha: "bash_output", outside: "scan"}
    assert commits.scan_now(c)["new_commits"] == 0


# ------------------------------------------------------------------ A6 + A7 + A8: window, precedence, unshipped
def test_window_precedence_and_unshipped(c, env, tmp_path):
    r1, r2 = Repo(tmp_path / "one"), Repo(tmp_path / "two")
    for r in (r1, r2):
        r.write("src/f.txt", "old\n")
        r.commit("base", date=T0 - 30 * DAY)
    tc = T0 - 10 * MIN
    early = Transcript(env, r1.path, tc - 16 * DAY)
    e_early = early.edit(r1.p("src/f.txt"), "old", "old\nnew text", tc - 15 * DAY)
    late = Transcript(env, r1.path, tc + MIN)
    e_late = late.edit(r1.p("src/f.txt"), "old", "old\nnew text", tc + 2 * MIN)
    elsewhere = Transcript(env, r2.path, tc - 5 * MIN)
    elsewhere.edit(r2.p("src/f.txt"), "old", "old\nnew text", tc - 4 * MIN)
    pending = Transcript(env, r1.path, tc - 3 * MIN)
    e_pend = pending.edit(r1.p("docs/later.md"), "", "a later note", tc - 2 * MIN)
    for t in (early, late, elsewhere, pending):
        t.save()
    ingest(c)
    assert [e["tool_call_id"] for e in commits.unshipped(c, pending.sid)["edits"]] == [tc_id(c, pending.sid, e_pend)]

    # a commit touching src/f.txt WITHOUT the edit's text: files
    r1.write("src/f.txt", "old\nsomething else\n")
    sha1, _ = r1.commit("not the edit", date=tc)
    res = commits.receive(c, {"sha": sha1, "common_dir": r1.common_dir, "branch": "main"})
    assert res["queued"] is False and res["linked"] == 1
    assert link_method(c, late.sid, sha1) == "files"
    assert link_method(c, early.sid, sha1) is None          # 15 days before: outside the window
    assert link_method(c, elsewhere.sid, sha1) is None      # same relative path, other repo
    assert outcome(c, late.sid, e_late) == (sha1, 0)
    assert outcome(c, early.sid, e_early) == (None, None)

    # the same commit becomes content once the text is found (a later run): never back to files
    with db.write(c):
        c.execute("UPDATE session_commit SET method = 'files'")
    r1.write("src/f.txt", "old\nnew text\n")
    r1.write("docs/later.md", "a later note\n")
    sha2, _ = r1.commit("the edit", date=tc + 3 * MIN)
    commits.receive(c, {"sha": sha2, "toplevel": r1.path})
    assert link_method(c, late.sid, sha2) == "content"
    assert outcome(c, late.sid, e_late) == (sha2, 1)        # newest commit in which it survived
    assert commits.unshipped(c, pending.sid)["edits"] == []
    assert outcome(c, pending.sid, e_pend) == (sha2, 1)
    commits.link_all(c)
    assert link_method(c, late.sid, sha2) == "content"
    assert link_method(c, late.sid, sha1) == "files"
    # agent_commit wins over both and is never downgraded
    with db.write(c):
        commits._upsert_link(c, late.sid, db.one(c, 'SELECT commit_id FROM "commit" WHERE sha = ?', sha2), "agent_commit", None, None, None)
    commits.link_all(c)
    assert link_method(c, late.sid, sha2) == "agent_commit"


# ------------------------------------------------------------------ A3 + A4 + A10: HTTP, hooks, queue, health
def _http(base, path, body=None):
    req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def cli(*args, check=True):
    p = subprocess.run([sys.executable, "-m", "forks", *args], cwd=REPO, env=dict(os.environ), capture_output=True,
                       text=True, timeout=120)
    if check:
        assert p.returncode == 0, (args, p.stdout, p.stderr)
    return p


def wait_for(fn, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return fn()


def test_http_api_and_hooks(gitenv, env, tmp_path, monkeypatch):
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    r = Repo(tmp_path / "web")
    r.write("a.txt", "one\n")
    r.commit("base", date=T0 - 3 * dt.timedelta(hours=1))
    local_mark = tmp_path / "local-ran"
    with open(os.path.join(r.path, ".git", "hooks", "post-commit"), "w") as f:
        f.write(f"#!/bin/sh\necho ran >> '{local_mark}'\nexit 1\n")
    os.chmod(os.path.join(r.path, ".git", "hooks", "post-commit"), 0o755)
    prev = tmp_path / "prev-hooks"
    prev.mkdir()
    git(r.path, "config", "--global", "core.hooksPath", str(prev))
    s = Transcript(env, r.path, T0)
    e1 = s.edit(r.p("a.txt"), "one", "one\nfrom the agent", T0 + MIN)
    s.save()

    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        server.SERVICE.scheduler.first_sweep_done.wait(30)
        assert _http(base, "/api/ingest", {})[0] == 200
        with open(os.path.join(str(env.home), "port")) as f:
            assert int(f.read()) == httpd.server_address[1]

        # validation
        assert _http(base, "/api/commits", {"common_dir": r.common_dir})[0] == 400
        assert _http(base, "/api/commits", {"sha": "xyz1234", "common_dir": r.common_dir})[0] == 400
        assert _http(base, "/api/commits", {"sha": "abcdef1"})[0] == 400
        assert _http(base, "/api/commits", {"sha": "abcdef1", "common_dir": str(tmp_path / "nope" / ".git")})[0] == 404
        assert _http(base, "/api/commits?session=" + str(uuid.uuid4()))[0] == 404

        # the hook: install, a real commit reaches the app, the local and the previous hooks still run
        st = json.loads(cli("hook", "install").stdout)
        assert st["installed"] and st["hooks_path_set"] and st["previous"] == str(prev)
        r.write("a.txt", "one\nfrom the agent\n")
        sha, _ = r.commit("by hand")
        st, body = wait_for(lambda: (lambda x: x if x[0] == 200 else None)(_http(base, "/api/commits?sha=" + sha)))
        assert body["commit"]["discovered_via"] == "hook" and body["commit"]["sha"] == sha
        assert body["commit"]["files"] == ["a.txt"]
        assert [(x["session_id"], x["method"], x["matched_edits"]) for x in body["sessions"]] == [(s.sid, "content", 1)]
        assert local_mark.read_text().count("ran") == 1
        st, lst = _http(base, "/api/commits?session=" + s.sid)
        assert [(x["sha"], x["method"], x["edits"]) for x in lst["commits"]] == [(sha, "content", {"total": 1, "survived": 1, "lost": 0})]
        assert _http(base, "/api/commits?unshipped=" + s.sid)[1] == {"edits": []}
        assert _http(base, "/api/commits?sha=" + sha[:7])[0] == 200
        # a second identical POST changes nothing
        snap = lambda: [db.one(c2, f'SELECT count(*) FROM "{t}"') for t in ("commit", "commit_file", "session_commit", "edit_outcome")]
        c2 = db.connect()
        before = snap()
        for _ in range(2):
            st, res = _http(base, "/api/commits", {"sha": sha, "common_dir": r.common_dir, "branch": "main", "hook": "post-commit"})
            assert st == 200 and res["linked"] == 1 and res["queued"] is False
        assert snap() == before
        st, sess = _http(base, "/api/session?id=" + s.sid)
        assert sess["commit_count"] == 1 and sess["commits"][0]["short_sha"] == sha[:7]
        st, tree = _http(base, "/api/tree?id=" + s.sid)
        assert tree["nodes"][0]["commit_count"] == 1
        st, h = _http(base, "/api/health")
        assert h["ok"] and h["commits"]["commits"] >= 2 and h["commits"]["links"] == 1 and h["commits"]["queue_pending"] == 0
        assert outcome(c2, s.sid, e1) == (sha, 1)
        c2.close()
        st, sc = _http(base, "/api/commits/scan", {})
        # the base commit was found by the first sweep's scan (the transcript existed at start)
        assert st == 200 and set(sc) == {"repos", "scanned", "new_commits", "linked"} and sc["new_commits"] == 0
        c3 = db.connect()
        assert db.one(c3, 'SELECT count(*) FROM "commit" WHERE discovered_via = \'scan\'') == 1
        c3.close()
    finally:
        httpd.shutdown()
        server.SERVICE.stop()
    assert not os.path.exists(os.path.join(str(env.home), "port"))

    # app down: the commit succeeds, lands in the queue file, the next sweep records it
    r.write("a.txt", "one\nfrom the agent\nwhile down\n")
    t = time.time()
    sha_q, _ = r.commit("while the app is down")
    assert time.time() - t < 10
    qf = os.path.join(str(env.home), "commit-queue.jsonl")
    lines = [json.loads(x) for x in open(qf) if x.strip()]
    assert [x["sha"] for x in lines] == [sha_q] and lines[0]["branch"] == "main"
    assert os.path.realpath(lines[0]["common_dir"]) == r.common_dir and lines[0]["hook"] == "post-commit"
    conn = db.connect()
    try:
        from forks.ingest.scheduler import Scheduler
        Scheduler(None).sweep_once(conn)
        row = conn.execute('SELECT discovered_via FROM "commit" WHERE sha = ?', (sha_q,)).fetchone()
        assert row and row[0] == "hook"
        assert open(qf).read() == ""
        assert db.one(conn, "SELECT status FROM commit_queue") == "done"
        # export carries the new tables; health stays ok
        path = db.export_app_data(conn, str(tmp_path / "export.json"))
        tables = json.load(open(path))["tables"]
        assert {"commit", "commit_file", "session_commit", "edit_outcome", "commit_queue"} <= set(tables)
        assert len(tables["commit"]) == db.one(conn, 'SELECT count(*) FROM "commit"')
    finally:
        conn.close()

    # uninstall restores the previous core.hooksPath
    out = json.loads(cli("hook", "uninstall").stdout)
    assert out["restored"] == str(prev) and not out["installed"]
    assert git(r.path, "config", "--global", "--get", "core.hooksPath").stdout.strip() == str(prev)
    git(r.path, "config", "--global", "--unset", "core.hooksPath")
    cli("hook", "install")
    cli("hook", "uninstall")
    assert git(r.path, "config", "--global", "--get", "core.hooksPath", check=False).returncode == 1

    # CLI: list / show / link / scan, health ok, purge dry run still works
    lst = json.loads(cli("commits", "list", s.sid).stdout)
    assert {x["sha"] for x in lst["commits"]} >= {sha}
    shown = json.loads(cli("commits", "show", sha[:10]).stdout)
    assert shown["commit"]["sha"] == sha and shown["sessions"][0]["session_id"] == s.sid
    assert cli("commits", "show", "0000000", check=False).returncode == 1
    assert json.loads(cli("commits", "link").stdout)["edits_checked"] >= 1
    assert json.loads(cli("commits", "scan").stdout)["new_commits"] == 0
    assert json.loads(cli("health").stdout)["ok"]
    cli("purge")


def test_hook_scripts_are_posix_and_never_fail(gitenv, env, tmp_path):
    for name in hooks.HOOK_NAMES:
        p = tmp_path / name
        p.write_text(hooks.script(name))
        assert subprocess.run(["sh", "-n", str(p)]).returncode == 0
    # no curl on PATH, no port file: the commit still succeeds and the queue gets the line; post-rewrite on amend
    hooks.install()
    r = Repo(tmp_path / "nocurl")
    r.write("a.txt", "a\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("git", "sh", "cat", "sed", "tr", "awk", "date", "mktemp", "rm", "mkdir", "dirname", "basename"):
        w = shutil.which(tool)
        if w:
            os.symlink(w, bindir / tool)
    e = dict(os.environ, PATH=str(bindir))    # no curl: the hooks fall back to the queue file
    base = ["git", "-c", "user.name=T", "-c", "user.email=t@e.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(base + ["add", "-A"], cwd=r.path, env=e, check=True, timeout=60)
    subprocess.run(base + ["commit", "-q", "-m", "first"], cwd=r.path, env=e, check=True, timeout=60)
    sha = git(r.path, "rev-parse", "HEAD").stdout.strip()
    subprocess.run(base + ["commit", "-q", "--amend", "-m", "first, amended"], cwd=r.path, env=e, check=True, timeout=60)
    sha2 = git(r.path, "rev-parse", "HEAD").stdout.strip()
    lines = [json.loads(x) for x in open(hooks.queue_path()) if x.strip()]
    # --amend runs post-commit (new sha) and post-rewrite (old -> new on stdin); deliveries are idempotent
    assert [(x["sha"], x["hook"]) for x in lines] == [(sha, "post-commit"), (sha2, "post-commit"), (sha2, "post-rewrite")]
    hooks.uninstall()


def test_old_databases_and_ingest_never_raise(c, env, tmp_path, monkeypatch):
    """git failures inside ingest are logged, never raised; the sweep survives a broken queue line."""
    r = Repo(tmp_path / "x")
    r.write("a.txt", "a\n")
    sha, out = r.commit("c")
    s = Transcript(env, r.path, T0)
    s.bash("git commit -m c", out, T0 + MIN)
    s.save()
    monkeypatch.setattr(commits, "_git", lambda *a, **k: (_ for _ in ()).throw(commits.CommitError("boom")))
    stats = ingest(c)
    assert stats["commit_link"]["agent_commits"] == 1
    with open(commits.queue_path(), "w") as f:
        f.write("not json\n")
    out = commits.sweep(c, scan=False)
    assert out["queue_file"] == 1
    assert db.one(c, "SELECT status FROM commit_queue") == "failed"


# ------------------------------------------------------------------ method 1 without git's bracket line (round 2)
def _commit_at(r, rel, text, msg, at):
    r.write(rel, text)
    git(r.path, "add", "-A")
    git(r.path, "commit", "-q", "-m", msg, date=at)
    return git(r.path, "rev-parse", "HEAD").stdout.strip()


def test_quiet_commit_resolved_by_time_and_oneline_hint(c, env, tmp_path):
    r = Repo(tmp_path / "quiet")
    old = _commit_at(r, "a.txt", "a\n", "old base", T0 - 3 * dt.timedelta(hours=1))
    s = Transcript(env, r.path, T0 - 10 * MIN)
    # 1. `git commit -q ... && git log --oneline -3`, repo on disk: the commit made during the call
    t1 = T0 - 8 * MIN
    sha1 = _commit_at(r, "a.txt", "a\nb\n", "quiet one", t1)
    log1 = git(r.path, "log", "--oneline", "-3").stdout
    call1 = s.bash('git add -A && git commit -q -m "quiet one" && git log --oneline -3', log1, t1)
    # 2. `git commit -q` with no output at all
    t2 = T0 - 6 * MIN
    sha2 = _commit_at(r, "a.txt", "a\nb\nc\n", "silent", t2)
    call2 = s.bash('git commit -qam "silent"', "", t2)
    # 3. a chained command whose commit failed but whose `git log` printed older commits: nothing new
    t3 = T0 - 4 * MIN
    s.bash('git commit -m "again"; git log --oneline -2', "On branch main\nnothing to commit, working tree clean\n"
           + git(r.path, "log", "--oneline", "-2").stdout, t3)
    s.save()
    ingest(c)
    rows = {x["sha"]: x for x in c.execute('SELECT * FROM "commit"')}
    assert set(rows) == {sha1, sha2}                         # not the old base, nothing from the failed call
    assert all(x["discovered_via"] == "bash_output" and x["enriched"] == 1 for x in rows.values())
    assert rows[sha1]["subject"] == "quiet one" and rows[sha1]["branch"] == "main"
    links = {x["commit_id"]: (x["method"], x["tool_call_id"]) for x in c.execute("SELECT * FROM session_commit")}
    assert links == {rows[sha1]["commit_id"]: ("agent_commit", tc_id(c, s.sid, call1)),
                     rows[sha2]["commit_id"]: ("agent_commit", tc_id(c, s.sid, call2))}
    assert old not in rows


def test_oneline_hint_when_repo_absent_then_upgraded(c, env, tmp_path):
    r = Repo(tmp_path / "gone")
    _commit_at(r, "a.txt", "a\n", "base", T0 - 3 * dt.timedelta(hours=1))
    s = Transcript(env, r.path, T0 - 10 * MIN)
    t1 = T0 - 8 * MIN
    sha1 = _commit_at(r, "a.txt", "a\nb\n", "hinted", t1)
    s.bash('git commit -q -am "hinted" && git log --oneline -3', git(r.path, "log", "--oneline", "-3").stdout, t1)
    # a failed commit followed by git log: the hint must not take the old head for a new commit
    s.bash('git commit -m "x"; git log --oneline -1', "nothing to commit, working tree clean\n"
           + git(r.path, "log", "--oneline", "-1").stdout, T0 - 6 * MIN)
    # hex-looking output without git log / rev-parse in the command: ignored
    s.bash('git commit -q -m "y" && echo deadbeef1 done', "deadbeef1 done\n", T0 - 5 * MIN)
    s.save()
    away = str(tmp_path / "away")
    shutil.move(r.path, away)
    ingest(c)
    rows = c.execute('SELECT commit_id, sha, subject, enriched FROM "commit"').fetchall()
    assert [(x["sha"], x["subject"], x["enriched"]) for x in rows] == [(sha1[:7], "hinted", 0)]
    cid = rows[0]["commit_id"]
    assert link_method(c, s.sid, sha1) == "agent_commit"
    shutil.move(away, r.path)
    commits.scan_now(c)
    row = c.execute('SELECT sha, discovered_via, enriched FROM "commit" WHERE commit_id = ?', (cid,)).fetchone()
    assert tuple(row) == (sha1, "bash_output", 1)


def test_link_backfill_turns_older_links_into_agent_commit(c, env, tmp_path):
    r = Repo(tmp_path / "old-db")
    _commit_at(r, "a.txt", "a\n", "base", T0 - 3 * dt.timedelta(hours=1))
    s = Transcript(env, r.path, T0 - 10 * MIN)
    s.edit(r.p("a.txt"), "a", "a\nedited", T0 - 9 * MIN)
    t1 = T0 - 8 * MIN
    sha = _commit_at(r, "a.txt", "a\nedited\n", "agent made", t1)
    s.bash('git commit -q -am "agent made"', "", t1)
    s.save()
    ingest(c)
    # what a database from before this method looked like: the commit known from a scan, linked as content
    with db.write(c):
        c.execute("UPDATE session_commit SET method = 'content', tool_call_id = NULL")
        c.execute('UPDATE "commit" SET discovered_via = \'scan\'')
    assert link_method(c, s.sid, sha) == "content"
    commits.link_all(c)
    assert link_method(c, s.sid, sha) == "agent_commit"
    assert db.one(c, 'SELECT discovered_via FROM "commit"') == "scan"      # the original discovery is kept


# ------------------------------------------------------------------ batch enrichment (round 2)
def _fast_import(r, n, start):
    """n commits on main, one second apart from `start`, each touching one of 50 files (git fast-import)."""
    lines = []
    for i in range(n):
        t = int(start.timestamp()) + i
        msg = f"commit {i}"
        body = f"line {i}\n"
        lines += [f"commit refs/heads/main", f"mark :{i + 1}",
                  f"committer Tester <tester@example.invalid> {t} +0000", f"data {len(msg)}", msg]
        if i:
            lines.append(f"from :{i}")
        lines += [f"M 100644 inline f{i % 50}.txt", f"data {len(body)}", body.rstrip("\n"), ""]
    subprocess.run(["git", "fast-import", "--quiet"], cwd=r.path, input=("\n".join(lines) + "\n").encode(),
                   check=True, timeout=120, capture_output=True)


def test_first_scan_of_thousands_of_commits_is_batched(c, env, tmp_path):
    r = Repo(tmp_path / "big")
    n = 3000
    start = NOW - dt.timedelta(hours=3)
    _fast_import(r, n, start)
    git(r.path, "checkout", "-q", "main")
    s = Transcript(env, r.path, start - MIN)
    s.edit(r.p("f7.txt"), "", "line 7", start)
    s.save()
    ingest(c)
    t = time.time()
    out = commits.scan_now(c)
    took = time.time() - t
    print(f"first scan of {n} commits: {took:.1f} s")
    assert out["new_commits"] == n and took < 30, (out, took)
    assert db.one(c, 'SELECT count(*) FROM "commit" WHERE enriched = 1') == n
    assert db.one(c, "SELECT count(*) FROM commit_file") == n
    one_row = c.execute("""SELECT f.path, f.change, f.additions FROM commit_file f JOIN "commit" k USING (commit_id)
                           WHERE k.subject = 'commit 57'""").fetchone()
    assert tuple(one_row) == ("f7.txt", "modified", 1)
    # the periodic sweep keeps a time budget: what is not enriched in time is left for the next sweep
    with db.write(c):
        c.execute('UPDATE "commit" SET enriched = 0')
    done, failed, left = commits.enrich_many(c, [x[0] for x in c.execute('SELECT commit_id FROM "commit"')], budget_s=0)
    assert failed == [] and len(done) == commits.ENRICH_BATCH and len(left) == n - commits.ENRICH_BATCH
