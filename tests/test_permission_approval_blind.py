"""Blind (black-box) suite for "Permission approval", written from docs/features/permission-approval.md alone.

Whole-tool rules on file tools follow docs/features/review-fixes.md, fix 3; `suggested_prefix` and prefixes, fix 4;
a busy database, fix 5.

The author did not read the implementation. Everything goes through the HTTP API of a server started
in-process (as in tests/test_labels_blind.py); the fake `claude` of tests/bin plays the CLI's side of the
MCP contract and logs what it got (FAKE_CLAUDE_TOOLS, FAKE_CLAUDE_TOOLS_LOG, see its docstring). The
database is read directly only for the columns the spec's Data section names. Each test cites its clause.
The readings assumed where the spec is open are in docs/features/permission-approval.test-plan.md.
"""
import base64
import contextlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import psutil
import pytest

from conftest import A, B, C, D, REPO

UNKNOWN = "99999999-9999-4999-8999-999999999999"
TOOL = "mcp__forks_permissions__approve"
FLAGS = ("--mcp-config", "--permission-prompt-tool")
ZERO = {"pending": 0, "timed_out": 0, "denied": 0}
REQUEST_KEYS = {"request_id", "session_id", "session_title", "run_id", "tool_name", "tool_use_id", "input", "summary",
                "status", "decided_by", "rule_id", "message", "timeout_s", "created_at", "expires_at", "answered_at",
                "suggested_prefix"}
RULE_KEYS = {"rule_id", "scope", "session_id", "directory", "tool_name", "prefix", "created_from_request_id",
             "created_at"}
ENDED = ("succeeded", "failed", "killed", "lost")


def bash(command, **extra):
    return {"name": "Bash", "input": {"command": command}, **extra}


def edit(path="/tmp/x.txt"):
    return {"name": "Edit", "input": {"file_path": path, "old_string": "a", "new_string": "b"}}


def on_file(tool, path, key="file_path"):
    return {"name": tool, "input": {key: path, "content": "x"}}


def poll(probe, what, cap=15.0):
    end = time.time() + cap
    value = None
    while time.time() < end:
        value = probe()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out after %ss waiting for %s; last: %r" % (cap, what, value))


class App:
    def __init__(self, env, base):
        self.env, self.base = env, base
        self.plan_path = str(env.tmp / "tool-plan.json")
        self.log_path = str(env.tmp / "tool-log.jsonl")
        self.plans = {}
        self.write_plans()

    # --- HTTP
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

    def ok(self, result):
        assert result[0] == 200, result
        return result[1]

    def settings(self, **values):
        self.ok(self.post("/api/settings", values))

    # --- runs
    def write_plans(self):
        tmp = self.plan_path + ".new"
        with open(tmp, "w") as f:
            json.dump(self.plans, f)
        os.replace(tmp, self.plan_path)

    def prompt(self, steps):
        """A prompt whose run plays `steps`."""
        marker = "[plan-%d]" % (len(self.plans) + 1)
        self.plans[marker] = steps
        self.write_plans()
        return "please work " + marker

    def ask(self, sid, *steps, perm="settings", **extra):
        path = "/api/continue" if sid == A else "/api/thread/ask"
        return self.ok(self.post(path, {"id": sid, "question": self.prompt(steps), "perm": perm, **extra}))["run_id"]

    def new(self, cwd, *steps, perm="settings"):
        return self.ok(self.post("/api/new", {"cwd": str(cwd), "prompt": self.prompt(steps), "perm": perm,
                                              "launch": "inline"}))

    def fork(self, parent, *steps):
        last = [m for m in self.ok(self.get("/api/session?id=" + parent))["messages"] if m["role"] == "assistant"][-1]
        return self.ok(self.post("/api/fork", {
            "session_id": parent, "line": last["line"], "uuid": last["uuid"], "selection": "Quokkas smile",
            "question": self.prompt(steps), "perm": "settings"}))["id"]

    def run(self, run_id):
        return self.ok(self.get("/api/runs?run_id=%d" % run_id))[0]

    def wait_run(self, run_id, cap=20):
        return poll(lambda: (lambda r: r if r["status"] in ENDED else None)(self.run(run_id)), "run %s" % run_id, cap)

    def events(self, kind=None, sid=None):
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path, encoding="utf-8") as f:
            complete = [line for line in f if line.endswith("\n")]
        return [e for e in map(json.loads, complete)
                if (kind is None or e["event"] == kind) and (sid is None or e["session_id"] == sid)]

    def results(self, sid, n=1, cap=15):
        """The first n answers the CLI of session `sid` got."""
        return poll(lambda: (lambda r: r if len(r) >= n else None)(self.events("result", sid)),
                    "%d results of %s; log: %s" % (n, sid, self.events()[-3:]), cap)

    # --- permissions
    def pending(self, sid=None):
        return self.ok(self.get("/api/permissions" + ("?session=" + sid if sid else "")))["pending"]

    def history(self, sid):
        return self.ok(self.get("/api/permissions?session=" + sid))["history"]

    def wait_pending(self, n=1, sid=None):
        return poll(lambda: (lambda p: p if len(p) == n else None)(self.pending(sid)), "%d pending" % n)

    def one_pending(self, sid=None):
        return self.wait_pending(1, sid)[0]

    def answer(self, request, decision, **extra):
        return self.ok(self.post("/api/permission/answer",
                                 {"request_id": request["request_id"], "decision": decision, **extra}))

    def rules(self, sid=None):
        return self.ok(self.get("/api/permission/rules" + ("?session=" + sid if sid else "")))["rules"]

    def find_request(self, sid, request_id):
        return next(r for r in self.pending(sid) + self.history(sid) if r["request_id"] == request_id)

    # --- the four places that carry `permissions`
    def places(self, sid):
        return {"session": self.ok(self.get("/api/session?id=" + sid)),
                "thread": self.ok(self.get("/api/thread?id=" + sid)),
                "sessions": next(r for r in self.ok(self.get("/api/sessions")) if r["id"] == sid),
                "tree": next(n for n in self.ok(self.get("/api/tree?id=" + sid))["nodes"] if n["id"] == sid)}

    def assert_permissions(self, sid, **expected):
        for where, obj in self.places(sid).items():
            assert obj.get("permissions") == {**ZERO, **expected}, (where, obj.get("permissions"))

    def db(self):
        c = sqlite3.connect(self.ok(self.get("/api/health"))["db_path"])
        c.row_factory = sqlite3.Row
        return c

    def finish_everything(self):
        """Lets the fakes end quickly: denies what still waits, whatever a failed test left behind."""
        end = time.time() + 8
        while time.time() < end:
            started = {e["pid"] for e in self.events("start")}
            if not any(is_fake(pid) for pid in started):
                return
            for r in self.get("/api/permissions")[1].get("pending", []):
                self.post("/api/permission/answer", {"request_id": r["request_id"], "decision": "deny"})
            time.sleep(0.1)
        for pid in {e["pid"] for e in self.events("start")}:
            if is_fake(pid):
                os.killpg(pid, signal.SIGKILL)


def is_fake(pid):
    try:
        p = psutil.Process(pid)
        return p.status() != psutil.STATUS_ZOMBIE and any("tests/bin/claude" in a for a in p.cmdline())
    except psutil.Error:
        return False


def start_server(monkeypatch):
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    server.SERVICE.scheduler.first_sweep_done.wait(30)
    deadline = time.time() + 30
    while time.time() < deadline and server.SERVICE.scheduler.sweeps < 1:
        time.sleep(0.1)

    def stop():
        httpd.shutdown()
        server.SERVICE.stop()
    return "http://127.0.0.1:%d" % httpd.server_address[1], stop


def use_plans(monkeypatch, app):
    monkeypatch.setenv("FAKE_CLAUDE_TOOLS", app.plan_path)
    monkeypatch.setenv("FAKE_CLAUDE_TOOLS_LOG", app.log_path)


@pytest.fixture
def app(env, monkeypatch):
    base, stop = start_server(monkeypatch)
    app = App(env, base)
    use_plans(monkeypatch, app)
    try:
        yield app
    finally:
        try:
            app.finish_everything()
        finally:
            stop()


def err(out):
    return out.get("error") if isinstance(out, dict) else None


def assert_request(r, **expected):
    assert set(r) >= REQUEST_KEYS, REQUEST_KEYS - set(r)
    for key, value in expected.items():
        assert r[key] == value, (key, r[key], value)


def assert_flags(argv):
    """The two flags, once, in the documented order, followed by a flag or `--`; returns the server's config."""
    assert [argv.count(f) for f in FLAGS] == [1, 1], argv
    i = argv.index("--mcp-config")
    assert argv[i + 2:i + 4] == ["--permission-prompt-tool", TOOL], argv
    assert argv[i + 4].startswith("-"), argv
    config = json.loads(argv[i + 1])
    assert set(config) == {"mcpServers"} and set(config["mcpServers"]) == {"forks_permissions"}, config
    server = config["mcpServers"]["forks_permissions"]
    assert set(server) == {"command", "args", "env"}, server
    assert isinstance(server["command"], str) and shutil.which(server["command"]), server
    assert isinstance(server["args"], list) and all(isinstance(a, str) for a in server["args"]), server
    assert isinstance(server["env"], dict) and all(isinstance(v, str) for v in server["env"].values()), server
    assert "--strict-mcp-config" not in argv
    return server


def assert_no_flags(argv):
    assert not set(FLAGS) & set(argv), argv


def server_process(app, sid):
    started = poll(lambda: app.events("server_started", sid), "the permission server of " + sid)[-1]
    p = psutil.Process(started["server_pid"])
    return [p, *p.children(recursive=True)]


# ---------------------------------------------------------------- Acceptance 1: argv


@pytest.mark.parametrize("perm,own_args", [
    ("", []), ("settings", []), ("auto", ["--permission-mode", "auto"]), ("edits", ["--permission-mode", "acceptEdits"]),
    ("tools", ["--permission-mode", "acceptEdits", "--allowedTools"])])
def test_a1_presets_pass_both_flags(app, perm, own_args):
    """Acceptance 1, "What the app passes": both flags, the config shape, never directly before the prompt."""
    run = app.wait_run(app.ask(D, perm=perm))
    assert_flags(run["argv"])
    assert run["argv"][-2] == "--" and run["argv"][-1].startswith("please work")
    assert all(a in run["argv"] for a in own_args)
    assert run["status"] == "succeeded"


def test_a1_bypass_has_neither(app):
    """Acceptance 1: preset bypass."""
    argv = app.wait_run(app.ask(D, bash("ls"), perm="bypass"))["argv"]
    assert_no_flags(argv)
    assert "--dangerously-skip-permissions" in argv
    assert app.pending() == [] and app.history(D) == []


def test_a1_setting_off_no_preset_has_them(app):
    """Acceptance 1, Settings: permission_prompts false; turning it on again brings the flags back."""
    app.settings(permission_prompts=False)
    for perm in ("settings", "auto", "edits", "tools", "bypass"):
        assert_no_flags(app.wait_run(app.ask(D, perm=perm))["argv"])
    app.settings(permission_prompts=True)
    assert_flags(app.wait_run(app.ask(D))["argv"])


def test_a1_every_kind_of_inline_run(app):
    """"Every inline run": continue, new session, fork (thread/ask is covered above)."""
    assert_flags(app.wait_run(app.ask(A))["argv"])
    assert_flags(app.wait_run(app.new(app.env.cwd)["run_id"])["argv"])
    forked = app.fork(C)
    run_id = app.ok(app.get("/api/runs?session_id=" + forked))[0]["run_id"]
    assert_flags(app.wait_run(run_id)["argv"])


def test_a1_run_with_images(app):
    """"must be followed by another flag or --": the stdin run has no `--` prompt, the flags are still followed by one."""
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    run_id = app.ask(D, edit(), images=[{"media_type": "image/png", "data": png}])
    app.answer(app.one_pending(), "allow")
    run = app.wait_run(run_id)
    assert_flags(run["argv"])
    assert "--input-format" in run["argv"] and run["status"] == "succeeded"


def test_a1_terminal_launch_and_summariser_not_passed(app, monkeypatch):
    """"Not passed: … terminal launches, summariser calls"."""
    from forks import terminal
    commands = []
    monkeypatch.setattr(terminal, "launch_terminal", lambda cmd: commands.append(cmd) or "terminal")
    monkeypatch.setattr(terminal, "launch_warp", lambda sid, cwd, cmd: commands.append(cmd) or "warp")
    app.ok(app.post("/api/thread/open", {"id": D, "launch": "terminal"}))
    assert commands and not any(f in commands[0] for f in FLAGS), commands
    app.ok(app.post("/api/merge", {"id": C, "mode": "summary"}))
    summariser = [e["argv"] for e in app.events("start") if "--system-prompt" in e["argv"]]
    assert summariser
    for argv in summariser:
        assert_no_flags(argv)


# ---------------------------------------------------------------- the shim as an MCP server


def test_mcp_protocol(app):
    """"What the CLI does with it" 2, 4, 5 and the paragraph after it: handshake, `approve` listed, unknown
    requests get an empty result, only JSON-RPC on stdout, exit on EOF."""
    run_id = app.ask(D, {"method": "resources/list"}, {"method": "no/such", "params": {"x": 1}}, edit(),
                     {"method": "ping"})
    app.answer(app.one_pending(), "allow")
    app.wait_run(run_id)
    shake = app.events("handshake", D)[0]
    assert shake["initialize"]["jsonrpc"] == "2.0" and isinstance(shake["initialize"]["result"], dict), shake
    tools = {t["name"]: t for t in shake["tools_list"]["result"]["tools"]}
    assert "approve" in tools and isinstance(tools["approve"].get("inputSchema"), dict), tools
    replies = app.events("reply", D)
    assert [r["method"] for r in replies] == ["resources/list", "no/such", "ping"]
    assert all(r["reply"]["result"] == {} and "error" not in r["reply"] for r in replies), replies
    assert app.events("noise") == [] and app.events("server_died") == []
    assert app.events("server_exit", D)[0]["exit_code"] is not None, "the shim did not exit on EOF"
    result = app.events("result", D)[0]["reply"]["result"]
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text", result


def test_runs_in_a_project_with_clashing_modules(app, tmp_path):
    """"in its own cwd": the project's own json.py / forks package must not break the shim (derived)."""
    project = tmp_path / "clash"
    (project / "forks").mkdir(parents=True)
    for name in ("json.py", "sqlite3.py", "forks/__init__.py"):
        (project / name).write_text("raise SystemExit('the project module was imported')\n")
    sid = app.new(project, edit())["id"]
    app.answer(app.one_pending(), "allow")
    assert app.results(sid)[0]["decision"]["behavior"] == "allow"


def test_relative_database_path(env, monkeypatch):
    """Shim step 1: the database "as that app resolved them": a relative CLAUDE_FORKS_DB, seen from another cwd."""
    db_path = os.path.join(os.path.realpath(env.tmp), "elsewhere", "app.db")
    os.makedirs(os.path.dirname(db_path))
    monkeypatch.setenv("CLAUDE_FORKS_DB", os.path.relpath(db_path, os.path.realpath(os.getcwd())))
    base, stop = start_server(monkeypatch)
    app = App(env, base)
    use_plans(monkeypatch, app)
    try:
        app.ask(D, edit())
        app.answer(app.one_pending(), "allow")
        assert app.results(D)[0]["decision"]["behavior"] == "allow"
        assert os.path.exists(db_path)
    finally:
        app.finish_everything()
        stop()


# ---------------------------------------------------------------- Acceptance 2: pending


def test_a2_pending_request(app):
    """Acceptance 2 and the `Request` shape; `running` stays true while a run waits."""
    before = time.time()
    run_id = app.ask(D, bash("npm install left-pad", id="toolu_pending1"))
    r = app.one_pending()
    assert_request(r, session_id=D, run_id=run_id, tool_name="Bash", tool_use_id="toolu_pending1",
                   input={"command": "npm install left-pad"}, summary="npm install left-pad", status="pending",
                   decided_by=None, rule_id=None, message=None, timeout_s=300, answered_at=None)
    assert isinstance(r["request_id"], int)
    assert before - 2 <= r["created_at"] <= time.time() + 1
    assert abs(r["expires_at"] - r["created_at"] - 300) < 1.5
    places = app.places(D)
    assert all(p["running"] is True for p in places.values()), {k: p["running"] for k, p in places.items()}
    assert r["session_title"] in (places["sessions"]["title"], places["tree"]["title"])
    app.assert_permissions(D, pending=1)
    app.assert_permissions(C)
    scoped = app.ok(app.get("/api/permissions?session=" + D))
    assert scoped["id"] == D and scoped["pending"] == [r] and scoped["history"] == []
    other = app.ok(app.get("/api/permissions?session=" + C))
    assert other == {"id": C, "pending": [], "history": []}
    assert app.run(run_id)["status"] == "running"


def test_permissions_object_always_present(app):
    """Interface: `permissions` always present on every row and node, zeros when nothing was asked."""
    assert all(r.get("permissions") == ZERO for r in app.ok(app.get("/api/sessions")))
    assert all(n.get("permissions") == ZERO for n in app.ok(app.get("/api/tree?id=" + A))["nodes"])
    for sid in (A, B, C, D):
        assert app.ok(app.get("/api/session?id=" + sid)).get("permissions") == ZERO
    assert app.pending() == [] and app.rules() == []


def test_summary_rule(app):
    """Interface `summary`: Bash command, `file_path`, compact JSON; one line; 200 characters cut with an ellipsis."""
    exact, long = "echo " + "x" * 195, "echo " + "y" * 300
    app.ask(D, bash("ls -la"), edit("/srv/app/main.py"),
            {"name": "WebFetch", "input": {"url": "https://example.com/a", "prompt": "read it"}},
            bash(exact), bash(long), {"name": "Write", "input": {"file_path": "/" + "z" * 300, "content": "c"}},
            {"name": "mcp__other__do", "input": {"text": "w" * 300}}, bash("first line\nsecond line"))
    seen = []
    for _ in range(8):
        r = app.one_pending()
        seen.append(r["summary"])
        app.answer(r, "deny")
    assert seen[0] == "ls -la" and seen[1] == "/srv/app/main.py"
    assert seen[2] == '{"url":"https://example.com/a","prompt":"read it"}'
    assert seen[3] == exact and len(exact) == 200
    for summary, full in ((seen[4], long), (seen[5], "/" + "z" * 300), (seen[6], '{"text":"' + "w" * 300 + '"}')):
        assert summary.endswith("…") and full.startswith(summary[:-1]) and 190 <= len(summary) <= 200, summary
    assert "\n" not in seen[7] and seen[7].startswith("first line")


# ---------------------------------------------------------------- Acceptance 3 and 4: allow and deny


def test_a3_allow(app):
    """Acceptance 3: allow with the input unchanged, within 1 s, `allowed` by the user."""
    tool_input = {"file_path": "/tmp/ü.txt", "edits": [{"old": "a\n\"b\"", "n": 1.5}, None, True], "empty": {},
                  "emoji": "\U0001F41F\u2028", "big": 9007199254740993}
    run_id = app.ask(D, {"name": "MultiEdit", "input": tool_input})
    r = app.one_pending()
    assert r["input"] == tool_input
    out = app.answer(r, "allow")
    answered = time.time()
    result = app.results(D)[0]
    assert result["decision"] == {"behavior": "allow", "updatedInput": tool_input}
    assert result["at"] - answered <= 1.0
    assert out["ok"] is True and out["rule"] is None and out["also_allowed"] == []
    assert_request(out["request"], request_id=r["request_id"], status="allowed", decided_by="user", rule_id=None,
                   message=None, input=tool_input)
    assert abs(out["request"]["answered_at"] - answered) < 2
    assert app.wait_run(run_id)["status"] == "succeeded"
    assert app.history(D) == [out["request"]] and app.pending() == []
    assert app.rules() == []
    app.assert_permissions(D)


@pytest.mark.parametrize("extra,stored,text", [
    ({}, None, "Denied in the app."),
    ({"message": "use pnpm, not npm"}, "use pnpm, not npm", "Denied in the app: use pnpm, not npm")])
def test_a4_deny(app, extra, stored, text):
    """Acceptance 4 and the message table; denies are in `permissions`, not in deniedCount."""
    run_id = app.ask(D, bash("npm install"))
    out = app.answer(app.one_pending(), "deny", **extra)
    answered = time.time()
    result = app.results(D)[0]
    assert result["decision"] == {"behavior": "deny", "message": text}
    assert result["at"] - answered <= 1.0
    assert_request(out["request"], status="denied", decided_by="user", message=stored, rule_id=None)
    assert out["rule"] is None and out["also_allowed"] == []
    app.wait_run(run_id)
    app.assert_permissions(D, denied=1)
    places = app.places(D)
    assert places["session"]["deniedCount"] == 0 and places["thread"]["deniedCount"] == 0


def test_counts_are_of_the_latest_run(app):
    """Interface: `timed_out` and `denied` count the session's latest prompted app run only."""
    app.ask(D, bash("a"), bash("b"))
    for _ in range(2):
        app.answer(app.one_pending(), "deny")
    app.wait_run(app.ok(app.get("/api/runs?session_id=" + D))[0]["run_id"])
    app.assert_permissions(D, denied=2)
    app.wait_run(app.ask(D))
    app.assert_permissions(D)
    assert [r["status"] for r in app.history(D)] == ["denied", "denied"]


# ---------------------------------------------------------------- Acceptance 5: timeout


def test_a5_timeout(app):
    """Acceptance 5 and 9 (answer after the timeout is 409), message table row 3."""
    app.settings(permission_timeout_s=2)
    run_id = app.ask(D, bash("sleep 1"))
    r = app.one_pending()
    assert r["timeout_s"] == 2 and abs(r["expires_at"] - r["created_at"] - 2) < 1
    result = app.results(D)[0]
    assert result["decision"] == {"behavior": "deny", "message": "No answer in the app within 2 s: denied."}
    asked = app.events("call", D)[0]["at"]
    assert 1.5 <= result["at"] - asked <= 4
    assert_request(app.history(D)[0], request_id=r["request_id"], status="timed_out", decided_by="timeout",
                   rule_id=None, message=None)
    app.wait_run(run_id)
    app.assert_permissions(D, timed_out=1)
    assert app.places(D)["session"]["deniedCount"] == 0
    for decision in ("allow", "deny", "always"):
        st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": decision})
        assert st == 409 and err(out) == "request is timed_out", (st, out)
    assert app.rules() == []


def test_timeout_is_read_when_the_request_is_created(app):
    """Settings: "The timeout is read when a request is created"."""
    app.ask(D, bash("one"), bash("two"))
    first = app.one_pending()
    app.settings(permission_timeout_s=77)
    assert app.one_pending() == first and first["timeout_s"] == 300
    app.answer(first, "allow")
    second = poll(lambda: [r for r in app.pending() if r["request_id"] != first["request_id"]], "the second request")[0]
    assert second["timeout_s"] == 77 and abs(second["expires_at"] - second["created_at"] - 77) < 1.5


def test_a_read_settles_an_expired_request(app):
    """Lifecycle: never `pending` after `expires_at`, even when the shim did not get to it (it is stopped here)."""
    app.settings(permission_timeout_s=1)
    app.ask(D, bash("frozen"))
    r = app.one_pending()
    frozen = server_process(app, D)
    for p in frozen:
        p.suspend()
    try:
        time.sleep(max(0, r["expires_at"] - time.time()) + 0.3)
        st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": "allow"})
        assert st == 409 and err(out) == "request is timed_out", (st, out)
        assert app.pending() == [] and app.pending(D) == []
        assert_request(app.history(D)[0], status="timed_out", decided_by="timeout")
        app.assert_permissions(D, timed_out=1)
    finally:
        for p in reversed(frozen):
            p.resume()
    assert app.results(D)[0]["decision"] == {"behavior": "deny", "message": "No answer in the app within 1 s: denied."}
    assert_request(app.history(D)[0], status="timed_out", decided_by="timeout")


# ---------------------------------------------------------------- Acceptance 6 and 7: always


def test_a6_always_for_the_session(app):
    """Acceptance 6: the rule covers the same run and a later one, never pending; another session is still asked."""
    run_id = app.ask(D, edit("a"), edit("b"), on_file("Write", "a"))
    first = app.one_pending()
    out = app.answer(first, "always")
    rule = out["rule"]
    assert set(rule) >= RULE_KEYS
    assert (rule["scope"], rule["session_id"], rule["directory"]) == ("session", D, None)
    assert (rule["tool_name"], rule["prefix"], rule["created_from_request_id"]) == ("Edit", None, first["request_id"])
    assert abs(rule["created_at"] - time.time()) < 5
    assert_request(out["request"], status="allowed", decided_by="user", rule_id=rule["rule_id"])
    assert out["also_allowed"] == []
    results = app.results(D, 2)
    assert results[1]["decision"] == {"behavior": "allow", "updatedInput": edit("b")["input"]}
    assert results[1]["at"] - app.events("call", D)[1]["at"] < 1.0
    write = app.one_pending()
    assert write["tool_name"] == "Write"
    app.answer(write, "deny")
    app.wait_run(run_id)
    app.wait_run(app.ask(D, edit("c")))
    by_rule = [r for r in app.history(D) if r["summary"] in ("b", "c")]
    assert len(by_rule) == 2
    for r in by_rule:
        assert_request(r, status="allowed", decided_by="rule", rule_id=rule["rule_id"])
    app.ask(C, edit("d"))
    assert app.one_pending()["session_id"] == C
    assert app.rules() == [rule]


def test_a7_always_for_the_project(app, tmp_path):
    """Acceptance 7: same cwd in another session is allowed; a run with another cwd is still asked."""
    app.ask(D, edit("a"))
    out = app.answer(app.one_pending(), "always", scope="project")
    rule = out["rule"]
    assert (rule["scope"], rule["session_id"], rule["directory"]) == ("project", None, app.env.cwd)
    app.wait_run(app.ask(C, edit("b")))
    assert_request(app.history(C)[0], status="allowed", decided_by="rule", rule_id=rule["rule_id"])
    sub = os.path.join(app.env.cwd, "sub")
    os.mkdir(sub)
    elsewhere = app.new(sub, edit("c"))["id"]
    assert app.one_pending()["session_id"] == elsewhere
    assert app.rules(elsewhere) == [] and app.rules(C) == [rule]


def test_fork_does_not_inherit_session_rules(app):
    """Rules: "A fork does not inherit its parent's session rules" (a project rule applies by its cwd)."""
    run_id = app.ask(C, edit("a"), bash("make"))
    session_rule = app.answer(app.one_pending(), "always")["rule"]
    project_rule = app.answer(app.one_pending(), "always", scope="project")["rule"]
    app.wait_run(run_id)
    forked = app.fork(C, bash("make test"), edit("b"))
    asked = app.one_pending()
    assert (asked["session_id"], asked["tool_name"]) == (forked, "Edit")
    assert_request(app.history(forked)[0], tool_name="Bash", status="allowed", decided_by="rule",
                   rule_id=project_rule["rule_id"])
    assert app.rules(forked) == [project_rule] and app.rules(C) == [project_rule, session_rule]


# ---------------------------------------------------------------- Acceptance 8: prefix rules


MATCHING = ["git status -s", "git status", "  git status --short a/b  ", "git status -- 'x y' \"z\"", "git status\n"]
NOT_MATCHING = ["git status && rm -rf x", "git statusx", "git status; ls", "git status | cat", "git status &",
                "git status `id`", "git status $HOME", "git status (x", "git status x)", "git status < in",
                "git status > out", "git status\nrm x", "git  status", "git", "sudo git status", "git status\t-s"]


def test_a8_prefix_rule_matching(app):
    """Acceptance 8, Rules: the matching rule, its three examples, every forbidden character; Bash only."""
    app.ask(D, bash("git status"), *[bash(c) for c in MATCHING + NOT_MATCHING],
            {"name": "BashOutput", "input": {"command": "git status"}})
    out = app.answer(app.one_pending(), "always", prefix="  git status ")
    assert out["rule"]["prefix"] == "git status" and out["rule"]["tool_name"] == "Bash"
    rule_id = out["rule"]["rule_id"]
    asked = []
    for _ in range(len(NOT_MATCHING) + 1):
        r = app.one_pending()
        asked.append(r["input"]["command"])
        app.answer(r, "deny")
    assert asked == NOT_MATCHING + ["git status"]
    results = app.results(D, 1 + len(MATCHING) + len(NOT_MATCHING) + 1)
    assert [r["input"]["command"] for r in results if r["decision"]["behavior"] == "allow"] == ["git status"] + MATCHING
    allowed = [r for r in app.history(D) if r["decided_by"] == "rule"]
    assert sorted(r["input"]["command"] for r in allowed) == sorted(MATCHING)
    assert {r["rule_id"] for r in allowed} == {rule_id}


def test_always_without_prefix_covers_every_bash_call(app):
    """Data: `prefix` NULL = every call of the tool, shell operators included."""
    run_id = app.ask(D, bash("ls"), bash("cat x | grep y && echo $HOME > out"))
    assert app.answer(app.one_pending(), "always")["rule"]["prefix"] is None
    app.wait_run(run_id)
    assert [r["decided_by"] for r in app.history(D)] == ["rule", "user"]


def test_duplicate_rule_returns_the_existing_one(app):
    """Rules: same scope, target and tool → the existing rule. Only a path outside the cwd (fix 3) can ask for the same
    rule twice: with fix 4 a prefix rule always covers its own request."""
    app.ask(D, on_file("Write", "../x"), on_file("Write", "../x"))
    first = app.answer(app.one_pending(), "always")["rule"]
    again = app.answer(app.one_pending(), "always")
    assert again["rule"] == first
    assert_request(again["request"], status="allowed", decided_by="user", rule_id=first["rule_id"])
    assert app.results(D, 2)[1]["decision"]["behavior"] == "allow"
    assert app.rules() == [first]


def test_rules_differ_by_scope_and_prefix(app):
    """Rules: another scope or prefix is another rule; the list is newest first and filtered by session."""
    app.ask(D, bash("git status"), bash("git log -1"))
    first = app.answer(app.one_pending(), "always", prefix="git status")["rule"]
    other_prefix = app.answer(app.one_pending(), "always", prefix="git log")["rule"]
    app.ask(C, bash("git status"))
    project = app.answer(app.one_pending(), "always", scope="project", prefix="git status")["rule"]
    assert len({first["rule_id"], project["rule_id"], other_prefix["rule_id"]}) == 3
    assert app.rules() == [project, other_prefix, first] and app.rules(D) == app.rules()
    assert app.rules(C) == [project]


# ---------------------------------------------------------------- Acceptance 9: one answer


def test_a9_second_answer_is_409(app):
    """Acceptance 9: the status in the error is the final one; nothing leaves a final status."""
    app.ask(D, bash("a"), bash("b"))
    for decision, status in (("allow", "allowed"), ("deny", "denied")):
        r = app.one_pending()
        final = app.answer(r, decision)["request"]
        for second in ("allow", "deny", "always"):
            st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": second})
            assert st == 409 and err(out) == "request is " + status, (st, out)
        assert app.find_request(D, r["request_id"]) == final
        app.results(D, 1 if decision == "allow" else 2)
    assert app.rules() == []


# ---------------------------------------------------------------- Acceptance 10: cancelled


@pytest.mark.parametrize("whole_group", [True, False])
def test_a10_killed_run_cancels(app, whole_group):
    """Acceptance 10: the run killed (with and without its MCP server) while a request is pending."""
    run_id = app.ask(D, bash("long"))
    r = app.one_pending()
    pid = app.events("start", D)[0]["pid"]
    (os.killpg if whole_group else os.kill)(pid, signal.SIGKILL)
    app.wait_run(run_id)
    assert app.pending() == [] and app.pending(D) == []
    assert_request(app.history(D)[0], request_id=r["request_id"], status="cancelled", decided_by=None, rule_id=None)
    app.assert_permissions(D)
    assert app.places(D)["session"]["running"] is False
    st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": "allow"})
    assert st == 409 and err(out) == "request is cancelled", (st, out)


def test_cancelled_wins_over_timed_out(app):
    """Lifecycle: "When both apply, `cancelled` wins": run ended and expiry passed before any read."""
    app.settings(permission_timeout_s=2)
    app.ask(D, bash("long"))
    r = app.one_pending()
    os.killpg(app.events("start", D)[0]["pid"], signal.SIGKILL)
    time.sleep(max(0, r["expires_at"] - time.time()) + 0.3)
    st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": "allow"})
    assert st == 409 and err(out) == "request is cancelled", (st, out)
    assert_request(app.history(D)[0], status="cancelled", decided_by=None)
    app.assert_permissions(D)


# ---------------------------------------------------------------- Acceptance 11: several at once


def test_a11_two_pending_are_independent(app):
    """Acceptance 11, first half: listed oldest first, answered independently."""
    app.ask(D, bash("first"))
    app.wait_pending(1)
    app.ask(C, bash("second"))
    both = app.wait_pending(2)
    assert [r["session_id"] for r in both] == [D, C]
    assert app.pending(C) == [both[1]]
    app.assert_permissions(D, pending=1)
    app.assert_permissions(C, pending=1)
    app.answer(both[1], "deny", message="not this")
    assert app.results(C)[0]["decision"]["message"] == "Denied in the app: not this"
    assert app.pending() == [both[0]] and app.events("result", D) == []
    app.answer(both[0], "allow")
    assert app.results(D)[0]["decision"]["behavior"] == "allow"


def test_a11_project_always_allows_the_waiting_ones(app, tmp_path):
    """Acceptance 11, second half, and Rules last paragraph: only the pending requests the new rule applies to."""
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    app.ask(D, bash("git diff a"))
    app.wait_pending(1)
    app.ask(C, bash("git diff b"))
    app.wait_pending(2)
    app.ask(A, bash("git diff c | cat"))
    app.wait_pending(3)
    app.new(other_dir, bash("git diff d"))
    d, c, a, elsewhere = app.wait_pending(4)
    out = app.answer(d, "always", scope="project", prefix="git diff")
    answered = time.time()
    assert out["also_allowed"] == [c["request_id"]]
    result = app.results(C)[0]
    assert result["decision"] == {"behavior": "allow", "updatedInput": c["input"]} and result["at"] - answered <= 1.0
    assert_request(app.history(C)[0], status="allowed", decided_by="rule", rule_id=out["rule"]["rule_id"])
    assert app.history(C)[0]["answered_at"] is not None
    assert [r["request_id"] for r in app.pending()] == [a["request_id"], elsewhere["request_id"]]


def test_session_always_leaves_other_sessions_waiting(app):
    """Rules: scope `session` (the default) does not reach a pending request of another session."""
    app.ask(D, edit("a"))
    app.wait_pending(1)
    app.ask(C, edit("b"))
    d, c = app.wait_pending(2)
    assert app.answer(d, "always")["also_allowed"] == []
    assert app.pending() == [c]


# ---------------------------------------------------------------- Acceptance 12: deleting a rule


def test_a12_deleted_rule_asks_again(app):
    """Acceptance 12, Interface: delete shape, 404 for an unknown rule, allowed requests keep their `rule_id`."""
    run_id = app.ask(D, edit("a"), edit("b"))
    rule_id = app.answer(app.one_pending(), "always")["rule"]["rule_id"]
    app.wait_run(run_id)
    assert app.ok(app.post("/api/permission/rule/delete", {"rule_id": rule_id})) == {"ok": True, "rule_id": rule_id}
    assert app.rules() == [] and app.rules(D) == []
    assert app.post("/api/permission/rule/delete", {"rule_id": rule_id})[0] == 404
    assert [r["rule_id"] for r in app.history(D)] == [rule_id, rule_id]
    app.ask(D, edit("c"))
    assert app.one_pending()["summary"] == "c"


# ---------------------------------------------------------------- Review fix 3: file tools stay inside the cwd


@pytest.fixture
def layout(app):
    """A project with links; `inside` and `outside` are paths as a tool call from its cwd gives them."""
    cwd, tmp = app.env.cwd, os.path.dirname(app.env.cwd)
    outside = os.path.join(tmp, "outside")
    os.makedirs(os.path.join(cwd, "sub"))
    os.mkdir(outside)
    for path in (os.path.join(cwd, "there.txt"), os.path.join(outside, "there.txt")):
        with open(path, "w") as f:
            f.write("x")
    for link, target in ((cwd + "/link.txt", outside + "/there.txt"), (cwd + "/linkdir", outside),
                         (cwd + "/dangling", outside + "/missing.txt"), (cwd + "/link-in", cwd + "/there.txt"),
                         (tmp + "/alias", cwd)):
        os.symlink(target, link)

    class Layout:
        inside = [cwd + "/there.txt", cwd + "/new.txt", cwd + "/no/such/dir/new.txt", cwd, "new.txt", "sub/../new.txt",
                  cwd + "/link-in", tmp + "/alias/new.txt"]
        outside = [tmp + "/outside/there.txt", tmp + "/outside/new.txt", "../x", cwd + "/../x", "sub/../../x", tmp,
                   cwd + "-other/x", cwd + "/link.txt", "link.txt", "linkdir/new.txt", "linkdir/../x", "dangling"]
        alias = tmp + "/alias"
    return Layout


def path_of(request):
    return request["input"].get("file_path") or request["input"].get("notebook_path")


@pytest.mark.parametrize("scope", ["session", "project"])
@pytest.mark.parametrize("tool,key", [("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")])
def test_fix3_abcd_rule_applies_only_inside_the_cwd(app, layout, scope, tool, key):
    """Fix 3 (a) to (d): below the cwd or the cwd itself is allowed by the rule, everything else is asked."""
    first_run = app.ask(D, on_file(tool, "first.txt", key))
    rule = app.answer(app.one_pending(), "always", scope=scope)["rule"]
    app.wait_run(first_run)
    sid = D if scope == "session" else C
    run_id = app.ask(sid, *[on_file(tool, p, key) for p in layout.inside + layout.outside])
    for path in layout.outside:
        r = app.one_pending()
        assert path_of(r) == path, "asked although inside, or an outside path before it was not asked"
        app.answer(r, "deny")
    app.wait_run(run_id)
    by_rule = [r for r in app.history(sid) if r["decided_by"] == "rule"]
    assert [path_of(r) for r in reversed(by_rule)] == layout.inside
    assert {(r["status"], r["rule_id"]) for r in by_rule} == {("allowed", rule["rule_id"])}


def test_fix3_run_started_through_a_symlink(app, layout):
    """Fix 3: "symlinks are resolved": a cwd given through a link and its real path are the same place."""
    sid = app.new(layout.alias, *[on_file("Write", p) for p in
                                  ("first.txt", layout.alias + "/a", app.env.cwd + "/b", "../x")])["id"]
    app.answer(app.one_pending(), "always")
    assert path_of(app.one_pending()) == "../x"
    assert [r["decided_by"] for r in app.history(sid)] == ["rule", "rule", "user"]


@pytest.mark.parametrize("scope", ["session", "project"])
def test_fix3_always_on_an_outside_path(app, layout, scope):
    """Fix 3: the answered request is allowed, but the rule it creates does not cover the same path again."""
    outside = on_file("Write", layout.outside[0])
    app.ask(D, outside, outside)
    first = app.one_pending()
    out = app.answer(first, "always", scope=scope)
    assert out["request"]["status"] == "allowed" and out["rule"]["prefix"] is None
    app.results(D)
    assert app.one_pending()["request_id"] != first["request_id"]


@pytest.mark.parametrize("call", [
    {"name": "WebFetch", "input": {"url": "https://example.com", "prompt": "read"}},
    {"name": "Grep", "input": {"pattern": "x", "path": "/etc"}},
    {"name": "Write", "input": {"file_path": 7}},
    bash("cat /etc/hosts > ../x")], ids=["WebFetch", "other-key", "not-a-string", "Bash"])
@pytest.mark.parametrize("scope", ["session", "project"])
def test_fix3_requests_without_a_path_match_as_before(app, scope, call):
    """Fix 3: "Requests without those keys are matched as before"; only a string `file_path` / `notebook_path` counts."""
    run_id = app.ask(D, call, call)
    app.answer(app.one_pending(), "always", scope=scope)
    app.wait_run(run_id)
    assert [r["decided_by"] for r in app.history(D)] == ["rule", "user"]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_fix3_e_also_allowed_skips_outside_paths(app, layout, tool):
    """Fix 3 (e): of the waiting requests only the one inside the cwd is in `also_allowed`; the others stay pending."""
    paths = ["first.txt", "../x", layout.outside[0], "link.txt", "new.txt"]
    for n, path in enumerate(paths, 1):
        app.new(app.env.cwd, on_file(tool, path))
        app.wait_pending(n)
    waiting = app.pending()
    assert [path_of(r) for r in waiting] == paths
    out = app.answer(waiting[0], "always", scope="project")
    assert out["also_allowed"] == [waiting[4]["request_id"]]
    assert app.pending() == waiting[1:4]


# ---------------------------------------------------------------- Review fix 10: the README's sentences


@pytest.mark.parametrize("tool", ["Read", "MultiEdit"])
def test_fix10_other_tools_that_name_a_file(app, layout, tool):
    """README: "Tools that name a file (Edit, Write, NotebookEdit and others)": inside is allowed, outside asks."""
    app.ask(D, *[on_file(tool, p) for p in ("first.txt", "new.txt", "../x")])
    app.answer(app.one_pending(), "always")
    assert path_of(app.one_pending()) == "../x"
    assert [(path_of(r), r["decided_by"]) for r in app.history(D)] == [("new.txt", "rule"), ("first.txt", "user")]


def test_fix10_no_other_prompt_while_waiting(app):
    """README: "its thread takes no other prompt until it ends"."""
    run_id = app.ask(D, bash("ls"))
    request = app.one_pending()
    body = {"id": D, "question": "too soon", "perm": "settings"}
    assert app.post("/api/thread/ask", body)[0] == 409
    assert app.pending() == [request]
    app.answer(request, "allow")
    app.wait_run(run_id)
    app.wait_run(app.ok(app.post("/api/thread/ask", body))["run_id"])


def test_fix10_no_suggestion_with_a_line_break_at_an_end(app):
    """README: "It suggests nothing when the command contains one of those characters or any line break"."""
    assert_suggestions(app, [bash("git status\n"), bash("\ngit status")], [None, None])


def test_fix10_tools_preset(app):
    """README, preset table: the tools that "shell + edits + web" allows."""
    argv = app.wait_run(app.ask(D, perm="tools"))["argv"]
    assert argv[argv.index("--allowedTools") + 1] == "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"


def test_fix10_prompts_off_leaves_a_started_run_alone(app):
    """README: with `permission_prompts` false, "runs started from then on do not ask": one started before still does."""
    app.ask(D, {"sleep": 2}, bash("ls"))
    app.settings(permission_prompts=False)
    assert app.one_pending()["session_id"] == D


# ---------------------------------------------------------------- Review fix 4: the suggested Bash prefix


LISTED = ("sh bash zsh dash ksh fish env sudo doas xargs nohup time nice timeout watch exec eval command find python "
          "python2 python3 node deno bun ruby perl php osascript npx bunx uvx pipx ssh docker kubectl").split()
SUGGESTIONS = {
    "rule 1": {**{"git status %s x" % c: None for c in ";&|`$()<>"}, "echo a;b": None, "git status\nrm x": None,
               "cd x && make": None},
    "rule 2": {**{name + " x": None for name in LISTED}, "bash": None, "bash -c 'x'": None, "/bin/bash -c x": None,
               "/bin/bash x": None, "/usr/bin/env ls": None, "./bin/python3 x": None, "sudo rm x": None,
               "python3 -c 1": None},
    "rule 2, versions and assignments": {
        **{c: None for c in ("python3.12 x", "python3.12", "python3.12.1 x", "bash5 x", "node20 x", "/usr/bin/python3.11 x",
                             "FOO=1 bash", "FOO=1 make all", "FOO=1", "FOO= make")}},
    "rule 2, not listed": {c: c for c in ("shellcheck x", "python3-config x", "python3.12x x", "git2 x", "git bash",
                                          "git python3.12", "make A=1", "bash/run x", "/usr/bin/git status")},
    "rule 3": {"rm -rf x": None, "git -c a=b status": None, "ls -la": None, "npm --version": None, "cat - x": None},
    "rule 4": {"git status -s": "git status", "ls": "ls", "git status": "git status", "npm run build --watch": "npm run",
               "  git status -s ": "git status", "git status  -s": "git status", " \tls\t ": "ls"},
    "rule 5": {"git  status": None, "ls  x": None, "  git   status  -s ": None, "git\tstatus": None, "git status\t-s": None},
}


def assert_suggestions(app, steps, expected):
    """Runs `steps`; every Request returned for them (both reads, the answer, the history) has the expected value."""
    run_id = app.ask(D, *steps)
    wrong = []
    for step, prefix in zip(steps, expected):
        r = app.one_pending()
        assert r["input"] == step["input"] and "suggested_prefix" in r, r
        returned = [r, *app.pending(D), app.answer(r, "deny")["request"]]
        got = [x.get("suggested_prefix", "missing") for x in returned]
        if got != [prefix] * 3:
            wrong.append((step["input"], prefix, got))
    assert not wrong, wrong
    app.wait_run(run_id)
    assert [r["suggested_prefix"] for r in reversed(app.history(D))] == list(expected)


@pytest.mark.parametrize("rule", SUGGESTIONS)
def test_fix4_ab_suggested_prefix(app, rule):
    """Fix 4 (a), (b): rules 1 to 5 for Bash, wherever a Request is returned."""
    cases = SUGGESTIONS[rule]
    assert_suggestions(app, [bash(c) for c in cases], cases.values())


def test_fix4_b_other_tools_have_no_suggestion(app):
    """Fix 4 (b): null for every tool but Bash, also with a `command` in the input."""
    steps = [on_file("Write", "a.txt"), {"name": "BashOutput", "input": {"command": "git status"}}]
    assert_suggestions(app, steps, [None, None])


def test_fix4_every_suggestion_is_accepted(app):
    """Fix 4, rule 5: "A suggestion is always accepted by the answer call": every command above that has one."""
    commands = [c for cases in SUGGESTIONS.values() for c, prefix in cases.items() if prefix]
    # The Edit after each command holds the run while the rule is deleted, so no rule covers a later command.
    app.ask(D, *[step for c in commands for step in (bash(c), on_file("Edit", "hold.txt"))])
    refused = []
    for command in commands:
        r = app.one_pending()
        assert r["input"]["command"] == command
        st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], "decision": "always",
                                                      "prefix": r["suggested_prefix"]})
        if st == 200:
            assert out["rule"]["prefix"] == r["suggested_prefix"]
        else:
            refused.append((command, r["suggested_prefix"], st, out))
            app.answer(r, "deny")
        hold = poll(lambda: [p for p in app.pending() if p["tool_name"] == "Edit"], "the Edit request")[0]
        for rule in app.rules():
            app.ok(app.post("/api/permission/rule/delete", {"rule_id": rule["rule_id"]}))
        app.answer(hold, "deny")
    assert not refused, refused


@pytest.mark.parametrize("command,prefixes", [
    ("git status", ["npm test", "git stat", "git status -s", "status"]),
    ("cd x && make", ["cd", "cd x", "cd x && make", "make"]),
    ("git status | cat", ["git status"]),
    ("git status\nrm x", ["git status"])])
def test_fix4_cd_prefix_that_does_not_match_is_refused(app, command, prefixes):
    """Fix 4 (c), (d): 400 in both scopes and nothing changed, also not for a waiting request the prefix does match."""
    app.ask(D, bash(command))
    app.wait_pending(1)
    app.ask(C, bash(prefixes[0]))
    waiting = app.wait_pending(2)
    for prefix in prefixes:
        for scope in ("session", "project"):
            st, out = app.post("/api/permission/answer", {"request_id": waiting[0]["request_id"], "decision": "always",
                                                          "scope": scope, "prefix": prefix})
            assert st == 400 and err(out) == "prefix does not match this command", (prefix, scope, st, out)
    assert app.pending() == waiting and app.rules() == []
    assert app.events("result") == []
    assert app.answer(waiting[0], "always")["rule"]["prefix"] is None


@pytest.mark.parametrize("command,prefix", [
    ("git status -s", None), ("ls", None), ("npm run build --watch", "npm run build"), ("npm test", " npm "),
    ("rm -rf x", "rm -rf"), ("bash -c x", "bash -c x")])
def test_fix4_matching_prefix_still_works(app, command, prefix):
    """Fix 4: the suggestion (None here) and any other matching prefix, also one never suggested, create the rule."""
    run_id = app.ask(D, bash(command), bash(command))
    r = app.one_pending()
    prefix = prefix or r["suggested_prefix"]
    out = app.answer(r, "always", prefix=prefix)
    assert out["request"]["status"] == "allowed" and out["rule"]["prefix"] == prefix.strip()
    app.wait_run(run_id)
    assert [x["decided_by"] for x in app.history(D)] == ["rule", "user"]


# ---------------------------------------------------------------- Review fix 5: a busy database, a failing adapter


LOCK_S = 35  # longer than the app's 30 s busy timeout


def hold_write_lock(db, seconds=LOCK_S):
    db.isolation_level = None
    db.execute("BEGIN IMMEDIATE")
    locked_at = time.time()
    try:
        time.sleep(seconds)
    finally:
        db.execute("ROLLBACK")
    return locked_at


def assert_denied_is_not_pending(app, db, sid):
    """Fix 5 (c). Reads the table itself: a read through the API would settle a row left pending. Returns the rows."""
    denied = [e["tool_use_id"] for e in app.events("result", sid) if (e["decision"] or {}).get("behavior") != "allow"]
    assert denied, "the CLI received no deny"
    rows = [db.execute("SELECT * FROM permission_request WHERE tool_use_id = ?", (i,)).fetchone() for i in denied]
    assert all(r["status"] != "pending" for r in rows), [dict(r) for r in rows]
    return rows


def test_fix5_ac_timeout_while_the_database_is_busy(app):
    """Fix 5 (a), (c): locked from before `expires_at` for 35 s: the timeout text, and the row is `timed_out`."""
    app.settings(permission_timeout_s=2)
    with contextlib.closing(app.db()) as db:
        app.ask(D, bash("make"))
        r = app.one_pending()
        assert hold_write_lock(db) < r["expires_at"], "test setup: the lock came after expires_at"
        assert app.results(D)[0]["decision"] == {"behavior": "deny", "message": "No answer in the app within 2 s: denied."}
        row, = assert_denied_is_not_pending(app, db, D)
    assert (row["request_id"], row["status"], row["decided_by"]) == (r["request_id"], "timed_out", "timeout")
    assert_request(app.history(D)[0], request_id=r["request_id"], status="timed_out", decided_by="timeout")


def test_fix5_b_allow_after_the_database_was_busy(app):
    """Fix 5 (b): a 35 s lock does not end a pending request; an `allow` after it reaches the CLI."""
    with contextlib.closing(app.db()) as db:
        app.ask(D, bash("make"))
        r = app.one_pending()
        hold_write_lock(db)
    assert app.events("result", D) == [], "answered although nobody did"
    assert app.one_pending() == r
    app.answer(r, "allow")
    assert app.results(D)[0]["decision"] == {"behavior": "allow", "updatedInput": r["input"]}
    assert_request(app.history(D)[0], status="allowed", decided_by="user")


def test_fix5_c_other_error_cancels_before_the_deny(app):
    """Fix 5 bullet 2, (c): the request table is gone for 3 s ("no such table" is not a busy database): the adapter
    retries until it can set the row `cancelled`, and denies."""
    with contextlib.closing(app.db()) as db:
        app.ask(D, bash("make"))
        r = app.one_pending()
        db.execute("ALTER TABLE permission_request RENAME TO permission_request_away")
        try:
            time.sleep(3)
        finally:
            db.execute("ALTER TABLE permission_request_away RENAME TO permission_request")
        result = app.results(D)[0]["decision"]
        assert result and result["behavior"] == "deny" and result["message"], result
        row, = assert_denied_is_not_pending(app, db, D)
    assert (row["request_id"], row["status"], row["decided_by"]) == (r["request_id"], "cancelled", None)
    assert app.pending() == []


# ---------------------------------------------------------------- Interface: errors, order, cap


def test_answer_validation(app):
    """Interface POST /api/permission/answer: every documented 400 and 404; the request stays pending."""
    app.ask(D, bash("ls"), edit())
    r = app.one_pending()

    def refused(**body):
        st, out = app.post("/api/permission/answer", {"request_id": r["request_id"], **body})
        assert st == 400 and err(out), (body, st, out)
        return err(out)
    refused(decision="maybe")
    refused(decision=None)
    refused()
    refused(decision="always", scope="global")
    refused(decision="always", prefix="")
    refused(decision="always", prefix=" \t\n ")
    st, out = app.post("/api/permission/answer", {"request_id": 987654, "decision": "allow"})
    assert st == 404 and err(out), (st, out)
    st, _ = app.post("/api/permission/answer", {"decision": "allow"})
    assert st in (400, 404)
    assert app.one_pending() == r and app.rules() == []
    app.answer(r, "allow")
    r = poll(lambda: [p for p in app.pending() if p["tool_name"] == "Edit"], "the Edit request")[0]
    assert refused(decision="always", prefix="git") == "prefix applies to Bash only"
    assert app.one_pending() == r and app.rules() == []


def test_get_errors(app):
    """Interface: 400 for a malformed id, 404 for an unknown session."""
    assert app.get("/api/permissions?session=not-an-id")[0] == 400
    assert app.get("/api/permissions?session=" + UNKNOWN)[0] == 404
    assert app.get("/api/permission/rules?session=" + UNKNOWN)[0] == 404
    assert app.post("/api/permission/rule/delete", {"rule_id": 987654})[0] == 404


def test_history_order_and_cap(app):
    """Interface: `history` newest first, at most 100; rules newest first is in the duplicate-rule test."""
    run_id = app.ask(D, *[edit("f%d" % i) for i in range(104)])
    app.answer(app.one_pending(), "always")
    app.wait_run(run_id, cap=60)
    assert [r["summary"] for r in app.history(D)] == ["f%d" % i for i in range(103, 3, -1)]


# ---------------------------------------------------------------- Settings


def test_settings_validation_and_defaults(app):
    """Settings table: values, range, 400 for other types; a refused value changes nothing."""
    stored = app.ok(app.get("/api/settings"))
    assert stored.get("permission_prompts", True) is True and stored.get("permission_timeout_s", 300) == 300
    app.settings(permission_prompts=False, permission_timeout_s=3600)
    for key, bad in [("permission_prompts", v) for v in ("true", 1, 0, None, [], "")] + \
                    [("permission_timeout_s", v) for v in (0, -1, 3601, 1.5, "5", True, None, [])]:
        st, out = app.post("/api/settings", {key: bad})
        assert st == 400, (key, bad, st, out)
    stored = app.ok(app.get("/api/settings"))
    assert stored["permission_prompts"] is False and stored["permission_timeout_s"] == 3600
    app.settings(permission_timeout_s=1, permission_prompts=True)
    assert app.ok(app.get("/api/settings"))["permission_timeout_s"] == 1


# ---------------------------------------------------------------- Data


def test_tables_and_rows(app):
    """Data: migration 0012, both tables STRICT with the documented columns and values."""
    app.ask(D, bash("make all"), edit("/a"))
    first = app.one_pending()
    session_rule = app.answer(first, "always", prefix="make")["rule"]
    second = app.one_pending()
    project_rule = app.answer(second, "always", scope="project")["rule"]
    assert "0012.permission-approval" in app.ok(app.get("/api/health"))["migrations"]
    db = app.db()
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] >= 12
        for table, columns in (("permission_request", (REQUEST_KEYS - {"session_title", "input", "summary", "suggested_prefix"})
                                | {"input_json"}),
                               ("permission_rule", RULE_KEYS)):
            assert {r["name"] for r in db.execute("PRAGMA table_info(%s)" % table)} == columns
            assert db.execute("SELECT strict FROM pragma_table_list WHERE name = ?", (table,)).fetchone()[0] == 1
        row = db.execute("SELECT * FROM permission_request WHERE request_id = ?", (first["request_id"],)).fetchone()
        assert json.loads(row["input_json"]) == {"command": "make all"}
        assert (row["session_id"], row["run_id"], row["tool_name"], row["status"], row["decided_by"], row["rule_id"],
                row["timeout_s"]) == (D, first["run_id"], "Bash", "allowed", "user", session_rule["rule_id"], 300)
        assert all("T" in row[k] and row[k].endswith("Z") for k in ("created_at", "expires_at", "answered_at"))
        rules = [tuple(r) for r in db.execute("SELECT scope, session_id, directory, tool_name, prefix, "
                                              "created_from_request_id FROM permission_rule ORDER BY rule_id")]
        assert rules == [("session", D, None, "Bash", "make", first["request_id"]),
                         ("project", None, app.env.cwd, "Edit", None, second["request_id"])]
        assert project_rule["rule_id"] != session_rule["rule_id"]
    finally:
        db.close()


def test_export_and_restore(env, monkeypatch):
    """Data: "they belong in the JSON export and its restore"."""
    base, stop = start_server(monkeypatch)
    app = App(env, base)
    use_plans(monkeypatch, app)
    try:
        run_id = app.ask(D, bash("make all"), edit("/a"))
        app.answer(app.one_pending(), "always", prefix="make")
        app.answer(app.one_pending(), "deny", message="kept")
        app.wait_run(run_id)
        history, rules = app.history(D), app.rules()
        saved = app.ok(app.post("/api/backup", {}))
        db_path = app.ok(app.get("/api/health"))["db_path"]
    finally:
        app.finish_everything()
        stop()
    with open(saved["export"], encoding="utf-8") as f:
        tables = json.load(f)["tables"]
    assert len(tables["permission_request"]) == 2 and len(tables["permission_rule"]) == 1
    shutil.rmtree(os.path.dirname(saved["backup"]))
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    app.base, stop = start_server(monkeypatch)
    try:
        assert app.history(D) == history and app.rules() == rules
        app.wait_run(app.ask(D, bash("make test")))
        assert app.history(D)[0]["decided_by"] == "rule"
    finally:
        app.finish_everything()
        stop()


# ---------------------------------------------------------------- Mechanism: several instances, app closed


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_two_instances_and_a_closed_app(env, monkeypatch):
    """Mechanism: "several app instances work, and a request still times out when the app is closed" (kill -9 here:
    a clean stop kills the run)."""
    app = App(env, None)
    use_plans(monkeypatch, app)
    servers = []

    def launch():
        port = free_port()
        servers.append(subprocess.Popen([sys.executable, os.path.join(REPO, "server.py"), "--port", str(port)], cwd=REPO,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        base = "http://127.0.0.1:%d" % port

        def up():
            try:
                app.base = base
                return app.get("/api/thread?id=" + D)[0] == 200
            except OSError:
                return False
        poll(up, "server.py on port %d" % port, 30)
        return base
    try:
        owner, other = launch(), launch()
        app.base = owner
        app.ask(D, bash("one"), bash("two"))
        app.base = other
        app.answer(app.one_pending(), "allow")
        assert app.results(D)[0]["decision"]["behavior"] == "allow"
        app.answer(app.one_pending(), "deny")
        assert app.results(D, 2)[1]["decision"]["message"] == "Denied in the app."
        app.settings(permission_timeout_s=3)
        app.base = owner
        app.ask(C, bash("orphan"))
        app.one_pending()
        for s in servers:
            s.kill()
            s.wait()
        assert app.results(C)[0]["decision"]["message"] == "No answer in the app within 3 s: denied."
    finally:
        for s in servers:
            s.kill()
            s.wait()
        for pid in {e["pid"] for e in app.events("start")}:
            if is_fake(pid):
                os.killpg(pid, signal.SIGKILL)
