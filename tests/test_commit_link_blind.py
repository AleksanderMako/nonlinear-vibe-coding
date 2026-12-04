"""Blind (black-box) suite for "Commit link", written from docs/features/commit-link.md alone.

The author did not read the implementation. Everything goes through the HTTP API of a server
started in-process (as in tests/test_merge_blind.py), through `python -m forks ...`
subprocesses, real git repositories built in tmp_path, and read-only queries of the tables
the spec names. Each test cites the acceptance item (A1-A10) or the additional criterion
(B1-B31) of docs/features/commit-link.test-plan.md that it checks.

Isolation: CLAUDE_FORKS_HOME is a temp dir (the `env` fixture), GIT_CONFIG_GLOBAL a temp
file, GIT_CONFIG_NOSYSTEM=1; an autouse fixture checks that the real global git config and
~/.claude/settings.json are byte-identical before and after every test.
"""
import datetime as dt
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

import pytest

from conftest import REPO

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
T0 = NOW - dt.timedelta(minutes=20)          # "the commit time" of most scenarios
MIN = dt.timedelta(minutes=1)
HOUR = dt.timedelta(hours=1)
DAY = dt.timedelta(days=1)
NAME, EMAIL = "Blind Tester", "blind@example.invalid"


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def wait_for(fn, timeout=15.0, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


# ------------------------------------------------------------------ safety (B28)

def _fingerprint():
    home = os.path.expanduser("~")
    out = {}
    for p in (os.path.join(home, ".gitconfig"), os.path.join(home, ".config", "git", "config"),
              os.path.join(home, ".claude", "settings.json"), os.path.join(home, ".claude", "settings.local.json")):
        try:
            with open(p, "rb") as f:
                out[p] = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            out[p] = None
    return out


@pytest.fixture(autouse=True)
def real_config_untouched():
    """B28: the real global git config and ~/.claude settings are never written."""
    before = _fingerprint()
    yield
    assert _fingerprint() == before, "the real ~/.gitconfig or ~/.claude settings changed"


# ------------------------------------------------------------------ git

@pytest.fixture
def g(env, tmp_path, monkeypatch):
    """Git isolated from the machine: a temp global config, no system config, fixed identity."""
    cfg = tmp_path / "gitconfig-global"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for k, v in (("GIT_AUTHOR_NAME", NAME), ("GIT_AUTHOR_EMAIL", EMAIL),
                 ("GIT_COMMITTER_NAME", NAME), ("GIT_COMMITTER_EMAIL", EMAIL)):
        monkeypatch.setenv(k, v)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE",
              "GIT_COMMON_DIR"):
        monkeypatch.delenv(k, raising=False)
    return cfg


def git(*args, cwd=None, date=None, check=True, inp=None):
    e = dict(os.environ)
    if date is not None:
        stamp = "@%d +0000" % int(date.timestamp())
        e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = stamp
    p = subprocess.run(["git", "-c", "user.name=" + NAME, "-c", "user.email=" + EMAIL, "-c", "commit.gpgsign=false",
                        *args], cwd=cwd, env=e, capture_output=True, text=True, timeout=60, input=inp)
    if check and p.returncode != 0:
        raise AssertionError("git %s failed: %s %s" % (args, p.stdout, p.stderr))
    return p


def global_hooks_path():
    p = git("config", "--global", "--get", "core.hooksPath", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


class Repo:
    def __init__(self, path, branch="main"):
        os.makedirs(path, exist_ok=True)
        self.path = os.path.realpath(str(path))
        git("init", "-q", "-b", branch, self.path)

    def p(self, rel):
        return os.path.join(self.path, rel)

    def git(self, *args, **kw):
        kw.setdefault("cwd", self.path)
        return git(*args, **kw)

    def write(self, rel, text):
        fp = self.p(rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f:
            f.write(text)

    def commit(self, msg, date=None, extra=()):
        """Commit everything; returns (full sha, git's own stdout: '[branch sha] subject ...')."""
        return commit_in(self.path, msg, date, extra)

    def sha(self, ref="HEAD"):
        return self.git("rev-parse", ref).stdout.strip()

    @property
    def common_dir(self):
        d = self.git("rev-parse", "--git-common-dir").stdout.strip()
        return os.path.realpath(os.path.join(self.path, d))


def commit_in(path, msg, date=None, extra=()):
    git("add", "-A", cwd=path)
    out = git("commit", *extra, "-m", msg, cwd=path, date=date).stdout
    return git("rev-parse", "HEAD", cwd=path).stdout.strip(), out


def bracket_line(out):
    return next(l for l in out.splitlines() if l.startswith("["))


# ------------------------------------------------------------------ transcripts

class Session:
    """A Claude Code transcript (.jsonl) in <claude dir>/projects/<encoded cwd>/<id>.jsonl."""

    def __init__(self, env, cwd, start, prompt="Please change the code", branch="main", sid=None):
        self.env, self.cwd, self.branch = env, cwd, branch
        self.sid = sid or str(uuid.uuid4())
        self.lines, self.prev, self.k = [], None, 0
        enc = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        self.path = os.path.join(str(env.claude), "projects", enc, self.sid + ".jsonl")
        self._base(start, type="user", message={"role": "user", "content": prompt},
                   promptId="p-" + uuid.uuid4().hex[:8], entrypoint="cli")

    def _base(self, at, **kw):
        self.k += 1
        u = "%s-%04d" % (self.sid[:8], self.k)
        o = {"parentUuid": self.prev, "isSidechain": False, "userType": "external", "cwd": self.cwd,
             "sessionId": self.sid, "version": "2.1.326", "gitBranch": self.branch, "uuid": u, "timestamp": iso(at)}
        o.update(kw)
        self.prev = u
        self.lines.append(o)
        return u

    def _asst(self, at, content, stop):
        mid = "msg_" + uuid.uuid4().hex[:16]
        return self._base(at, type="assistant", requestId="req_" + mid,
                          message={"model": "claude-haiku-5-5", "id": mid, "type": "message", "role": "assistant",
                                   "content": content, "stop_reason": stop,
                                   "usage": {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 0,
                                             "cache_read_input_tokens": 100, "service_tier": "standard"}})

    def tool(self, name, inp, result, tur, at, is_error=False, result_delay=1):
        cid = "toolu_" + uuid.uuid4().hex[:22]
        a = self._asst(at, [{"type": "tool_use", "id": cid, "name": name, "input": inp}], "tool_use")
        block = {"type": "tool_result", "tool_use_id": cid, "content": result}
        if is_error:
            block["is_error"] = True
        self._base(at + dt.timedelta(seconds=result_delay), type="user", message={"role": "user", "content": [block]},
                   toolUseResult=tur, sourceToolAssistantUUID=a, entrypoint="cli")
        return cid

    def bash(self, command, output, at, is_error=False, result_delay=1):
        tur = ("Error: " + output) if is_error else {"stdout": output, "stderr": "", "interrupted": False,
                                                       "isImage": False}
        return self.tool("Bash", {"command": command, "description": "Run a command"}, output, tur, at, is_error,
                         result_delay)

    def edit(self, path, old, new, at):
        return self.tool("Edit", {"file_path": path, "old_string": old, "new_string": new, "replace_all": False},
                         "The file %s has been updated successfully." % path,
                         {"filePath": path, "oldString": old, "newString": new, "originalFile": "",
                          "structuredPatch": [], "userModified": False, "replaceAll": False}, at)

    def write(self, path, content, at):
        return self.tool("Write", {"file_path": path, "content": content}, "File created successfully at: " + path,
                         {"type": "create", "filePath": path, "content": content, "structuredPatch": []}, at)

    def multiedit(self, path, pairs, at):
        edits = [{"old_string": o, "new_string": n, "replace_all": False} for o, n in pairs]
        return self.tool("MultiEdit", {"file_path": path, "edits": edits},
                         "Applied %d edits to %s" % (len(edits), path),
                         {"filePath": path, "edits": edits, "originalFileContents": "", "structuredPatch": [],
                          "userModified": False}, at)

    def reply(self, text, at):
        self._asst(at, [{"type": "text", "text": text}], "end_turn")

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "wb") as f:
            for o in self.lines:
                f.write(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        return self


# ------------------------------------------------------------------ app

class App:
    def __init__(self, env, base, httpd, svc):
        self.env, self.base, self.httpd, self.svc = env, base, httpd, svc
        self.port = httpd.server_address[1]

    def _call(self, req, timeout=90):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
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

    def ingest(self):
        st, out = self.post("/api/ingest", {})
        assert st == 200, (st, out)
        return out

    def commits(self, sid):
        st, out = self.get("/api/commits?session=" + sid)
        assert st == 200, (st, out)
        return out["commits"]

    def commit(self, sha):
        return self.get("/api/commits?sha=" + sha)

    def found(self, sha):
        st, out = self.commit(sha)
        return out if st == 200 else None

    def post_commit(self, repo, sha, **kw):
        body = {"sha": sha, "common_dir": repo.common_dir, "toplevel": repo.path, "branch": "main",
                "hook": "post-commit", "time": iso(NOW)}
        body.update(kw)
        st, out = self.post("/api/commits", body)
        assert st == 200, (st, out)
        return out

    def scan(self):
        st, out = self.post("/api/commits/scan", {})
        assert st == 200, (st, out)
        return out

    def health(self):
        st, h = self.get("/api/health")
        assert st == 200, (st, h)
        return h

    def close(self):
        self.httpd.shutdown()
        self.svc.stop()
        try:
            self.httpd.server_close()
        except Exception:
            pass


@pytest.fixture
def apps(env, g, monkeypatch):
    """start() / stop(app) for an in-process server, several lifecycles per test allowed."""
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    running = []

    def start():
        server.SERVICE = None
        httpd = server.serve(0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        svc = server.SERVICE
        svc.scheduler.first_sweep_done.wait(30)
        deadline = time.time() + 30
        while time.time() < deadline and svc.scheduler.sweeps < 1:
            time.sleep(0.1)
        a = App(env, f"http://127.0.0.1:{httpd.server_address[1]}", httpd, svc)
        running.append(a)
        return a

    def stop(a):
        if a in running:
            running.remove(a)
            a.close()

    yield start, stop
    for a in list(running):
        a.close()


@pytest.fixture
def app(apps):
    return apps[0]()


# ------------------------------------------------------------------ database / cli

def dbq(env, sql, *args):
    c = sqlite3.connect(os.path.join(str(env.home), "forks.db"), timeout=20)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def one(env, sql, *args):
    rows = dbq(env, sql, *args)
    return rows[0][0] if rows else None


def tcid(env, sid, call_id):
    return one(env, "SELECT tool_call_id FROM tool_call WHERE session_id = ? AND call_id = ?", sid, call_id)


def commit_row(env, sha_prefix):
    rows = dbq(env, 'SELECT commit_id, sha, discovered_via, enriched, branch, subject, body, author_name, author_email, '
                    'committed_at, parents_json, git_repo_id FROM "commit" WHERE sha LIKE ? || \'%\'', sha_prefix)
    keys = ("commit_id", "sha", "discovered_via", "enriched", "branch", "subject", "body", "author_name",
            "author_email", "committed_at", "parents_json", "git_repo_id")
    return [dict(zip(keys, r)) for r in rows]


def outcome(env, sid, call_id):
    """(commit sha or None, survived) of an edit call's edit_outcome row, or 'missing'."""
    rows = dbq(env, 'SELECT c.sha, o.survived FROM edit_outcome o JOIN tool_call t ON t.tool_call_id = o.tool_call_id '
                    'LEFT JOIN "commit" c ON c.commit_id = o.commit_id WHERE t.session_id = ? AND t.call_id = ?',
               sid, call_id)
    return rows[0] if rows else "missing"


def methods(body):
    return {s["session_id"]: s["method"] for s in body["sessions"]}


def counts(env):
    out = {}
    for t in ("commit", "commit_file", "session_commit", "edit_outcome", "pr_link"):
        out[t] = one(env, 'SELECT count(*) FROM "%s"' % t)
    out["methods"] = sorted(dbq(env, "SELECT session_id, commit_id, method FROM session_commit"))
    out["outcomes"] = sorted(dbq(env, "SELECT tool_call_id, commit_id, survived FROM edit_outcome"),
                             key=lambda r: (r[0], r[1] or 0))
    out["shas"] = sorted(r[0] for r in dbq(env, 'SELECT sha FROM "commit"'))
    return out


def cli(*args, check=True, timeout=120):
    p = subprocess.run([sys.executable, "-m", "forks", *args], cwd=REPO, env=dict(os.environ),
                       capture_output=True, text=True, timeout=timeout)
    if check:
        assert p.returncode == 0, (args, p.returncode, p.stdout[-2000:], p.stderr[-2000:])
    return p


def make_exec(path, body):
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)


def queue_lines(env):
    fp = os.path.join(str(env.home), "commit-queue.jsonl")
    if not os.path.isfile(fp):
        return []
    out = []
    with open(fp, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    out.append({"_raw": line})
    return out


# ================================================================== Acceptance 1


def test_a1_bash_commit_recorded_on_ingest_with_agent_commit_link(app, env, tmp_path):
    """A1: a Bash `git commit` printing `[main <sha>] msg` gives a bash_output commit row and an
    agent_commit session_commit row pointing at that Bash call, after ingest alone."""
    r = Repo(tmp_path / "r1")
    r.write("a.txt", "alpha\n")
    r.commit("base", date=T0 - 2 * HOUR)
    s = Session(env, r.path, T0 - 10 * MIN)
    s.edit(r.p("a.txt"), "alpha", "alpha\nbeta gamma", T0 - 9 * MIN)
    r.write("a.txt", "alpha\nbeta gamma\n")
    sha, out = r.commit("Add beta", date=T0 - 5 * MIN)
    assert re.match(r"\[main [0-9a-f]{7,}\] Add beta", bracket_line(out))
    call = s.bash('git add -A && git commit -m "Add beta"', out, T0 - 5 * MIN)
    s.reply("Committed.", T0 - 4 * MIN)
    s.save()
    app.ingest()

    cs = wait_for(lambda: [c for c in app.commits(s.sid) if sha.startswith(c["sha"][:7])], 10)
    assert len(cs) == 1, app.commits(s.sid)
    c = cs[0]
    assert c["discovered_via"] == "bash_output" and c["method"] == "agent_commit"
    assert c["branch"] == "main" and c["subject"] == "Add beta"
    rows = commit_row(env, sha[:7])
    assert len(rows) == 1 and rows[0]["discovered_via"] == "bash_output"
    sc = dbq(env, "SELECT method, tool_call_id FROM session_commit WHERE session_id = ? AND commit_id = ?",
             s.sid, rows[0]["commit_id"])
    assert sc == [("agent_commit", tcid(env, s.sid, call))]
    assert tcid(env, s.sid, call) is not None


def test_a1_failed_git_commit_records_nothing(app, env, tmp_path):
    """A1: a failed `git commit` (is_error = 1, 'nothing to commit') records nothing."""
    r = Repo(tmp_path / "r1")
    r.write("a.txt", "alpha\n")
    r.commit("base", date=T0 - 2 * HOUR)
    s = Session(env, r.path, T0 - 10 * MIN)
    s.bash('git commit -m "nothing here"', "Exit code 1\nOn branch main\nnothing to commit, working tree clean",
           T0 - 9 * MIN, is_error=True)
    s.reply("Nothing to commit.", T0 - 8 * MIN)
    s.save()
    app.ingest()
    time.sleep(1)
    assert app.commits(s.sid) == []
    assert one(env, "SELECT count(*) FROM session_commit WHERE session_id = ?", s.sid) == 0
    assert one(env, 'SELECT count(*) FROM "commit"') == 0


# ================================================================== Acceptance 2


def test_a2_enrichment_and_edit_outcomes(app, env, tmp_path):
    """A2: with the repo on disk the Bash-discovered commit is enriched (full sha, author,
    committed_at, files with change kinds) and edit_outcome rows carry the right survived."""
    r = Repo(tmp_path / "r2")
    r.write("a.txt", "alpha\n")
    base, _ = r.commit("base", date=T0 - 2 * HOUR)
    s = Session(env, r.path, T0 - 12 * MIN)
    e_a = s.edit(r.p("a.txt"), "alpha", "alpha\nsurviving line", T0 - 11 * MIN)
    w_b = s.write(r.p("b.txt"), "draft one\n", T0 - 10 * MIN)
    e_b = s.edit(r.p("b.txt"), "draft one", "final two", T0 - 9 * MIN)
    e_c = s.edit(r.p("c.txt"), "x", "never committed", T0 - 8 * MIN)
    r.write("a.txt", "alpha\nsurviving line\n")
    r.write("b.txt", "final two\n")
    sha, out = r.commit("Change a and b", date=T0 - 5 * MIN)
    s.bash('git add a.txt b.txt && git commit -m "Change a and b"', out, T0 - 5 * MIN)
    s.reply("Done.", T0 - 4 * MIN)
    s.save()
    app.ingest()

    row = wait_for(lambda: [x for x in commit_row(env, sha[:7]) if x["enriched"] == 1], 15)
    assert row, commit_row(env, sha[:7])
    row = row[0]
    assert row["sha"] == sha
    assert row["author_name"] == NAME and row["author_email"] == EMAIL
    assert parse_iso(row["committed_at"]) == T0 - 5 * MIN
    assert json.loads(row["parents_json"]) == [base]
    files = {p: (ch, add) for p, ch, add in dbq(env, "SELECT path, change, additions FROM commit_file WHERE commit_id = ?",
                                               row["commit_id"])}
    assert set(files) == {"a.txt", "b.txt"}
    assert files["a.txt"][0] == "modified" and files["b.txt"][0] == "added"
    assert files["a.txt"][1] == 1 and files["b.txt"][1] == 1

    wait_for(lambda: outcome(env, s.sid, e_a) != "missing", 10)
    assert outcome(env, s.sid, e_a) == (sha, 1)
    assert outcome(env, s.sid, w_b) == (sha, 0)        # overwritten later in the session
    assert outcome(env, s.sid, e_b) == (sha, 1)
    assert outcome(env, s.sid, e_c) == (None, None)    # no linked commit touches c.txt

    c = [x for x in app.commits(s.sid) if x["sha"] == sha][0]
    assert c["edits"] == {"total": 3, "survived": 2, "lost": 1}
    assert sorted(c["files"]) == ["a.txt", "b.txt"]
    assert sha.startswith(c["short_sha"]) and 7 <= len(c["short_sha"]) < 40
    assert c["repo"]["common_dir"] == r.common_dir
    assert parse_iso(c["committed_at"]) == T0 - 5 * MIN


# ================================================================== Acceptance 3


def test_a3_post_records_enriches_links_and_is_idempotent(app, env, tmp_path):
    """A3: POST /api/commits from a known repo records (hook), enriches, links content / files;
    a second identical POST changes nothing. Also B14 (subject vs body of a multi-line message)."""
    r = Repo(tmp_path / "r3")
    r.write("a.txt", "start\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s1 = Session(env, r.path, T0 - 30 * MIN, prompt="add the s1 line")
    e1 = s1.edit(r.p("a.txt"), "start", "start\nline from s1", T0 - 29 * MIN)
    s1.save()
    s2 = Session(env, r.path, T0 - 25 * MIN, prompt="add the s2 line")
    e2 = s2.edit(r.p("a.txt"), "start", "start\nline from s2 that was dropped", T0 - 24 * MIN)
    s2.save()
    app.ingest()

    r.write("a.txt", "start\nline from s1\n")
    sha, _ = r.commit("Subject line\n\nBody one\nBody two", date=T0)
    out = app.post_commit(r, sha)
    assert out["queued"] is False and out["linked"] == 2
    assert out["commit"]["sha"] == sha
    st, body = app.commit(sha)
    assert st == 200, body
    assert body["commit"]["discovered_via"] == "hook" and body["commit"]["subject"] == "Subject line"
    assert body["commit"]["files"] == ["a.txt"]
    assert methods(body) == {s1.sid: "content", s2.sid: "files"}
    by = {x["session_id"]: x for x in body["sessions"]}
    assert by[s1.sid]["matched_edits"] == 1 and by[s2.sid]["matched_files"] == 1
    row = commit_row(env, sha)[0]
    assert row["enriched"] == 1 and "Body one" in row["body"] and "Body two" in row["body"]
    assert "Body" not in row["subject"]
    assert outcome(env, s1.sid, e1) == (sha, 1) and outcome(env, s2.sid, e2) == (sha, 0)

    before = counts(env)
    out2 = app.post_commit(r, sha)
    assert out2["commit"]["sha"] == sha and out2["queued"] is False
    assert counts(env) == before
    assert methods(app.commit(sha)[1]) == {s1.sid: "content", s2.sid: "files"}
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', sha) == "hook"


# ================================================================== Acceptance 4


def test_a4_hook_reaches_running_app_chains_and_uninstall_restores(apps, env, tmp_path):
    """A4 + B8 + B13: install sets core.hooksPath to <home>/git-hooks; a real commit reaches the
    running app (hook); the repo-local hook (even failing) and the previously configured hooks
    directory still run, with the same arguments; --amend reaches the app through the hooks;
    uninstall restores the previous core.hooksPath."""
    start, _stop = apps
    marks = tmp_path / "marks"
    marks.mkdir()
    prev = tmp_path / "prev-hooks"
    prev.mkdir()
    make_exec(prev / "post-commit", '#!/bin/sh\necho "prev-post-commit" >> "%s/prev"\nexit 0\n' % marks)
    make_exec(prev / "post-rewrite", '#!/bin/sh\necho "prev-post-rewrite $1" >> "%s/prev"\ncat >> "%s/prev-stdin"\n'
              'exit 0\n' % (marks, marks))
    git("config", "--global", "core.hooksPath", str(prev))

    r = Repo(tmp_path / "hooked")
    r.write("a.txt", "one\n")
    r.commit("base", date=T0 - 3 * HOUR)
    make_exec(os.path.join(r.path, ".git", "hooks", "post-commit"),
              '#!/bin/sh\necho "local-post-commit" >> "%s/local"\nexit 1\n' % marks)
    app = start()
    s = Session(env, r.path, T0 - 10 * MIN)
    s.edit(r.p("a.txt"), "one", "one\nhooked line", T0 - 9 * MIN)
    s.save()
    app.ingest()

    cli("hook", "install")
    hooks = os.path.join(str(env.home), "git-hooks")
    for n in ("post-commit", "post-rewrite"):
        fp = os.path.join(hooks, n)
        assert os.path.isfile(fp) and os.stat(fp).st_mode & stat.S_IXUSR, fp
    assert os.path.realpath(global_hooks_path()) == os.path.realpath(hooks)
    with open(os.path.join(hooks, "previous")) as f:
        assert os.path.realpath(f.read().strip()) == os.path.realpath(str(prev))
    st_on = cli("hook", "status").stdout

    r.write("a.txt", "one\nhooked line\n")
    p = r.git("commit", "-am", "hooked commit")
    assert p.returncode == 0
    sha = r.sha()
    body = wait_for(lambda: app.found(sha), 15)
    assert body, "the hook's commit never reached the app"
    assert body["commit"]["discovered_via"] == "hook" and body["commit"]["branch"] == "main"
    assert body["commit"]["sha"] == sha
    assert methods(body).get(s.sid) == "content"
    assert (marks / "local").read_text().count("local-post-commit") >= 1
    assert "prev-post-commit" in (marks / "prev").read_text()

    r.git("commit", "--amend", "-m", "hooked commit v2")
    sha2 = r.sha()
    assert sha2 != sha
    assert wait_for(lambda: app.found(sha2), 15), "amended commit never reached the app"
    assert app.found(sha), "the pre-amend commit row must stay"
    assert "prev-post-rewrite amend" in (marks / "prev").read_text()
    assert sha in (marks / "prev-stdin").read_text() and sha2 in (marks / "prev-stdin").read_text()

    cli("hook", "uninstall")
    assert os.path.realpath(global_hooks_path()) == os.path.realpath(str(prev))
    assert not os.path.exists(hooks)
    assert cli("hook", "status").stdout != st_on


def test_a4_app_down_queue_then_sweep_records(apps, env, tmp_path):
    """A4 + B12: with the app stopped (port file removed on clean stop) a hand commit succeeds
    quickly and lands in commit-queue.jsonl; the next sweep (next app start) records it as
    `hook` and the line leaves the file; the port file holds the app's port while it runs."""
    start, stop = apps
    r = Repo(tmp_path / "queued")
    r.write("a.txt", "one\n")
    r.commit("base", date=T0 - 4 * DAY)
    app = start()
    port_file = os.path.join(str(env.home), "port")
    assert os.path.isfile(port_file), "B12: <app data>/port is written on start"
    with open(port_file) as f:
        assert int(f.read().strip()) == app.port
    s = Session(env, r.path, T0 - 10 * MIN)
    s.save()
    app.ingest()
    stop(app)
    assert not os.path.exists(port_file), "B12: the port file is removed on clean stop"

    cli("hook", "install")
    r.write("a.txt", "one\ntwo\n")
    t = time.time()
    # dated before the first-scan window (earliest entry - 1 day) so that only the queue can record it
    p = r.git("commit", "-am", "made while the app is down", date=T0 - 3 * DAY)
    assert p.returncode == 0 and time.time() - t < 8
    sha = r.sha()
    lines = [x for x in queue_lines(env) if x.get("sha") == sha]
    assert len(lines) == 1, queue_lines(env)
    q = lines[0]
    assert q.get("branch") == "main"
    assert os.path.realpath(q.get("common_dir") or "") == r.common_dir or \
        os.path.realpath(q.get("toplevel") or "") == r.path

    app2 = start()
    body = wait_for(lambda: app2.found(sha), 30)
    assert body, "the queued commit was not recorded by the sweep"
    assert body["commit"]["discovered_via"] == "hook"
    assert wait_for(lambda: not [x for x in queue_lines(env) if x.get("sha") == sha], 15), queue_lines(env)
    statuses = [st for (st,) in dbq(env, "SELECT status FROM commit_queue WHERE payload_json LIKE '%' || ? || '%'", sha)]
    assert "pending" not in statuses
    assert wait_for(lambda: app2.health()["commits"]["queue_pending"] == 0, 10)
    cli("hook", "uninstall")
    assert global_hooks_path() is None


# ================================================================== Acceptance 5


def test_a5_scan_records_outside_commits_without_duplicates(app, env, tmp_path):
    """A5: the scan records commits made outside any session (scan), keeps rows known from
    methods 1 (bash_output) and 2 (hook) as they were, a second scan reports 0 new, and an
    incremental scan picks up a new commit."""
    r = Repo(tmp_path / "r5")
    r.write("a.txt", "zero\n")
    c0, _ = r.commit("outside base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 2 * HOUR)
    r.write("a.txt", "zero\none\n")
    c1, out1 = r.commit("by the agent", date=T0 - 2 * HOUR + MIN)
    s.bash('git commit -am "by the agent"', out1, T0 - 2 * HOUR + MIN)
    s.reply("ok", T0 - 2 * HOUR + 2 * MIN)
    s.save()
    app.ingest()
    assert wait_for(lambda: commit_row(env, c1[:7]), 10)
    r.write("a.txt", "zero\none\ntwo\n")
    c2, _ = r.commit("by hand, hooked", date=T0 - 90 * MIN)
    app.post_commit(r, c2)
    r.write("b.txt", "three\n")
    c3, _ = r.commit("by hand 3", date=T0 - 60 * MIN)
    r.write("b.txt", "three\nfour\n")
    c4, _ = r.commit("by hand 4", date=T0 - 30 * MIN)

    out = app.scan()
    assert set(out) >= {"repos", "scanned", "new_commits", "linked"}
    assert out["scanned"] >= 1 and out["new_commits"] == 3
    via = {c: one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', c) for c in (c0, c1, c2, c3, c4)}
    assert via == {c0: "scan", c1: "bash_output", c2: "hook", c3: "scan", c4: "scan"}
    rid = one(env, "SELECT git_repo_id FROM git_repo WHERE common_dir = ?", r.common_dir)
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ?', rid) == 5
    assert one(env, "SELECT commit_scanned_at FROM git_repo WHERE git_repo_id = ?", rid) is not None
    assert app.scan()["new_commits"] == 0
    r.write("b.txt", "five\n")
    c5, _ = r.commit("by hand 5")          # real time: after the previous scan
    assert app.scan()["new_commits"] == 1
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', c5) == "scan"
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ?', rid) == 6


# ================================================================== Acceptance 6 / B19


def _window_setup(env, tmp_path, offsets):
    """Repo R1 and R2 with the same relative path; one session per offset editing R1's file."""
    r1, r2 = Repo(tmp_path / "w1"), Repo(tmp_path / "w2")
    for r in (r1, r2):
        r.write("src/app.txt", "old line\n")
        r.commit("base", date=T0 - 40 * DAY)
    sess = {}
    for name, off in offsets.items():
        s = Session(env, r1.path, T0 + off - MIN, prompt="edit for " + name)
        s.edit(r1.p("src/app.txt"), "old line", "shared new line", T0 + off)
        s.save()
        sess[name] = s
    return r1, r2, sess


def test_a6_attribution_window_and_other_repo(app, env, tmp_path):
    """A6: an edit 15 days before the commit is not linked, 2 minutes after is, and an edit in
    another repo with the same relative path is not."""
    r1, r2, sess = _window_setup(env, tmp_path, {"before15d": -15 * DAY, "after2m": 2 * MIN})
    other = Session(env, r2.path, T0 - 6 * MIN, prompt="edit the other repo")
    other.edit(r2.p("src/app.txt"), "old line", "shared new line", T0 - 5 * MIN)
    other.save()
    app.ingest()
    r1.write("src/app.txt", "shared new line\n")
    sha, _ = r1.commit("ship it", date=T0)
    app.post_commit(r1, sha)
    st, body = app.commit(sha)
    assert st == 200
    assert methods(body) == {sess["after2m"].sid: "content"}
    assert app.commits(other.sid) == [] and app.commits(sess["before15d"].sid) == []


def test_b19_window_boundaries(app, env, tmp_path):
    """B19: [T - 14 days, T + 5 minutes]: 13 d 23 h before is linked, 14 d 1 h before and
    6 minutes after are not."""
    _r1, _r2, sess = _window_setup(env, tmp_path, {"in13d23h": -(14 * DAY - HOUR), "out14d1h": -(14 * DAY + HOUR),
                                                   "out6m": 6 * MIN, "in4m": 4 * MIN})
    app.ingest()
    r1 = _r1
    r1.write("src/app.txt", "shared new line\n")
    sha, _ = r1.commit("ship it", date=T0)
    app.post_commit(r1, sha)
    assert methods(app.commit(sha)[1]) == {sess["in13d23h"].sid: "content", sess["in4m"].sid: "content"}


# ================================================================== Acceptance 7


def test_a7_method_precedence(app, env, tmp_path):
    """A7: files -> content when a later run finds the surviving edit; never back; agent_commit
    wins over both and is not downgraded by `commits link`."""
    r = Repo(tmp_path / "r7")
    r.write("a.txt", "first\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 11 * MIN)
    s.edit(r.p("a.txt"), "first", "attempt one", T0 - 10 * MIN)
    s.save()
    app.ingest()
    r.write("a.txt", "final text\n")
    sha, out = r.commit("final", date=T0)
    app.post_commit(r, sha)
    assert methods(app.commit(sha)[1]) == {s.sid: "files"}

    e2 = s.edit(r.p("a.txt"), "attempt one", "final text", T0 + 2 * MIN)
    s.save()
    app.ingest()
    assert wait_for(lambda: methods(app.commit(sha)[1]).get(s.sid) == "content", 10), app.commit(sha)
    assert outcome(env, s.sid, e2) == (sha, 1)

    s.edit(r.p("a.txt"), "final text", "something later and lost", T0 + 3 * MIN)
    s.save()
    app.ingest()
    cli("commits", "link")
    assert methods(app.commit(sha)[1]) == {s.sid: "content"}

    call = s.bash('git commit -am "final"', out, T0 + 4 * MIN)
    s.save()
    app.ingest()
    assert wait_for(lambda: methods(app.commit(sha)[1]).get(s.sid) == "agent_commit", 10), app.commit(sha)
    cli("commits", "link")
    assert methods(app.commit(sha)[1]) == {s.sid: "agent_commit"}
    assert dbq(env, "SELECT tool_call_id FROM session_commit WHERE session_id = ?", s.sid) == [(tcid(env, s.sid, call),)]
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', sha) == "hook"


# ================================================================== Acceptance 8


def test_a8_unshipped_edits(app, env, tmp_path):
    """A8: ?unshipped= lists an edit on a file no commit touched and stops listing it once a
    commit containing its text is recorded."""
    r = Repo(tmp_path / "r8")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 11 * MIN)
    w = s.write(r.p("u.txt"), "unshipped text\n", T0 - 10 * MIN)
    v = s.edit(r.p("v.txt"), "x", "never shipped", T0 - 9 * MIN)
    s.save()
    app.ingest()

    def unshipped():
        st, out = app.get("/api/commits?unshipped=" + s.sid)
        assert st == 200, out
        return {e["tool_call_id"]: e for e in out["edits"]}

    tw, tv = tcid(env, s.sid, w), tcid(env, s.sid, v)
    got = wait_for(lambda: tw in unshipped() and unshipped(), 10)
    assert got and set(got) == {tw, tv}
    assert got[tw]["tool"] == "Write" and got[tw]["file_path"] == r.p("u.txt")
    assert parse_iso(got[tw]["called_at"]) == T0 - 10 * MIN
    r.write("u.txt", "unshipped text\n")
    sha, _ = r.commit("ship u", date=T0 - 5 * MIN)
    app.post_commit(r, sha)
    assert set(unshipped()) == {tv}
    assert outcome(env, s.sid, w) == (sha, 1)


# ================================================================== Acceptance 9


def _known_then_gone(app, env, tmp_path, name="r9"):
    """A repo the app knows (a session was ingested while it was on disk), then moved away."""
    r = Repo(tmp_path / name)
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s0 = Session(env, r.path, T0 - HOUR, prompt="look around")
    s0.save()
    app.ingest()
    assert one(env, "SELECT git_repo_id FROM git_repo WHERE common_dir = ?", r.common_dir) is not None
    away = r.path + ".away"
    os.rename(r.path, away)
    return r, away


@pytest.mark.parametrize("via", ["scan", "post"])
def test_a9_short_sha_upgraded_in_place(app, env, tmp_path, via):
    """A9: a short sha from method 1 (repo not on disk at ingest) is upgraded in place to the full
    sha by a later scan or POST, keeping its commit_id, its links and its discovered_via."""
    r, away = _known_then_gone(app, env, tmp_path)
    with open(os.path.join(away, "a.txt"), "w") as f:
        f.write("a\nb\n")
    sha, out = commit_in(away, "while away", date=T0 - 30 * MIN)
    short = re.match(r"\[main ([0-9a-f]+)\]", bracket_line(out)).group(1)
    assert 7 <= len(short) < 40
    s1 = Session(env, r.path, T0 - 31 * MIN)
    s1.bash('git commit -am "while away"', out, T0 - 30 * MIN)
    s1.reply("ok", T0 - 29 * MIN)
    s1.save()
    app.ingest()
    rows = wait_for(lambda: commit_row(env, short), 10)
    assert len(rows) == 1, rows
    cid = rows[0]["commit_id"]
    assert rows[0]["sha"] == short and rows[0]["enriched"] == 0 and rows[0]["discovered_via"] == "bash_output"
    assert rows[0]["branch"] == "main" and rows[0]["subject"] == "while away"
    assert dbq(env, "SELECT commit_id, method FROM session_commit WHERE session_id = ?", s1.sid) == [(cid, "agent_commit")]

    os.rename(away, r.path)
    assert r.sha() == sha
    if via == "scan":
        app.scan()
    else:
        app.post_commit(r, sha)
    rows = commit_row(env, short)
    assert len(rows) == 1, rows
    assert rows[0]["commit_id"] == cid and rows[0]["sha"] == sha and rows[0]["enriched"] == 1
    assert rows[0]["discovered_via"] == "bash_output"
    assert dbq(env, "SELECT commit_id, method FROM session_commit WHERE session_id = ?", s1.sid) == [(cid, "agent_commit")]
    assert [c["sha"] for c in app.commits(s1.sid)] == [sha]


# ================================================================== Acceptance 10 / B29 / B30 / B31


def _small_scenario(app, env, tmp_path, name="r10"):
    r = Repo(tmp_path / name)
    r.write("a.txt", "alpha\n")
    r.commit("base", date=T0 - 2 * HOUR)
    s = Session(env, r.path, T0 - 10 * MIN)
    s.edit(r.p("a.txt"), "alpha", "alpha\nshipped", T0 - 9 * MIN)
    s.edit(r.p("z.txt"), "z", "not shipped", T0 - 8 * MIN)
    r.write("a.txt", "alpha\nshipped\n")
    sha, out = r.commit("ship", date=T0 - 5 * MIN)
    s.bash('git commit -am "ship"', out, T0 - 5 * MIN)
    s.reply("ok", T0 - 4 * MIN)
    s.save()
    app.ingest()
    assert wait_for(lambda: [x for x in commit_row(env, sha[:7]) if x["enriched"] == 1], 15)
    return r, s, sha


def test_a10_health_export_purge(app, env, tmp_path):
    """A10 + B30: `forks health` stays ok; the health block, commit_count on session and tree;
    the export contains the new app tables' rows; purge lists without error."""
    r, s, sha = _small_scenario(app, env, tmp_path)
    app.scan()
    p = cli("health")
    h = json.loads(p.stdout)
    assert h["ok"] is True
    hc = app.health()["commits"]
    assert set(hc) >= {"commits", "links", "edits_checked", "edits_unshipped", "queue_pending"}
    assert hc["commits"] >= 2 and hc["links"] >= 1 and hc["edits_checked"] >= 1 and hc["edits_unshipped"] >= 1
    assert hc["queue_pending"] == 0
    st, sess = app.get("/api/session?id=" + s.sid)
    assert st == 200 and sess["commit_count"] == 1
    st, tree = app.get("/api/tree?id=" + s.sid)
    assert st == 200 and [n["commit_count"] for n in tree["nodes"] if n["id"] == s.sid] == [1]

    exp = tmp_path / "export.json"
    cli("export", str(exp))
    text = exp.read_text()
    json.loads(text)
    assert sha in text
    p = cli("purge")
    json.loads(p.stdout)


def test_b29_purge_after_transcript_deleted_keeps_db_consistent(app, env, tmp_path):
    """B29 (A10): deleting the transcript of a session with commit links and edit outcomes, then
    `purge --yes`, leaves a healthy database (no FK violations) and the commit still readable."""
    r, s, sha = _small_scenario(app, env, tmp_path)
    os.remove(s.path)
    app.ingest()
    cli("purge", "--yes")
    h = json.loads(cli("health").stdout)
    assert h["ok"] is True and h["foreign_key_violations"] == 0
    assert app.found(sha)


def test_b31_schema(app, env):
    """B31: migration 0009 applied; new tables STRICT with the spec's columns; git_repo gains
    commit_scanned_at; views v_commit / v_session_commit; the new tables are app tables."""
    assert one(env, "PRAGMA user_version") >= 9
    want = {
        "commit": {"commit_id", "git_repo_id", "sha", "branch", "subject", "body", "author_name", "author_email",
                   "authored_at", "committed_at", "parents_json", "discovered_via", "discovered_at", "enriched"},
        "commit_file": {"commit_id", "path", "change", "old_path", "additions", "deletions"},
        "session_commit": {"session_id", "commit_id", "method", "tool_call_id", "matched_files", "matched_edits",
                           "linked_at"},
        "edit_outcome": {"tool_call_id", "commit_id", "survived", "checked_at"},
        "commit_queue": {"queue_id", "received_at", "payload_json", "status", "error"},
    }
    for t, cols in want.items():
        have = {r[1] for r in dbq(env, 'PRAGMA table_info("%s")' % t)}
        assert have >= cols, (t, cols - have)
        sql = one(env, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", t)
        assert "STRICT" in sql.upper(), t
    assert "commit_scanned_at" in {r[1] for r in dbq(env, "PRAGMA table_info(git_repo)")}
    views = {r[0] for r in dbq(env, "SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert {"v_commit", "v_session_commit"} <= views
    app_tables = {r[0] for r in dbq(env, "SELECT name FROM v_app_tables")}
    assert set(want) <= app_tables, set(want) - app_tables


# ================================================================== Method 1 parsing (B1-B5, B13)


def test_b1_cd_prefix_decides_the_repo(app, env, tmp_path):
    """B1: `cd <dir> && git commit` in a session whose cwd is R1 records the commit in R2."""
    r1, r2 = Repo(tmp_path / "one"), Repo(tmp_path / "two")
    for r in (r1, r2):
        r.write("a.txt", "a\n")
        r.commit("base", date=T0 - 3 * HOUR)
    Session(env, r2.path, T0 - 2 * HOUR, prompt="r2 exists").save()
    s = Session(env, r1.path, T0 - 10 * MIN)
    r2.write("a.txt", "a\nfrom r1 session\n")
    sha, out = r2.commit("commit in two", date=T0 - 5 * MIN)
    s.bash('cd %s && git commit -am "commit in two"' % r2.path, out, T0 - 5 * MIN)
    s.reply("ok", T0 - 4 * MIN)
    s.save()
    app.ingest()
    cs = wait_for(lambda: app.commits(s.sid), 10)
    assert len(cs) == 1 and cs[0]["method"] == "agent_commit"
    assert cs[0]["repo"]["common_dir"] == r2.common_dir
    rid2 = one(env, "SELECT git_repo_id FROM git_repo WHERE common_dir = ?", r2.common_dir)
    assert [x["git_repo_id"] for x in commit_row(env, sha[:7])] == [rid2]


def test_b2_commit_lines_only_from_git_commit_commands(app, env, tmp_path):
    """B2: a `[main abc1234] x` line printed by `cat` records nothing; a git commit chained after
    other commands and output is parsed."""
    r = Repo(tmp_path / "b2")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 20 * MIN)
    s.bash("cat notes.txt", "notes\n[main 1234abc] not a commit of ours\nmore notes", T0 - 19 * MIN)
    r.write("a.txt", "a\nb\n")
    sha, out = r.commit("chained", date=T0 - 10 * MIN)
    s.bash('echo building && npm run build && git add -A && git commit -m "chained"',
           "building\n> build\n> tsc -p .\n" + out, T0 - 10 * MIN)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    cs = wait_for(lambda: app.commits(s.sid), 10)
    assert [c["sha"][:7] for c in cs] == [sha[:7]]
    assert commit_row(env, "1234abc") == []


def test_b3_two_commits_in_one_bash_call(app, env, tmp_path):
    """B3: `git commit -m a && git commit -m b` records both commits, each agent_commit on the
    same Bash call."""
    r = Repo(tmp_path / "b3")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 20 * MIN)
    r.write("a.txt", "a\n1\n")
    sha1, out1 = r.commit("first of two", date=T0 - 10 * MIN)
    r.write("b.txt", "b\n")
    sha2, out2 = r.commit("second of two", date=T0 - 10 * MIN + dt.timedelta(seconds=1))
    call = s.bash('git commit -am "first of two" && git add b.txt && git commit -m "second of two"', out1 + out2,
                  T0 - 10 * MIN)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    cs = wait_for(lambda: len(app.commits(s.sid)) == 2 and app.commits(s.sid), 10)
    assert cs and {c["sha"][:7] for c in cs} == {sha1[:7], sha2[:7]}
    assert all(c["method"] == "agent_commit" for c in cs)
    tid = tcid(env, s.sid, call)
    assert sorted(dbq(env, "SELECT tool_call_id FROM session_commit WHERE session_id = ?", s.sid)) == [(tid,), (tid,)]
    assert [c["subject"] for c in cs] == ["second of two", "first of two"]      # newest first


def test_b4_root_commit_slash_branch_heredoc_unicode(app, env, tmp_path):
    """B4: `[feature/commit-link (root-commit) <sha>] Résumé ✓` from a heredoc commit gives
    branch feature/commit-link and the unicode subject."""
    r = Repo(tmp_path / "b4", branch="feature/commit-link")
    s = Session(env, r.path, T0 - 20 * MIN, branch="feature/commit-link")
    s.write(r.p("readme.md"), "# Résumé\n", T0 - 15 * MIN)
    r.write("readme.md", "# Résumé\n")
    sha, out = r.commit("Résumé ✓\n\nFirst commit with a body.", date=T0 - 10 * MIN)
    assert "(root-commit)" in bracket_line(out)
    cmd = 'git add -A && git commit -m "$(cat <<\'EOF\'\nRésumé ✓\n\nFirst commit with a body.\nEOF\n)"'
    s.bash(cmd, out, T0 - 10 * MIN)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    cs = wait_for(lambda: app.commits(s.sid), 10)
    assert len(cs) == 1
    assert cs[0]["branch"] == "feature/commit-link" and cs[0]["subject"] == "Résumé ✓"
    row = wait_for(lambda: [x for x in commit_row(env, sha[:7]) if x["enriched"] == 1], 15)
    assert row and row[0]["sha"] == sha and json.loads(row[0]["parents_json"]) == []
    assert "First commit with a body." in row[0]["body"]


def test_b5_error_or_no_bracket_line_records_nothing(app, env, tmp_path):
    """B5: is_error = 1 records nothing even when the output holds a commit line. (Round 2: a
    successful quiet `git commit -q` is now resolved by time, see test_r2_*; this test keeps only
    the failed call.)"""
    r = Repo(tmp_path / "b5")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 20 * MIN)
    r.write("a.txt", "a\nb\n")
    sha, out = r.commit("then tests failed", date=T0 - 10 * MIN)
    s.bash('git commit -am "then tests failed" && npm test', "Exit code 1\n" + out + "npm ERR! Test failed.",
           T0 - 10 * MIN, is_error=True)
    s.reply("ok", T0 - 7 * MIN)
    s.save()
    app.ingest()
    time.sleep(1)
    assert app.commits(s.sid) == []
    assert commit_row(env, sha[:7]) == []


def test_b13_amend_in_bash_makes_a_new_row(app, env, tmp_path):
    """B13: `git commit --amend` produces a new commit row; the old one stays; both agent_commit."""
    r = Repo(tmp_path / "b13")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 20 * MIN)
    r.write("a.txt", "a\nb\n")
    sha1, out1 = r.commit("first try", date=T0 - 10 * MIN)
    s.bash('git commit -am "first try"', out1, T0 - 10 * MIN)
    sha2, out2 = r.commit("second try", date=T0 - 9 * MIN, extra=("--amend",))
    assert sha1 != sha2
    s.bash('git commit --amend -m "second try"', out2, T0 - 9 * MIN)
    s.reply("ok", T0 - 8 * MIN)
    s.save()
    app.ingest()
    cs = wait_for(lambda: len(app.commits(s.sid)) == 2 and app.commits(s.sid), 10)
    assert cs and {c["subject"] for c in cs} == {"first try", "second try"}
    assert all(c["method"] == "agent_commit" for c in cs)
    assert wait_for(lambda: app.found(sha1) and app.found(sha2), 15)


def test_b27_pr_links_from_gh_pr_create(app, env, tmp_path):
    """B27: a `gh pr create` URL of the repo's github_slug becomes one pr_link row (not duplicated
    by re-linking); a URL of another repository does not."""
    r = Repo(tmp_path / "b27")
    r.git("remote", "add", "origin", "https://github.com/blind-owner/blind-repo.git")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 20 * MIN)
    s.bash('gh pr create --title "Add a" --body "x"',
           "\nCreating pull request for feature/a into main in blind-owner/blind-repo\n\n"
           "https://github.com/blind-owner/blind-repo/pull/42\n", T0 - 10 * MIN)
    s.bash('gh pr create --repo someone-else/other --title "y" --body "z"',
           "https://github.com/someone-else/other/pull/7\n", T0 - 9 * MIN)
    s.reply("ok", T0 - 8 * MIN)
    s.save()
    app.ingest()
    url = "https://github.com/blind-owner/blind-repo/pull/42"
    got = wait_for(lambda: dbq(env, "SELECT repository, pr_number FROM pr_link WHERE session_id = ? AND url = ?",
                               s.sid, url), 10)
    assert got == [("blind-owner/blind-repo", 42)]
    cli("commits", "link")
    cli("commits", "link")
    assert one(env, "SELECT count(*) FROM pr_link WHERE session_id = ? AND url = ?", s.sid, url) == 1
    assert one(env, "SELECT count(*) FROM pr_link WHERE url LIKE '%someone-else%'") == 0


# ================================================================== hook edge cases (B6-B10)


def test_b6_b7_install_twice_and_uninstall_without_previous(env, g, tmp_path):
    """B6 + B7: installing twice keeps the original previous value (uninstall restores it); with no
    previous value, uninstall unsets core.hooksPath; status reports both states."""
    assert global_hooks_path() is None
    st_off = cli("hook", "status").stdout
    cli("hook", "install")
    cli("hook", "install")
    hooks = os.path.realpath(os.path.join(str(env.home), "git-hooks"))
    assert os.path.realpath(global_hooks_path()) == hooks
    st_on = cli("hook", "status").stdout
    assert st_on != st_off
    cli("hook", "uninstall")
    assert global_hooks_path() is None
    assert not os.path.exists(hooks)
    assert cli("hook", "status").stdout != st_on

    prev = tmp_path / "prev"
    prev.mkdir()
    git("config", "--global", "core.hooksPath", str(prev))
    cli("hook", "install")
    cli("hook", "install")
    cli("hook", "uninstall")
    assert os.path.realpath(global_hooks_path()) == os.path.realpath(str(prev))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _commit_timed(r, msg):
    with open(r.p("a.txt")) as f:
        prev = f.read()
    r.write("a.txt", prev + msg + "\n")
    t = time.time()
    p = r.git("commit", "-am", msg, check=False)
    return p, time.time() - t, r.sha()


def test_b9_stale_port_error_and_hanging_app_go_to_the_queue(env, g, tmp_path):
    """B9: port file pointing at nothing, at a server answering 500, and at a server that never
    answers: every commit returns 0 within a few seconds and its sha lands in the queue."""
    r = Repo(tmp_path / "b9")
    r.write("a.txt", "a\n")
    r.commit("base")
    cli("hook", "install")
    port_file = os.path.join(str(env.home), "port")

    with open(port_file, "w") as f:
        f.write(str(_free_port()))
    p, took, sha = _commit_timed(r, "stale port")
    assert p.returncode == 0 and took < 8, (p.stderr, took)
    assert sha in [x.get("sha") for x in queue_lines(env)]

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "boom"}')
        do_GET = do_POST

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with open(port_file, "w") as f:
            f.write(str(srv.server_address[1]))
        p, took, sha = _commit_timed(r, "error answer")
        assert p.returncode == 0 and took < 8, (p.stderr, took)
        assert sha in [x.get("sha") for x in queue_lines(env)]
    finally:
        srv.shutdown()
        srv.server_close()

    hang = socket.socket()
    hang.bind(("127.0.0.1", 0))
    hang.listen(16)
    try:
        with open(port_file, "w") as f:
            f.write(str(hang.getsockname()[1]))
        p, took, sha = _commit_timed(r, "hanging app")
        assert p.returncode == 0 and took < 12, (p.stderr, took)
        assert sha in [x.get("sha") for x in queue_lines(env)]
    finally:
        hang.close()
    cli("hook", "uninstall")


def test_b10_commit_succeeds_when_the_queue_cannot_be_written(env, g, tmp_path):
    """B10: no app and an unwritable queue (a directory in its place): the commit still exits 0."""
    r = Repo(tmp_path / "b10")
    r.write("a.txt", "a\n")
    base, _ = r.commit("base")
    cli("hook", "install")
    os.makedirs(os.path.join(str(env.home), "commit-queue.jsonl"))
    p, took, sha = _commit_timed(r, "no queue")
    assert p.returncode == 0 and sha != base and took < 8, p.stderr
    cli("hook", "uninstall")


def test_b11_corrupt_queue_line_does_not_block(apps, env, tmp_path):
    """B11: a garbage line in commit-queue.jsonl next to a valid one: the valid one is recorded by
    the sweep, the app stays healthy and nothing stays pending."""
    start, _stop = apps
    r = Repo(tmp_path / "b11")
    r.write("a.txt", "a\n")
    sha, _ = r.commit("queued by hand", date=T0 - 5 * DAY)   # outside the first-scan window
    Session(env, r.path, T0 - 10 * MIN).save()
    os.makedirs(str(env.home), exist_ok=True)
    with open(os.path.join(str(env.home), "commit-queue.jsonl"), "w") as f:
        f.write("{not json at all\n")
        f.write(json.dumps({"sha": sha, "branch": "main", "common_dir": r.common_dir, "toplevel": r.path,
                            "hook": "post-commit", "time": iso(NOW)}) + "\n")
    app = start()
    body = wait_for(lambda: app.found(sha), 30)
    assert body and body["commit"]["discovered_via"] == "hook"
    h = app.health()
    assert h["ok"] is True
    assert wait_for(lambda: app.health()["commits"]["queue_pending"] == 0, 10)


# ================================================================== survival / attribution (B15-B22)


def test_b15_rename_and_unicode_paths(app, env, tmp_path):
    """B15: `git mv` gives change 'renamed' with old_path; a non-ASCII path is stored decoded and
    an edit on it is matched (content)."""
    r = Repo(tmp_path / "b15")
    r.write("old.txt", "".join("line %d of the file\n" % i for i in range(20)))
    r.commit("base", date=T0 - 3 * HOUR)
    uni = "dossier/naïve café.txt"
    s = Session(env, r.path, T0 - 11 * MIN)
    s.write(r.p(uni), "bonjour le monde\n", T0 - 10 * MIN)
    s.save()
    app.ingest()
    r.git("mv", "old.txt", "new.txt")
    r.write(uni, "bonjour le monde\n")
    sha, _ = r.commit("rename and add", date=T0)
    app.post_commit(r, sha)
    rows = {p: (ch, old) for p, ch, old in dbq(env, "SELECT f.path, f.change, f.old_path FROM commit_file f "
                                                     'JOIN "commit" c ON c.commit_id = f.commit_id WHERE c.sha = ?', sha)}
    assert rows.get("new.txt") == ("renamed", "old.txt")
    assert rows.get(uni) == ("added", None), rows
    st, body = app.commit(sha)
    assert uni in body["commit"]["files"]
    assert methods(body) == {s.sid: "content"}


def test_b16_merge_commit_scanned_with_two_parents(app, env, tmp_path):
    """B16: a merge commit found by the scan has both parents in parents_json; scanning works."""
    r = Repo(tmp_path / "b16")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 50 * MIN)
    Session(env, r.path, T0 - HOUR).save()
    app.ingest()
    r.git("checkout", "-q", "-b", "feature/x")
    r.write("f.txt", "f\n")
    f, _ = r.commit("feature", date=T0 - 40 * MIN)
    r.git("checkout", "-q", "main")
    r.write("m.txt", "m\n")
    m, _ = r.commit("mainline", date=T0 - 30 * MIN)
    r.git("merge", "--no-ff", "-q", "-m", "Merge feature/x", "feature/x", date=T0 - 20 * MIN)
    merge = r.sha()
    out = app.scan()
    assert out["new_commits"] == 4
    row = commit_row(env, merge)
    assert len(row) == 1 and sorted(json.loads(row[0]["parents_json"])) == sorted([m, f])
    assert row[0]["subject"] == "Merge feature/x"


def test_b17_worktree_commits(app, env, tmp_path):
    """B17: a POST with only the worktree toplevel resolves to the main repo; the session that
    edited through the worktree path is linked; the scan (--all) finds worktree-branch commits."""
    r = Repo(tmp_path / "b17")
    r.write("src/x.txt", "x\n")
    r.commit("base", date=T0 - 3 * HOUR)
    wt = os.path.join(os.path.realpath(str(tmp_path)), "b17-wt")
    r.git("worktree", "add", "-q", "-b", "feature/wt", wt)
    s = Session(env, wt, T0 - 11 * MIN, branch="feature/wt")
    s.edit(os.path.join(wt, "src/x.txt"), "x", "worktree text", T0 - 10 * MIN)
    s.save()
    app.ingest()
    with open(os.path.join(wt, "src/x.txt"), "w") as f:
        f.write("worktree text\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "on the worktree", cwd=wt, date=T0 - 5 * MIN)
    sha = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    st, out = app.post("/api/commits", {"sha": sha, "toplevel": wt, "branch": "feature/wt", "hook": "post-commit"})
    assert st == 200, out
    st, body = app.commit(sha)
    assert body["commit"]["repo"]["common_dir"] == r.common_dir
    assert body["commit"]["branch"] == "feature/wt"
    assert methods(body) == {s.sid: "content"}

    with open(os.path.join(wt, "src/y.txt"), "w") as f:
        f.write("y\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "second on the worktree", cwd=wt, date=T0 - 4 * MIN)
    sha2 = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    app.scan()
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', sha2) == "scan"
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', sha) == "hook"


def test_b18_symlinked_file_path_is_matched(app, env, tmp_path):
    """B18: an Edit whose file_path goes through a symlink to the repo is matched via realpath."""
    r = Repo(tmp_path / "b18")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    link = os.path.join(os.path.realpath(str(tmp_path)), "b18-link")
    os.symlink(r.path, link)
    s = Session(env, r.path, T0 - 11 * MIN)
    e = s.edit(os.path.join(link, "a.txt"), "a", "through the link", T0 - 10 * MIN)
    s.save()
    app.ingest()
    r.write("a.txt", "through the link\n")
    sha, _ = r.commit("via link", date=T0)
    app.post_commit(r, sha)
    assert methods(app.commit(sha)[1]) == {s.sid: "content"}
    assert outcome(env, s.sid, e) == (sha, 1)


def test_b20_several_sessions_on_one_commit(app, env, tmp_path):
    """B20: two sessions editing different files of one commit are both linked (content)."""
    r = Repo(tmp_path / "b20")
    r.write("a.txt", "a\n")
    r.write("b.txt", "b\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s1 = Session(env, r.path, T0 - 31 * MIN)
    s1.edit(r.p("a.txt"), "a", "from session one", T0 - 30 * MIN)
    s1.save()
    s2 = Session(env, r.path, T0 - 21 * MIN)
    s2.edit(r.p("b.txt"), "b", "from session two", T0 - 20 * MIN)
    s2.save()
    app.ingest()
    r.write("a.txt", "from session one\n")
    r.write("b.txt", "from session two\n")
    sha, _ = r.commit("both", date=T0)
    out = app.post_commit(r, sha)
    assert out["linked"] == 2
    body = app.commit(sha)[1]
    assert methods(body) == {s1.sid: "content", s2.sid: "content"}
    assert all(x["title"] for x in body["sessions"])
    for s in (s1, s2):
        assert [c["sha"] for c in app.commits(s.sid)] == [sha]


def test_b21_several_commits_on_one_edit(app, env, tmp_path):
    """B21: an edit keeps the newest commit in which it survived (not a newer one that removed
    it), and moves to an even newer commit where it survives again."""
    r = Repo(tmp_path / "b21")
    r.write("k.txt", "k\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 21 * MIN)
    e = s.edit(r.p("k.txt"), "k", "keep me", T0 - 20 * MIN)
    s.save()
    app.ingest()
    r.write("k.txt", "keep me\n")
    c1, _ = r.commit("c1 has it", date=T0 - 15 * MIN)
    app.post_commit(r, c1)
    r.write("k.txt", "replaced\n")
    c2, _ = r.commit("c2 drops it", date=T0 - 10 * MIN)
    app.post_commit(r, c2)
    assert outcome(env, s.sid, e) == (c1, 1)
    assert methods(app.commit(c2)[1]) == {s.sid: "files"}
    assert methods(app.commit(c1)[1]) == {s.sid: "content"}
    shas = [c["sha"] for c in app.commits(s.sid)]
    assert shas == [c2, c1]                                   # newest first
    r.write("k.txt", "keep me\nagain\n")
    c3, _ = r.commit("c3 brings it back", date=T0 - 5 * MIN)
    app.post_commit(r, c3)
    assert outcome(env, s.sid, e) == (c3, 1)


def test_b22_survival_rules(app, env, tmp_path):
    """B22: trailing whitespace ignored both ways; blank lines of new_string ignored; a mid-line
    fragment counts; empty new_string survives when old_string is gone and not when it stays;
    MultiEdit needs every edit; a Write of a file the commit deletes does not survive."""
    r = Repo(tmp_path / "b22")
    files = {"t1.txt": "x\n", "t2.txt": "remove me\nrest\n", "t3.txt": "keep line\nrest\n", "t4.txt": "a\nb\n",
             "t5.txt": "a\nb\n", "t6.txt": "six\n", "t7.txt": "z\n", "t8.txt": "value = foo(1) + 1\n"}
    for p, c in files.items():
        r.write(p, c)
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 30 * MIN)
    at = iter(T0 - (29 - i) * MIN for i in range(20))
    calls = {
        "t1": s.edit(r.p("t1.txt"), "x", "trailing spaces   \nplain", next(at)),
        "t2": s.edit(r.p("t2.txt"), "remove me\n", "", next(at)),
        "t3": s.edit(r.p("t3.txt"), "keep line\n", "", next(at)),
        "t4": s.multiedit(r.p("t4.txt"), [("a", "alpha one"), ("b", "beta two")], next(at)),
        "t5": s.multiedit(r.p("t5.txt"), [("a", "alpha one"), ("b", "beta two")], next(at)),
        "t6": s.write(r.p("t6.txt"), "written six\n", next(at)),
        "t7": s.edit(r.p("t7.txt"), "z", "line a\n\n\nline b", next(at)),
        "t8": s.edit(r.p("t8.txt"), "foo(1)", "foo(2)", next(at)),
    }
    s.save()
    app.ingest()
    r.write("t1.txt", "trailing spaces\nplain    \n")
    r.write("t2.txt", "rest\n")
    r.write("t3.txt", "keep line\nrest changed\n")
    r.write("t4.txt", "alpha one\nb\n")
    r.write("t5.txt", "alpha one\nbeta two\n")
    os.remove(r.p("t6.txt"))
    r.write("t7.txt", "line a\nline b\n")
    r.write("t8.txt", "value = foo(2) + 1\n")
    sha, _ = r.commit("all cases", date=T0 - 5 * MIN)
    app.post_commit(r, sha)
    assert one(env, 'SELECT f.change FROM commit_file f JOIN "commit" c ON c.commit_id = f.commit_id '
                    "WHERE c.sha = ? AND f.path = 't6.txt'", sha) == "deleted"
    want = {"t1": 1, "t2": 1, "t3": 0, "t4": 0, "t5": 1, "t6": 0, "t7": 1, "t8": 1}
    got = {k: outcome(env, s.sid, c) for k, c in calls.items()}
    assert got == {k: (sha, v) for k, v in want.items()}
    c = app.commits(s.sid)[0]
    assert c["edits"] == {"total": 8, "survived": 5, "lost": 3}
    assert c["method"] == "content"


def test_b23_first_scan_is_bounded(app, env, tmp_path):
    """B23: the first scan goes back to the earliest entry minus one day, not the whole history."""
    r = Repo(tmp_path / "b23")
    r.write("a.txt", "a\n")
    old, _ = r.commit("a month old", date=T0 - 30 * DAY)
    r.write("a.txt", "a\nb\n")
    recent, _ = r.commit("recent", date=T0 - 30 * MIN)
    Session(env, r.path, T0 - HOUR).save()
    app.ingest()
    out = app.scan()
    assert out["new_commits"] == 1
    assert app.found(recent) and app.commit(old)[0] == 404


def test_b24_deleted_repo_scan_and_unknown_dir(app, env, tmp_path):
    """B24: a known repo deleted from disk is skipped silently by the scan (200, others still
    scanned); a POST for an unknown directory that is not on disk is 404; a POST for the known
    but deleted repo is still recorded (not enriched)."""
    gone = Repo(tmp_path / "gone")
    gone.write("a.txt", "a\n")
    gone.commit("base", date=T0 - 30 * MIN)
    gone_common = gone.common_dir
    live = Repo(tmp_path / "live")
    live.write("a.txt", "a\n")
    live_sha, _ = live.commit("base", date=T0 - 30 * MIN)
    Session(env, gone.path, T0 - HOUR).save()
    Session(env, live.path, T0 - HOUR).save()
    app.ingest()
    shutil.rmtree(gone.path)
    out = app.scan()
    assert out["scanned"] >= 1 and out["scanned"] < out["repos"]
    assert app.found(live_sha)
    st, _ = app.post("/api/commits", {"sha": "a" * 40, "common_dir": str(tmp_path / "never" / ".git")})
    assert st == 404
    st, res = app.post("/api/commits", {"sha": "b" * 40, "common_dir": gone_common, "branch": "main"})
    assert st == 200, res
    assert commit_row(env, "b" * 40)[0]["enriched"] == 0
    assert app.health()["ok"] is True


def test_b25_api_validation_and_lookup(app, env, tmp_path):
    """B25: 400 for no sha / non-hex sha / no directory; unknown session and unknown sha 404;
    an ambiguous prefix is 409 listing the candidates; an exact match is 200."""
    r = Repo(tmp_path / "b25")
    r.write("a.txt", "a\n")
    sha, _ = r.commit("base", date=T0 - 30 * MIN)
    Session(env, r.path, T0 - HOUR).save()
    app.ingest()
    assert app.post("/api/commits", {"common_dir": r.common_dir})[0] == 400
    assert app.post("/api/commits", {"sha": "not-hex-at-all", "common_dir": r.common_dir})[0] == 400
    assert app.post("/api/commits", {"sha": sha})[0] == 400
    assert app.get("/api/commits?session=99999999-9999-4999-8999-999999999999")[0] == 404
    assert app.commit("0123456789abcdef")[0] == 404
    assert app.commit("abc")[0] in (400, 404)

    # two 10-hex-digit shas sharing an 8-digit prefix, from Bash output of a repo that is gone
    r2, away = _known_then_gone(app, env, tmp_path, name="b25gone")
    s = Session(env, r2.path, T0 - 20 * MIN)
    s.bash('git commit -m "one"', "[main abcdef1234] one\n 1 file changed, 1 insertion(+)", T0 - 19 * MIN)
    s.bash('git commit -m "two"', "[main abcdef1299] two\n 1 file changed, 1 insertion(+)", T0 - 18 * MIN)
    s.reply("ok", T0 - 17 * MIN)
    s.save()
    app.ingest()
    assert wait_for(lambda: len(app.commits(s.sid)) == 2, 10)
    st, body = app.commit("abcdef12")
    assert st == 409 and "abcdef1234" in json.dumps(body) and "abcdef1299" in json.dumps(body)
    st, body = app.commit("abcdef1234")
    assert st == 200 and body["commit"]["sha"] == "abcdef1234" and body["commit"]["subject"] == "one"
    assert methods(body) == {s.sid: "agent_commit"}
    os.rename(away, r2.path)


def test_b26_posts_while_a_scan_runs(app, env, tmp_path):
    """B26: POST /api/commits answered (200) while a scan runs, no duplicate rows afterwards."""
    r = Repo(tmp_path / "b26")
    Session(env, r.path, T0 - 2 * HOUR).save()
    shas = []
    for i in range(40):
        r.write("n.txt", "%d\n" % i)
        shas.append(r.commit("c%d" % i, date=T0 - HOUR + i * MIN)[0])
    app.ingest()
    results, errors = [], []

    def scan():
        try:
            results.append(("scan",) + app.post("/api/commits/scan", {}))
        except Exception as e:      # pragma: no cover - reported below
            errors.append(e)

    def poster(chunk):
        try:
            for sh in chunk:
                results.append(("post",) + app.post("/api/commits", {"sha": sh, "common_dir": r.common_dir,
                                                                     "branch": "main", "hook": "post-commit"}))
        except Exception as e:      # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=scan)] + [threading.Thread(target=poster, args=(shas[i::4],)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert not errors, errors
    assert all(st == 200 for _, st, _ in results), [x for x in results if x[1] != 200]
    rid = one(env, "SELECT git_repo_id FROM git_repo WHERE common_dir = ?", r.common_dir)
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ?', rid) == 40
    assert sorted(x for (x,) in dbq(env, 'SELECT sha FROM "commit" WHERE git_repo_id = ?', rid)) == sorted(shas)
    assert app.health()["ok"] is True


def test_b6_every_command_twice_changes_nothing(app, env, tmp_path):
    """B6: `commits link` twice, `commits scan` twice, POST /api/ingest twice and POST
    /api/commits/scan twice leave every count, method and outcome unchanged."""
    r, s, sha = _small_scenario(app, env, tmp_path, name="b6")
    r.write("q.txt", "q\n")
    r.commit("outside", date=T0 - 2 * MIN)
    app.scan()
    cli("commits", "link")
    base = counts(env)
    for _ in range(2):
        cli("commits", "link")
        cli("commits", "scan")
        app.ingest()
        app.scan()
    assert counts(env) == base
    p = cli("commits", "list", s.sid)
    assert sha[:7] in p.stdout
    p = cli("commits", "show", sha)
    assert s.sid in p.stdout


# ================================================================== Round 2: quiet commits (R1-R8)
# Spec change (Method 1): a successful `git commit` call without a `[branch sha]` line is
# resolved by time when the repo is on disk (committer date in [called_at - 60 s, result_at +
# 60 s]); with the repo absent, `git log --oneline` lines of the same result give a hint (only
# when the command also runs `git log` or `rev-parse`); a failed commit records nothing new.

SEC = dt.timedelta(seconds=1)


def log_oneline(path, n=3):
    return git("log", "--oneline", "-%d" % n, cwd=path).stdout


def agent_links(env, sid):
    return sorted(dbq(env, 'SELECT c.sha, sc.method, sc.tool_call_id FROM session_commit sc '
                           'JOIN "commit" c ON c.commit_id = sc.commit_id WHERE sc.session_id = ?', sid))


def test_r2_quiet_commit_with_log_resolved_by_time(app, env, tmp_path):
    """R1 (round 2, Method 1 a): `git commit -q -m ... && git log --oneline -3` with the repo on
    disk links the commit whose committer date lies between called_at and result_at as
    agent_commit (bash_output, enriched, subject from git); the older commits that the same
    `git log` printed are not linked."""
    r = Repo(tmp_path / "q1")
    r.write("a.txt", "a\n")
    old1, _ = r.commit("older one", date=T0 - 2 * HOUR)
    r.write("a.txt", "a\nb\n")
    old2, _ = r.commit("older two", date=T0 - HOUR)
    s = Session(env, r.path, T0 - 11 * MIN)
    called = T0 - 10 * MIN
    r.write("a.txt", "a\nb\nquiet\n")
    sha, out = r.commit("Quiet commit", date=called + 10 * SEC, extra=("-q",))
    assert out.strip() == ""
    log = log_oneline(r.path)
    assert log.splitlines()[0].endswith("Quiet commit") and len(log.splitlines()) == 3
    call = s.bash('git add -A && git commit -q -m "Quiet commit" && git log --oneline -3', log, called,
                  result_delay=20)
    s.reply("Committed.", called + 30 * SEC)
    s.save()
    app.ingest()
    cs = wait_for(lambda: app.commits(s.sid), 10)
    assert [c["sha"] for c in cs] == [sha], cs
    c = cs[0]
    assert c["method"] == "agent_commit" and c["discovered_via"] == "bash_output"
    assert c["subject"] == "Quiet commit" and c["branch"] == "main"
    assert agent_links(env, s.sid) == [(sha, "agent_commit", tcid(env, s.sid, call))]
    assert wait_for(lambda: [x for x in commit_row(env, sha) if x["enriched"] == 1], 15)
    for o in (old1, old2):
        assert one(env, "SELECT count(*) FROM session_commit sc JOIN \"commit\" c ON c.commit_id = sc.commit_id "
                        "WHERE c.sha = ? AND sc.session_id = ?", o, s.sid) == 0


def test_r2_two_quiet_commits_in_one_call(app, env, tmp_path):
    """R2 (round 2, Method 1 a): two commits in one quiet call are both linked agent_commit on
    that call; a commit 5 minutes earlier (outside the 60 s margin) is not."""
    r = Repo(tmp_path / "q2")
    r.write("a.txt", "a\n")
    before, _ = r.commit("five minutes before", date=T0 - 15 * MIN)
    s = Session(env, r.path, T0 - 11 * MIN)
    called = T0 - 10 * MIN
    r.write("a.txt", "a\n1\n")
    sha1, _ = r.commit("first quiet", date=called + 5 * SEC, extra=("-q",))
    r.write("b.txt", "b\n")
    sha2, _ = r.commit("second quiet", date=called + 10 * SEC, extra=("-q",))
    call = s.bash('git commit -q -am "first quiet" && git add b.txt && git commit -q -m "second quiet" '
                  '&& git log --oneline -3', log_oneline(r.path), called, result_delay=20)
    s.reply("ok", called + 30 * SEC)
    s.save()
    app.ingest()
    got = wait_for(lambda: len(app.commits(s.sid)) == 2 and app.commits(s.sid), 10)
    assert got, app.commits(s.sid)
    tid = tcid(env, s.sid, call)
    assert agent_links(env, s.sid) == sorted([(sha1, "agent_commit", tid), (sha2, "agent_commit", tid)])
    assert [c["subject"] for c in got] == ["second quiet", "first quiet"]
    assert before not in [c["sha"] for c in got]


def test_r2_quiet_commit_without_output_and_none_in_window(app, env, tmp_path):
    """R3 (round 2, Method 1 a): `git commit -q` printing nothing is resolved by time
    (agent_commit); a successful quiet call with no commit in its window records nothing."""
    r = Repo(tmp_path / "q3")
    r.write("a.txt", "a\n")
    r.commit("base", date=T0 - 3 * HOUR)
    s = Session(env, r.path, T0 - 31 * MIN)
    # a quiet call with no commit anywhere near it (e.g. a hook that did nothing but exit 0)
    empty_call = s.bash('git commit -q -m "nothing staged" || true', "", T0 - 30 * MIN)
    called = T0 - 10 * MIN
    r.write("a.txt", "a\nsilent\n")
    sha, out = r.commit("silent", date=called + 3 * SEC, extra=("-q",))
    assert out == ""
    call = s.bash('git commit -q -am "silent"', "", called, result_delay=6)
    s.reply("ok", called + 10 * SEC)
    s.save()
    app.ingest()
    assert wait_for(lambda: app.commits(s.sid), 10)
    assert agent_links(env, s.sid) == [(sha, "agent_commit", tcid(env, s.sid, call))]
    assert empty_call and one(env, "SELECT count(*) FROM session_commit WHERE tool_call_id = ?",
                              tcid(env, s.sid, empty_call)) == 0


def test_r2_hint_path_with_repo_absent_then_upgraded(app, env, tmp_path):
    """R4 (round 2, Method 1 b): repo not on disk: `git commit -q ... && git log --oneline -3`
    gives the head line's short sha and subject as a bash_output agent_commit (unenriched); the
    older log lines are not linked as agent commits; once the repo is back a scan upgrades the
    row in place to the full sha."""
    r, away = _known_then_gone(app, env, tmp_path, name="q4")
    with open(os.path.join(away, "a.txt"), "w") as f:
        f.write("a\nolder\n")
    older, _ = commit_in(away, "older work", date=T0 - 50 * MIN)
    called = T0 - 10 * MIN
    with open(os.path.join(away, "a.txt"), "w") as f:
        f.write("a\nolder\nhinted\n")
    sha, _ = commit_in(away, "Hinted commit", date=called + 5 * SEC, extra=("-q",))
    log = log_oneline(away)
    head_short = log.splitlines()[0].split()[0]
    older_short = log.splitlines()[1].split()[0]
    s = Session(env, r.path, T0 - 11 * MIN)
    call = s.bash('git commit -q -am "Hinted commit" && git log --oneline -3', log, called, result_delay=10)
    s.reply("ok", called + 20 * SEC)
    s.save()
    app.ingest()
    rows = wait_for(lambda: commit_row(env, head_short), 10)
    assert len(rows) == 1, rows
    row = rows[0]
    assert sha.startswith(row["sha"]) and len(row["sha"]) < 40 and row["enriched"] == 0
    assert row["discovered_via"] == "bash_output" and row["subject"] == "Hinted commit"
    assert agent_links(env, s.sid) == [(row["sha"], "agent_commit", tcid(env, s.sid, call))]
    assert not [x for x in commit_row(env, older_short)
                if one(env, "SELECT count(*) FROM session_commit WHERE commit_id = ? AND method = 'agent_commit'",
                       x["commit_id"])]

    os.rename(away, r.path)
    app.scan()
    rows2 = commit_row(env, head_short)
    assert len(rows2) == 1 and rows2[0]["commit_id"] == row["commit_id"]
    assert rows2[0]["sha"] == sha and rows2[0]["enriched"] == 1
    assert agent_links(env, s.sid) == [(sha, "agent_commit", tcid(env, s.sid, call))]
    assert older in [x["sha"] for x in commit_row(env, older_short)]   # found by the scan, not linked by Bash


def test_r2_hint_needs_git_log_or_rev_parse(app, env, tmp_path):
    """R5 (round 2, Method 1 b): repo absent, a quiet `git commit` whose command runs neither
    `git log` nor `rev-parse`: `<sha> <subject>`-looking lines in its output are not hints."""
    r, away = _known_then_gone(app, env, tmp_path, name="q5")
    s = Session(env, r.path, T0 - 11 * MIN)
    s.bash('git commit -q -m "x" && cat CHANGES', "abc1234 Looks like a log line\ndef5678 Another one\n",
           T0 - 10 * MIN, result_delay=5)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    time.sleep(1)
    assert app.commits(s.sid) == []
    assert commit_row(env, "abc1234") == [] and commit_row(env, "def5678") == []
    os.rename(away, r.path)


def test_r2_rev_parse_hint_with_repo_absent(app, env, tmp_path):
    """R6 (round 2, Method 1 b): repo absent, `git commit -q ... && git rev-parse --short HEAD`
    gives the short sha (agent_commit, bash_output)."""
    r, away = _known_then_gone(app, env, tmp_path, name="q6")
    with open(os.path.join(away, "a.txt"), "w") as f:
        f.write("a\nrev\n")
    sha, _ = commit_in(away, "Rev parsed", date=T0 - 10 * MIN + 5 * SEC, extra=("-q",))
    short = git("rev-parse", "--short", "HEAD", cwd=away).stdout.strip()
    s = Session(env, r.path, T0 - 11 * MIN)
    call = s.bash('git commit -q -am "Rev parsed" && git rev-parse --short HEAD', short + "\n", T0 - 10 * MIN,
                  result_delay=10)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    rows = wait_for(lambda: commit_row(env, short), 10)
    assert len(rows) == 1 and sha.startswith(rows[0]["sha"]) and rows[0]["discovered_via"] == "bash_output"
    assert agent_links(env, s.sid) == [(rows[0]["sha"], "agent_commit", tcid(env, s.sid, call))]
    os.rename(away, r.path)


def test_r2_failed_chained_commit_with_older_log_records_nothing(app, env, tmp_path):
    """R7 (round 2, Method 1 c): `git commit -q -m x; git log --oneline -3` where the commit failed
    (nothing to commit) but the call succeeded (is_error = 0): git log printed only older
    commits, so nothing new is recorded or linked; the same with is_error = 1."""
    r = Repo(tmp_path / "q7")
    r.write("a.txt", "a\n")
    r.commit("older one", date=T0 - 3 * HOUR)
    r.write("a.txt", "a\nb\n")
    r.commit("older two", date=T0 - 2 * HOUR)
    s = Session(env, r.path, T0 - 21 * MIN)
    log = log_oneline(r.path)
    s.bash('git commit -q -m "nothing"; git log --oneline -3',
           "On branch main\nnothing to commit, working tree clean\n" + log, T0 - 20 * MIN, result_delay=5)
    s.bash('git commit -q -m "nothing again" && git log --oneline -3',
           "Exit code 1\nOn branch main\nnothing to commit, working tree clean", T0 - 15 * MIN, is_error=True)
    s.bash('git commit -q -m "nothing a third time" || git log --oneline -3',
           "On branch main\nnothing to commit, working tree clean\n" + log, T0 - 10 * MIN, result_delay=5)
    s.reply("ok", T0 - 9 * MIN)
    s.save()
    app.ingest()
    time.sleep(1)
    assert app.commits(s.sid) == []
    assert one(env, "SELECT count(*) FROM session_commit WHERE session_id = ?", s.sid) == 0
    assert one(env, 'SELECT count(*) FROM "commit"') == 0


def test_r2_backfill_promotes_content_link_to_agent_commit(app, env, tmp_path):
    """R8 (round 2, Method 1 a + backfill): a quiet commit call ingested while the repo was away
    (no hint: no git log) is recognised by `python -m forks commits link` once the repo is back,
    promoting the existing content link (from the hook POST) to agent_commit on that call."""
    r, away = _known_then_gone(app, env, tmp_path, name="q8")
    called = T0 - 10 * MIN
    s = Session(env, r.path, T0 - 21 * MIN)
    e = s.edit(r.p("a.txt"), "a", "a\npromoted line", T0 - 20 * MIN)
    with open(os.path.join(away, "a.txt"), "w") as f:
        f.write("a\npromoted line\n")
    sha, _ = commit_in(away, "Quiet while away", date=called + 5 * SEC, extra=("-q",))
    call = s.bash('git commit -q -am "Quiet while away"', "", called, result_delay=10)
    s.reply("ok", called + 20 * SEC)
    s.save()
    app.ingest()
    time.sleep(1)
    assert app.commits(s.sid) == []                     # repo absent, no hint: nothing yet

    os.rename(away, r.path)
    app.post_commit(r, sha)
    assert methods(app.commit(sha)[1]).get(s.sid) in ("content", "agent_commit")
    cli("commits", "link")
    assert methods(app.commit(sha)[1]) == {s.sid: "agent_commit"}
    assert agent_links(env, s.sid) == [(sha, "agent_commit", tcid(env, s.sid, call))]
    assert outcome(env, s.sid, e) == (sha, 1)
    assert one(env, 'SELECT discovered_via FROM "commit" WHERE sha = ?', sha) == "hook"
    before = counts(env)
    cli("commits", "link")
    assert counts(env) == before


def _fast_import(repo, n, start):
    """n commits on main, one new file each, committer dates start + 2 s * i (git fast-import)."""
    parts = []
    for i in range(1, n + 1):
        ts = int((start + 2 * i * SEC).timestamp())
        msg = ("bulk commit %d\n" % i).encode()
        body = ("content %d\n" % i).encode()
        parts.append(b"commit refs/heads/main\nmark :%d\n" % i)
        parts.append(b"author %s <%s> %d +0000\n" % (NAME.encode(), EMAIL.encode(), ts))
        parts.append(b"committer %s <%s> %d +0000\n" % (NAME.encode(), EMAIL.encode(), ts))
        parts.append(b"data %d\n%s" % (len(msg), msg))
        if i > 1:
            parts.append(b"from :%d\n" % (i - 1))
        parts.append(b"M 100644 inline f/%05d.txt\ndata %d\n%s\n" % (i, len(body), body))
    p = subprocess.run(["git", "fast-import", "--quiet"], cwd=repo.path, input=b"".join(parts),
                       capture_output=True, timeout=120)
    assert p.returncode == 0, p.stderr


def test_r2_first_scan_of_1500_commits_is_fast_and_enriched(app, env, tmp_path):
    """R9 (round 2, batched enrichment): a first POST /api/commits/scan over ~1,500 commits
    finishes in under 20 s with every row enriched and every commit_file row present."""
    n = 1500
    r = Repo(tmp_path / "bulk")
    _fast_import(r, n, T0 - 2 * HOUR)
    assert r.git("rev-list", "--count", "main").stdout.strip() == str(n)
    Session(env, r.path, T0 - 3 * HOUR).save()
    app.ingest()
    t = time.time()
    try:
        st, out = app._call(urllib.request.Request(app.base + "/api/commits/scan", b"{}",
                                                   {"Content-Type": "application/json"}), timeout=60)
    except (TimeoutError, socket.timeout, urllib.error.URLError) as e:
        pytest.fail("first scan of %d commits did not answer within 60 s (limit 20 s): %r" % (n, e))
    took = time.time() - t
    assert st == 200, (st, out)
    assert out["new_commits"] == n, out
    rid = one(env, "SELECT git_repo_id FROM git_repo WHERE common_dir = ?", r.common_dir)
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ?', rid) == n
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ? AND enriched = 1', rid) == n
    assert one(env, 'SELECT count(*) FROM "commit" WHERE git_repo_id = ? AND length(sha) = 40', rid) == n
    assert one(env, 'SELECT count(*) FROM commit_file f JOIN "commit" c ON c.commit_id = f.commit_id '
                    "WHERE c.git_repo_id = ? AND f.change = 'added'", rid) == n
    assert took < 20, "first scan of %d commits took %.1f s" % (n, took)


def test_r2_git_dash_c_decides_the_repo(app, env, tmp_path):
    """R10 (round 2, Method 1 "or runs `git -C <dir> commit`"): a quiet `git -C <R2> commit` from
    a session whose cwd is R1 is resolved by time in R2 and linked agent_commit."""
    r1, r2 = Repo(tmp_path / "c1"), Repo(tmp_path / "c2")
    for r in (r1, r2):
        r.write("a.txt", "a\n")
        r.commit("base", date=T0 - 3 * HOUR)
    Session(env, r2.path, T0 - 2 * HOUR, prompt="r2 exists").save()
    s = Session(env, r1.path, T0 - 11 * MIN)
    called = T0 - 10 * MIN
    r2.write("a.txt", "a\nvia -C\n")
    sha, _ = r2.commit("via dash C", date=called + 5 * SEC, extra=("-q",))
    call = s.bash('git -C %s commit -q -am "via dash C"' % r2.path, "", called, result_delay=10)
    s.reply("ok", called + 20 * SEC)
    s.save()
    app.ingest()
    cs = wait_for(lambda: app.commits(s.sid), 10)
    assert [c["sha"] for c in cs] == [sha] and cs[0]["repo"]["common_dir"] == r2.common_dir
    assert agent_links(env, s.sid) == [(sha, "agent_commit", tcid(env, s.sid, call))]
