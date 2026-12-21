"""Blind (black-box) suite for "Provider interface", written from docs/features/provider-interface.md alone.

The author did not read the implementation. A second provider, `tests.fake_provider` (key `fake`, with a
sibling `tests.fake_provider.nofork` without the fork capabilities), is written from the spec's
"Interface (Python)" section and registered through `CLAUDE_FORKS_PROVIDERS`; the app is then driven
through the HTTP API of a server started in-process (as in tests/test_labels_blind.py) with the fake
`claude` of tests/bin and the fake CLI of tests/fake_provider/fakecli.py. The database is read directly
only for what the spec names (`provider`, `file_kind`, `permission_preset_args`, `session`, `run`,
`source_file`, `fork` rows). Each test cites the spec item it checks ("Acceptance n", "Rule n" or the
Interface clause) in its docstring.
"""
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from conftest import A, B, C, D, REPO

FAKECLI = os.path.join(REPO, "tests", "fake_provider", "fakecli.py")
S1 = "aaaaaaaa-0000-4000-8000-000000000001"
S2 = "aaaaaaaa-0000-4000-8000-000000000002"
S3 = "aaaaaaaa-0000-4000-8000-000000000003"
UNKNOWN = "99999999-9999-4999-8999-999999999999"
ALL_CAPS = {"headless", "interactive", "images", "prefix_fork", "lean_fork"}
PRESETS = ("auto", "bypass", "edits", "settings", "tools")
PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
IMAGE = {"media_type": "image/png", "data": PNG}
TURNS = [("user", "What is the xylophone protocol?"), ("assistant", "The xylophone protocol is striped and loud."),
         ("user", "And the marimba?"), ("assistant", "Marimbas hum softly.")]


# ---------------------------------------------------------------- helpers


def fake():
    """The fake provider object (imported lazily: the suite must collect before the implementation exists)."""
    import tests.fake_provider as fp
    return fp.PROVIDER


def is_uuid(s):
    import re
    return isinstance(s, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s) is not None


def ts(n):
    return "2026-02-01T10:%02d:%02dZ" % (n // 60, n % 60)


def write_transcript(path, cwd, turns, start=1, parent=None):
    """Write (or append) the fake provider's own format: one object per line, ids m<n>, parent chain."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = []
    n = start
    with open(path, "a", encoding="utf-8") as f:
        for role, text in turns:
            o = {"id": "m%d" % n, "parent": parent, "role": role, "text": text, "ts": ts(n), "cwd": cwd}
            f.write(json.dumps(o) + "\n")
            lines.append(o)
            parent = o["id"]
            n += 1
    return lines


def read_lines(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def strip_add_dirs(argv):
    out, i = [], 0
    while i < len(argv):
        if argv[i] == "--add-dir" and i + 1 < len(argv):
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


def err(out):
    return out.get("error") if isinstance(out, dict) else None


def text_of(message):
    return "\n\n".join(b["text"] for b in message["blocks"] if b["type"] == "text")


def dicts_with_keys(obj, keys):
    found = []
    if isinstance(obj, dict):
        if set(keys) <= set(obj):
            found.append(obj)
        for v in obj.values():
            found += dicts_with_keys(v, keys)
    elif isinstance(obj, list):
        for v in obj:
            found += dicts_with_keys(v, keys)
    return found


def run_cli(*args, drop=()):
    env = {k: v for k, v in os.environ.items() if k not in drop}
    return subprocess.run([sys.executable, "-m", "forks", *args], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=120)


class App:
    def __init__(self, env, base, server, httpd):
        self.env, self.base, self.server, self.httpd = env, base, server, httpd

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

    def close(self):
        end = time.time() + 20
        while time.time() < end:
            with self.server.SERVICE.runs.lock:
                if not self.server.SERVICE.runs.watchers:
                    break
            time.sleep(0.05)
        self.httpd.shutdown()
        self.server.SERVICE.stop()

    # --- helpers -------------------------------------------------------------------------
    def db(self):
        st, h = self.get("/api/health")
        assert st == 200, (st, h)
        c = sqlite3.connect(h["db_path"])
        c.row_factory = sqlite3.Row
        return c

    def ingest(self):
        st, out = self.post("/api/ingest", {})
        assert st == 200, (st, out)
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

    def session(self, sid):
        st, s = self.get("/api/session?id=" + sid)
        assert st == 200, (st, s)
        return s

    def thread(self, sid):
        st, t = self.get("/api/thread?id=" + sid)
        assert st == 200, (st, t)
        return t

    def tree(self, sid):
        st, t = self.get("/api/tree?id=" + sid)
        assert st == 200, (st, t)
        return t

    def providers(self):
        st, ps = self.get("/api/providers")
        assert st == 200, (st, ps)
        assert isinstance(ps, list), ps
        return ps

    def provider(self, key):
        for p in self.providers():
            if p["key"] == key:
                return p
        raise AssertionError("provider %s not listed: %s" % (key, self.providers()))

    def health(self):
        st, h = self.get("/api/health")
        assert st == 200, (st, h)
        return h

    def runs(self, sid):
        st, runs = self.get("/api/runs?session_id=" + sid)
        assert st == 200, (st, runs)
        return runs

    def wait_run(self, sid, run_id=None, cap=30):
        end = time.time() + cap
        while time.time() < end:
            for r in self.runs(sid):
                if run_id is None or r["run_id"] == run_id:
                    if r["status"] not in ("starting", "running", "orphaned"):
                        return r
                    break
            time.sleep(0.2)
        raise AssertionError("run of %s still active after %ss: %s" % (sid, cap, self.runs(sid)))

    def wait_messages(self, sid, n, cap=30):
        end = time.time() + cap
        last = None
        while time.time() < end:
            st, s = self.get("/api/session?id=" + sid)
            last = (st, s)
            if st == 200 and len(s["messages"]) >= n and not s["running"]:
                return s
            time.sleep(0.2)
        raise AssertionError("session %s did not reach %d messages in %ss: %s" % (sid, n, cap, last))

    def wait_thread(self, sid, cap=30):
        end = time.time() + cap
        while time.time() < end:
            st, t = self.get("/api/thread?id=" + sid)
            if st == 200 and not t["running"]:
                return t
            time.sleep(0.2)
        raise AssertionError("thread still running after %ss: %s" % (cap, sid))

    def new(self, question="hello fake", provider="fake", model="fake-1", perm="edits", **extra):
        body = {"cwd": self.env.cwd, "question": question, "prompt": question, "model": model, "perm": perm,
                "launch": "inline"}
        if provider is not None:
            body["provider"] = provider
        body.update(extra)
        return self.post("/api/new", body)

    def fake_session(self, sid=S1, turns=TURNS, provider=None):
        """Write a transcript in the fake format and ingest it; returns its path."""
        p = (provider or fake()).transcript_path(self.env.cwd, sid)
        write_transcript(p, self.env.cwd, turns)
        self.ingest()
        return p

    def counts(self):
        db = self.db()
        try:
            return {t: db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("session", "run", "fork")}
        finally:
            db.close()


def start(env, monkeypatch):
    import server
    monkeypatch.setattr(server, "SERVICE", None)
    httpd = server.serve(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    server.SERVICE.scheduler.first_sweep_done.wait(30)
    deadline = time.time() + 30
    while time.time() < deadline and server.SERVICE.scheduler.sweeps < 1:
        time.sleep(0.1)
    return App(env, base, server, httpd)


@pytest.fixture
def fake_env(env, monkeypatch):
    """The conftest env plus the fake provider: its data directory and CLAUDE_FORKS_PROVIDERS, set before any start."""
    d = env.tmp / "fake"
    d.mkdir()
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    monkeypatch.setenv("FAKE_PROVIDER_DIR", str(d))
    monkeypatch.setenv("CLAUDE_FORKS_PROVIDERS", "tests.fake_provider")
    pp = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", REPO + (os.pathsep + pp if pp else ""))
    monkeypatch.delenv("FAKE_CLI_SLEEP", raising=False)
    monkeypatch.delenv("FAKE_CLI_EXIT", raising=False)
    env.fake_dir = str(d)
    env.fpath = lambda sid: os.path.join(str(d), sid + ".jsonl")
    return env


@pytest.fixture
def app(fake_env, monkeypatch):
    a = start(fake_env, monkeypatch)
    try:
        yield a
    finally:
        a.close()


@pytest.fixture
def app_nofork(fake_env, monkeypatch):
    """Both fake providers: `fake` (prefix_fork, lean_fork) and `fake_nofork` (headless only)."""
    monkeypatch.setenv("CLAUDE_FORKS_PROVIDERS", "tests.fake_provider,tests.fake_provider.nofork")
    a = start(fake_env, monkeypatch)
    try:
        yield a
    finally:
        a.close()


@pytest.fixture
def fconn(fake_env):
    """A plain app connection after prepare_database() (which loads and installs the providers)."""
    from forks import db, service
    service.prepare_database()
    c = db.connect()
    yield c
    c.close()


# ---------------------------------------------------------------- Acceptance 1: no provider imports in the core


def test_a1_core_names_no_provider_package():
    """Acceptance 1, Rule 1: forks/**/*.py (minus forks/providers/claude_code/ and forks/providers/__init__.py),
    server.py and app.py contain no `providers.claude_code` and no literal 'claude_code' / "claude_code"."""
    files = [os.path.join(REPO, "server.py"), os.path.join(REPO, "app.py")]
    registry = os.path.join(REPO, "forks", "providers", "__init__.py")
    builtin = os.path.join(REPO, "forks", "providers", "claude_code")
    for root, dirs, names in os.walk(os.path.join(REPO, "forks")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        if os.path.realpath(root).startswith(os.path.realpath(builtin)):
            continue
        for n in sorted(names):
            p = os.path.join(root, n)
            if n.endswith(".py") and p != registry:
                files.append(p)
    assert len(files) > 5, files
    bad = []
    for p in files:
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if "providers.claude_code" in line or "'claude_code'" in line or '"claude_code"' in line:
                    bad.append("%s:%d: %s" % (os.path.relpath(p, REPO), i, line.strip()))
    assert not bad, "\n".join(bad)


# ---------------------------------------------------------------- Acceptance 2: registry


def test_a2_registry_contract(fake_env, scanned):
    """Acceptance 2 + Interface `forks.providers`: get, KeyError, register ValueError / no-op, keys order,
    default, for_session (LookupError that is not a KeyError for an unknown session), load twice, errors."""
    import forks.providers as providers
    import tests.fake_provider as fp
    cc = providers.get("claude_code")
    assert cc.key == "claude_code"
    with pytest.raises(KeyError):
        providers.get("nope")
    keys = providers.keys()
    assert keys[0] == "claude_code" and "fake" in keys, keys
    assert providers.get("fake") is fp.PROVIDER
    # same object again: no-op; a different object under a taken key: ValueError
    providers.register(cc)
    providers.register(fp.PROVIDER)
    from tests.fake_provider.dup import PROVIDER as impostor
    assert impostor.key == "claude_code"
    with pytest.raises(ValueError):
        providers.register(impostor)
    assert providers.get("claude_code") is cc
    assert providers.default().key == "claude_code"
    with pytest.raises(LookupError) as ei:
        providers.for_session(scanned, UNKNOWN)
    assert not isinstance(ei.value, KeyError), "unknown session must be LookupError, not KeyError"
    assert providers.for_session(scanned, A).key == "claude_code"
    # a fake session ingested on this connection resolves to the fake provider
    p = fp.PROVIDER.transcript_path(fake_env.cwd, S1)
    write_transcript(p, fake_env.cwd, TURNS)
    assert fp.PROVIDER.ingest_session_file(scanned, p) == "ok"
    assert providers.for_session(scanned, S1) is fp.PROVIDER
    # load is safe to call twice and reports
    r = providers.load(scanned)
    assert set(r) >= {"loaded", "errors"} and "fake" in r["loaded"] and r["loaded"][0] == "claude_code", r
    assert r["errors"] == [] and providers.errors() == []


def test_a2_default_provider_setting(app):
    """Acceptance 2 + Settings clause: `default_provider` selects providers.default(); POST /api/settings validates
    it (400 unknown); GET /api/providers `default` follows; POST /api/new without `provider` uses it."""
    import forks.providers as providers
    st, out = app.post("/api/settings", {"default_provider": "nope"})
    assert st == 400, (st, out)
    assert app.provider("claude_code")["default"] is True and app.provider("fake")["default"] is False
    st, out = app.post("/api/settings", {"default_provider": "fake"})
    assert st == 200, (st, out)
    st, settings = app.get("/api/settings")
    assert st == 200 and settings.get("default_provider") == "fake", settings
    assert app.provider("fake")["default"] is True and app.provider("claude_code")["default"] is False
    assert providers.default().key == "fake"
    st, out = app.new(provider=None, question="default is fake")
    assert st == 200, (st, out)
    run = app.wait_run(out["id"], out["run_id"])
    assert run["provider"] == "fake" and run["argv"][1] == FAKECLI, run
    st, out = app.post("/api/settings", {"default_provider": "claude_code"})
    assert st == 200, (st, out)
    assert providers.default().key == "claude_code"
    assert app.provider("claude_code")["default"] is True


# ---------------------------------------------------------------- Acceptance 3: discovery and self-install


def test_a3_listed_in_providers_health_and_cli(app):
    """Acceptance 3 + Interface GET /api/providers, GET /api/health providers, `python -m forks providers`."""
    ps = app.providers()
    keys = [p["key"] for p in ps]
    assert keys[0] == "claude_code" and "fake" in keys, keys
    for p in ps:
        assert set(p) >= {"key", "label", "vendor", "capabilities", "default", "installed"}, p
        assert p["capabilities"] == sorted(p["capabilities"]) and set(p["capabilities"]) <= ALL_CAPS, p
        assert isinstance(p["default"], bool) and isinstance(p["installed"], bool)
    f = app.provider("fake")
    assert f["label"] == "Fake CLI" and f["vendor"] == "test"
    assert f["capabilities"] == ["headless", "lean_fork", "prefix_fork"]
    assert f["default"] is False and f["installed"] is True
    cc = app.provider("claude_code")
    assert cc["default"] is True and set(cc["capabilities"]) == ALL_CAPS and cc["installed"] is True
    h = app.health()
    assert set(h["providers"]) >= {"loaded", "errors"}, h["providers"]
    assert h["providers"]["loaded"][0] == "claude_code" and "fake" in h["providers"]["loaded"]
    assert h["providers"]["errors"] == []
    r = run_cli("providers")
    assert r.returncode == 0, (r.stdout, r.stderr)
    cli = json.loads(r.stdout)
    assert [p["key"] for p in cli] == ["claude_code", "codex", "fake"], cli
    by_key = {p["key"]: p for p in ps}
    for p in cli:
        assert p == by_key[p["key"]], (p, by_key[p["key"]])


def test_a3_install_rows_and_second_start_changes_nothing(fake_env, monkeypatch):
    """Acceptance 3, Rule 4: the provider, file_kind and permission_preset_args rows exist after startup, are the
    spec's columns, and a second start (install runs again) leaves every row as it was, without errors."""
    def snapshot(app):
        db = app.db()
        try:
            return {t: [tuple(r) for r in db.execute("SELECT * FROM %s ORDER BY 1, 2" % t)]
                    for t in ("provider", "file_kind", "permission_preset_args")}
        finally:
            db.close()

    app = start(fake_env, monkeypatch)
    try:
        db = app.db()
        try:
            prov = db.execute("SELECT provider_key, label, vendor, data_location, storage_format, has_ingester, "
                              "has_runner, adapter_module FROM provider WHERE provider_key = 'fake'").fetchall()
            assert [tuple(r) for r in prov] == [("fake", "Fake CLI", "test", fake_env.fake_dir, "jsonl", 1, 1,
                                                  "tests.fake_provider")]
            kinds = db.execute("SELECT kind, provider, incremental FROM file_kind WHERE provider = 'fake'").fetchall()
            assert ("fake_transcript", "fake", 1) in [tuple(r) for r in kinds], kinds
            presets = db.execute("SELECT preset_key, argv_json FROM permission_preset_args WHERE provider = 'fake' "
                                 "ORDER BY preset_key").fetchall()
            assert [(r[0], json.loads(r[1])) for r in presets] == [(p, ["--perm", p]) for p in PRESETS]
            assert db.execute("SELECT count(*) FROM provider WHERE provider_key = 'claude_code'").fetchone()[0] == 1
        finally:
            db.close()
        before = snapshot(app)
    finally:
        app.close()
    app = start(fake_env, monkeypatch)
    try:
        assert snapshot(app) == before
        h = app.health()
        assert h["providers"]["errors"] == [] and "fake" in h["providers"]["loaded"]
        assert "fake" in [p["key"] for p in app.providers()]
    finally:
        app.close()


def test_a3_provider_row_loads_module_without_env(app):
    """Rule 3 (second source): once the `provider` row names `adapter_module`, a start without
    CLAUDE_FORKS_PROVIDERS still loads the module (seen through `python -m forks providers`, a clean process)."""
    assert "fake" in [p["key"] for p in app.providers()]
    r = run_cli("providers", drop=("CLAUDE_FORKS_PROVIDERS",))
    assert r.returncode == 0, (r.stdout, r.stderr)
    cli = json.loads(r.stdout)
    assert [p["key"] for p in cli] == ["claude_code", "codex", "fake"], cli


def test_a3_bad_modules_reported_and_server_answers(fake_env, monkeypatch):
    """Acceptance 3, Rule 3: a module that does not import, one without PROVIDER, one whose key is taken, and
    one that does not exist are each reported in /api/health providers.errors and skipped; the app starts and
    answers; `python -m forks providers` exits 1."""
    bad = ["tests.fake_provider.broken", "tests.fake_provider.empty", "tests.fake_provider.dup",
           "tests.no_such_module_xyz"]
    monkeypatch.setenv("CLAUDE_FORKS_PROVIDERS", ",".join(["tests.fake_provider"] + bad))
    app = start(fake_env, monkeypatch)
    try:
        h = app.health()
        errors = h["providers"]["errors"]
        assert isinstance(errors, list) and errors, h["providers"]
        for e in errors:
            assert set(e) >= {"module", "error"} and isinstance(e["error"], str) and e["error"], e
        assert {e["module"] for e in errors} == set(bad), errors
        assert "fake" in h["providers"]["loaded"] and "claude_code" in h["providers"]["loaded"]
        keys = [p["key"] for p in app.providers()]
        assert "fake" in keys and keys.count("claude_code") == 1
        assert app.provider("claude_code")["label"] != "Impostor"
        assert len(app.rows()) >= 4                                   # the server still answers
        import forks.providers as providers
        assert {e["module"] for e in providers.errors()} == set(bad)
        r = run_cli("providers")
        assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
        if r.stdout.strip():
            cli = json.loads(r.stdout)
            assert "fake" in [p["key"] for p in cli]
    finally:
        app.close()


# ---------------------------------------------------------------- Acceptance 4: ingest


def test_a4_startup_sweep_ingests(fake_env, monkeypatch):
    """Acceptance 4 (startup sweep): a transcript in the provider's format written before the start is listed
    with provider = fake after the first sweep."""
    p = fake_env.fpath(S1)
    write_transcript(p, fake_env.cwd, TURNS)
    app = start(fake_env, monkeypatch)
    try:
        end = time.time() + 30
        row = None
        while time.time() < end:
            row = next((r for r in app.rows() if r["id"] == S1), None)
            if row:
                break
            time.sleep(0.3)
        assert row, "fake session not listed after the startup sweep"
        assert row["provider"] == "fake" and row["path"] == p and row["messageCount"] == 4, row
    finally:
        app.close()


def test_a4_ingest_lists_renders_searches_and_trees(app):
    """Acceptance 4 (POST /api/ingest) + Interface: provider on /api/sessions, /api/session, /api/tree; messages
    in order; search finds a word; the tree has the session as root."""
    p = app.fake_session()
    row = app.session_row(S1)
    assert row["provider"] == "fake" and row["path"] == p and row["cwd"] == app.env.cwd, row
    assert row["messageCount"] == 4 and row["depth"] == 0 and row["transcriptStatus"] == "ok"
    assert row["title"].startswith("What is the xylophone")
    s = app.session(S1)
    assert s["provider"] == "fake" and s["id"] == S1 and s["path"] == p and s["running"] is False
    assert [m["role"] for m in s["messages"]] == ["user", "assistant", "user", "assistant"]
    assert [text_of(m) for m in s["messages"]] == [t for _, t in TURNS]
    assert [m["line"] for m in s["messages"]] == [0, 1, 2, 3]
    assert all(m["inherited"] is False for m in s["messages"])
    assert s["meta"]["cwd"] == app.env.cwd
    st, hits = app.get("/api/search?q=xylophone")
    assert st == 200, hits
    mine = [h for h in hits if h["session_id"] == S1]
    assert len(mine) == 2 and {h["kind"] for h in mine} == {"prompt", "reply"}, hits
    st, hits = app.get("/api/search?q=marimba&kinds=prompt")
    assert st == 200 and [h["session_id"] for h in hits] == [S1] and hits[0]["line"] == 2, hits
    t = app.tree(S1)
    assert t["root_id"] == S1 and t["id"] == S1
    assert [n["id"] for n in t["nodes"]] == [S1]
    n = t["nodes"][0]
    assert n["provider"] == "fake" and n["parent_id"] is None and n["message_count"] == 4, n
    # the other providers' sessions are untouched and carry their own key
    assert {r["id"] for r in app.rows()} >= {A, B, C, D, S1}
    assert all(r["provider"] == "claude_code" for r in app.rows() if r["id"] in (A, B, C, D))


def test_a4_ingest_is_incremental(app):
    """Acceptance 4 + Interface ingest_session_file (new lines only when the file grew) and TranscriptWriter
    (re-ingesting a grown file appends only the new messages): a grown transcript shows every message once."""
    p = app.fake_session()
    write_transcript(p, app.env.cwd, [("user", "Third question, kazoo?"), ("assistant", "Kazoos buzz.")], start=5,
                     parent="m4")
    app.ingest()
    s = app.session(S1)
    assert [text_of(m) for m in s["messages"]] == [t for _, t in TURNS] + ["Third question, kazoo?", "Kazoos buzz."]
    app.ingest()
    assert len(app.session(S1)["messages"]) == 6
    assert app.session_row(S1)["messageCount"] == 6
    st, hits = app.get("/api/search?q=kazoo")
    assert st == 200 and len([h for h in hits if h["session_id"] == S1]) == 2, hits
    db = app.db()
    try:
        sf = db.execute("SELECT status, provider, kind FROM source_file WHERE path = ?", (p,)).fetchone()
        assert tuple(sf) == ("ok", "fake", "fake_transcript"), tuple(sf)
    finally:
        db.close()


def test_a4_session_by_path_uses_is_transcript_path(app):
    """Interface is_transcript_path: `GET /api/session?path=` accepts a path inside the provider's data directory
    and rejects one outside every provider's data (400)."""
    p = app.fake_session()
    st, s = app.get("/api/session?path=" + urllib.request.quote(p))
    assert st == 200 and s["id"] == S1 and s["provider"] == "fake", (st, s)
    other = os.path.join(str(app.env.tmp), "elsewhere", S2 + ".jsonl")
    write_transcript(other, app.env.cwd, TURNS)
    st, out = app.get("/api/session?path=" + urllib.request.quote(other))
    assert st == 400, (st, out)


# ---------------------------------------------------------------- Acceptance 5: new session


def test_a5_new_runs_build_argv_in_cwd_and_ingests(app):
    """Acceptance 5: POST /api/new with the provider runs exactly build_argv("new", ...) in cwd with run.provider
    and run.output_format of the provider; the CLI's transcript is ingested and the run row carries parse_output."""
    before = app.counts()
    st, out = app.new(question="hello fake", perm="edits")
    assert st == 200, (st, out)
    sid, run_id = out["id"], out["run_id"]
    assert is_uuid(sid) and out["launched"] == "inline" and out["cwd"] == app.env.cwd, out
    assert out["path"] == app.env.fpath(sid) and out["provider"] == "fake"
    run = app.wait_run(sid, run_id)
    expected = fake().build_argv("new", sid, "hello fake", "fake-1", ["--perm", "edits"], [])[0]
    assert run["argv"] == expected, (run["argv"], expected)
    assert run["provider"] == "fake" and run["output_format"] == "fake-json" and run["mode"] == "new", run
    assert run["status"] == "succeeded" and run["exit_code"] == 0, run
    assert run["stdin_format"] is None and run["stdin_payload"] is None
    assert run["permission_preset"] == "edits" and run["model_requested"] == "fake-1"
    assert run["reported_native_session_id"] == sid and run["reported_cli_version"] == "0.1-fake"
    assert run["reported_model"] == "fake-1" and run["result_status"] == "success" and run["result_is_error"] == 0
    assert run["result_cost_usd"] == pytest.approx(0.01) and run["result_num_turns"] == 1
    assert run["result_duration_ms"] == 5 and run["result_duration_api_ms"] == 3
    db = app.db()
    try:
        r = db.execute("SELECT provider, output_format, argv_json, mode FROM run WHERE run_id = ?", (run_id,)).fetchone()
        assert r["provider"] == "fake" and r["output_format"] == "fake-json" and r["mode"] == "new"
        assert json.loads(r["argv_json"]) == expected
        s = db.execute("SELECT provider, native_session_id FROM session WHERE session_id = ?", (sid,)).fetchone()
        assert tuple(s) == ("fake", sid)
    finally:
        db.close()
    lines = read_lines(app.env.fpath(sid))
    assert [o["role"] for o in lines] == ["user", "assistant"]
    assert os.path.realpath(lines[0]["cwd"]) == os.path.realpath(app.env.cwd)          # ran in cwd
    s = app.wait_messages(sid, 2)
    assert s["provider"] == "fake"
    assert [text_of(m) for m in s["messages"]] == ["hello fake", "fake reply to: hello fake"]
    row = app.session_row(sid)
    assert row["provider"] == "fake" and row["origin"] == "app_new" and row["cwd"] == app.env.cwd, row
    after = app.counts()
    assert after["session"] == before["session"] + 1 and after["run"] == before["run"] + 1


def test_a5_new_with_other_preset_and_runs_listing(app):
    """Acceptance 5 / Rule 4: the preset's permission_preset_args row is what build_argv receives; Interface
    GET /api/runs: each run carries `provider`."""
    st, out = app.new(question="with tools", perm="tools")
    assert st == 200, (st, out)
    run = app.wait_run(out["id"], out["run_id"])
    assert run["argv"] == fake().build_argv("new", out["id"], "with tools", "fake-1", ["--perm", "tools"], [])[0]
    assert all("provider" in r for r in app.runs(out["id"]))
    assert [r["provider"] for r in app.runs(out["id"])] == ["fake"]


def test_a5_unknown_provider_is_400(app):
    """Interface POST /api/new: 400 `unknown provider`; nothing created."""
    before = app.counts()
    st, out = app.new(provider="nope")
    assert st == 400 and "unknown provider" in (err(out) or ""), (st, out)
    st, out = app.new(provider=42)
    assert st == 400, (st, out)
    assert app.counts() == before
    assert sorted(os.listdir(app.env.fake_dir)) == []


def test_a5_slow_run_is_running_then_succeeds(app, monkeypatch):
    """Acceptance 5 + Interface tail_sessions: a slow CLI leaves the run `running` first, then the reply is ingested."""
    monkeypatch.setenv("FAKE_CLI_SLEEP", "2")
    st, out = app.new(question="slowly")
    assert st == 200, (st, out)
    st, runs = app.get("/api/runs?session_id=" + out["id"])
    assert st == 200 and runs and runs[0]["status"] in ("starting", "running") and runs[0]["provider"] == "fake", runs
    monkeypatch.delenv("FAKE_CLI_SLEEP")
    run = app.wait_run(out["id"], out["run_id"])
    assert run["status"] == "succeeded", run
    s = app.wait_messages(out["id"], 2)
    assert text_of(s["messages"][-1]) == "fake reply to: slowly"


# ---------------------------------------------------------------- Acceptance 6: continue


def test_a6_continue_runs_resume_argv(app, monkeypatch):
    """Acceptance 6: POST /api/continue on a fake session runs build_argv("resume", ...) of the fake provider in the
    session's directory; the reply is ingested; one run at a time (409)."""
    p = app.fake_session()
    st, out = app.post("/api/continue", {"id": S1, "question": "again please", "model": "fake-1", "perm": "tools"})
    assert st == 200 and out["ok"] is True and out["id"] == S1 and out["merged"] == [], (st, out)
    run = app.wait_run(S1, out["run_id"])
    expected = fake().build_argv("resume", S1, "again please", "fake-1", ["--perm", "tools"], [])[0]
    assert strip_add_dirs(run["argv"]) == expected, (run["argv"], expected)
    assert run["provider"] == "fake" and run["mode"] == "resume" and run["output_format"] == "fake-json"
    assert run["status"] == "succeeded" and run["reported_native_session_id"] == S1, run
    s = app.wait_messages(S1, 6)
    assert [text_of(m) for m in s["messages"][-2:]] == ["again please", "fake reply to: again please"]
    lines = read_lines(p)
    assert len(lines) == 6 and os.path.realpath(lines[-1]["cwd"]) == os.path.realpath(app.env.cwd)
    monkeypatch.setenv("FAKE_CLI_SLEEP", "2")
    st, out = app.post("/api/continue", {"id": S1, "question": "slow", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    st, out2 = app.post("/api/continue", {"id": S1, "question": "too soon", "model": "fake-1", "perm": "edits"})
    assert st == 409, (st, out2)
    monkeypatch.delenv("FAKE_CLI_SLEEP")
    app.wait_run(S1, out["run_id"])
    assert len(app.wait_messages(S1, 8)["messages"]) == 8


def test_a6_continue_by_path(app):
    """Acceptance 6 + Interface is_transcript_path: `path` of the fake transcript addresses the session too."""
    p = app.fake_session()
    st, out = app.post("/api/continue", {"path": p, "question": "by path", "model": "fake-1", "perm": "edits"})
    assert st == 200 and out["id"] == S1, (st, out)
    run = app.wait_run(S1, out["run_id"])
    assert run["provider"] == "fake" and run["mode"] == "resume"
    assert text_of(app.wait_messages(S1, 6)["messages"][-1]) == "fake reply to: by path"


# ---------------------------------------------------------------- Acceptance 7: fork


def test_a7_fork_calls_copy_prefix(app):
    """Acceptance 7: POST /api/fork at a line calls copy_prefix(parent_path, line, new_id); the new session has
    inherited_until_seq from the returned dict, provider = fake, and the opening run's argv from build_argv."""
    p = app.fake_session()
    cut = app.session(S1)["messages"][1]
    assert cut["role"] == "assistant" and cut["line"] == 1
    st, out = app.post("/api/fork", {"session_id": S1, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "why striped?", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    new = out["id"]
    assert is_uuid(new) and new != S1 and out["launched"] == "inline" and out["path"] == app.env.fpath(new), out
    assert out["cwd"] == app.env.cwd
    parent_lines = read_lines(p)
    assert read_lines(out["path"])[:2] == parent_lines[:2]                       # the copied prefix
    run = app.wait_run(new, out["run_id"])
    assert run["provider"] == "fake" and run["mode"] == "resume" and run["status"] == "succeeded", run
    expected = fake().build_argv("resume", new, "<prompt>", "fake-1", ["--perm", "edits"], [])[0]
    argv = strip_add_dirs(run["argv"])
    assert argv[:-1] == expected[:-1], (argv, expected)
    assert "why striped?" in argv[-1] and "striped" in argv[-1]
    db = app.db()
    try:
        f = db.execute("SELECT parent_session_id, cut_seq, cut_role, inherited_until_seq, dropped_call_ids, created_by "
                       "FROM fork WHERE session_id = ?", (new,)).fetchone()
        assert f is not None
        assert f["parent_session_id"] == S1 and f["cut_seq"] == 1 and f["inherited_until_seq"] == 2
        assert f["cut_role"] == "assistant" and f["created_by"] == "app"
        assert f["dropped_call_ids"] in (None, "[]")
        s = db.execute("SELECT provider, native_session_id FROM session WHERE session_id = ?", (new,)).fetchone()
        assert tuple(s) == ("fake", new)
    finally:
        db.close()
    th = app.wait_thread(new)
    assert th["provider"] == "fake", th.get("provider")
    fk = th["fork"]
    assert fk["source"] == S1 and fk["line"] == 1 and fk["uuid"] == cut["uuid"] and fk["role"] == "assistant"
    assert fk["path"] == out["path"] and fk["question"] == "why striped?" and fk["selection"] == "striped"
    assert [m["role"] for m in th["messages"]] == ["user", "assistant"]
    assert "why striped?" in text_of(th["messages"][0])
    assert text_of(th["messages"][1]).startswith("fake reply to: ")
    assert th["crumbs"][0]["id"] == S1
    s = app.session(new)
    assert s["provider"] == "fake"
    assert [m["inherited"] for m in s["messages"]] == [True, True, False, False]
    assert [text_of(m) for m in s["messages"][:2]] == [TURNS[0][1], TURNS[1][1]]
    row = app.session_row(new)
    assert row["provider"] == "fake" and row["depth"] == 1 and row["rootSessionId"] == S1 and row["origin"] == "fork"
    assert row["ownMessageCount"] == 2
    assert new in [c["id"] for c in app.session(S1)["forks"]]
    t = app.tree(S1)
    assert [n["id"] for n in t["nodes"]] == [S1, new]
    assert t["nodes"][1]["parent_id"] == S1 and t["nodes"][1]["provider"] == "fake" and t["nodes"][1]["cut_line"] == 1
    assert t["nodes"][0]["children"] == [new]


def test_a7_fork_of_a_fork_and_thread_ask(app):
    """Acceptance 7 + Interface POST /api/thread/ask: a follow-up on the thread uses the fake provider's resume argv;
    a nested fork cuts the thread's own transcript."""
    app.fake_session()
    cut = app.session(S1)["messages"][3]
    st, out = app.post("/api/fork", {"session_id": S1, "line": cut["line"], "uuid": cut["uuid"], "selection": "hum",
                                     "question": "how softly?", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    t1 = out["id"]
    app.wait_thread(t1)
    st, out = app.post("/api/thread/ask", {"id": t1, "question": "and louder?", "model": "fake-1", "perm": "auto"})
    assert st == 200 and out["merged"] == [], (st, out)
    run = app.wait_run(t1, out["run_id"])
    expected = fake().build_argv("resume", t1, "and louder?", "fake-1", ["--perm", "auto"], [])[0]
    assert strip_add_dirs(run["argv"]) == expected, (run["argv"], expected)
    th = app.wait_thread(t1)
    assert len(th["messages"]) == 4 and text_of(th["messages"][-1]) == "fake reply to: and louder?"
    last = [m for m in app.session(t1)["messages"] if m["role"] == "assistant"][-1]
    st, out = app.post("/api/fork", {"session_id": t1, "line": last["line"], "uuid": last["uuid"], "selection": "fake",
                                     "question": "nested?", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    t2 = out["id"]
    assert read_lines(out["path"])[:last["line"] + 1] == read_lines(app.env.fpath(t1))[:last["line"] + 1]
    th2 = app.wait_thread(t2)
    assert th2["fork"]["source"] == t1 and [c["id"] for c in th2["crumbs"]][:2] == [S1, t1]
    assert [n["id"] for n in app.tree(S1)["nodes"]] == [S1, t1, t2]
    assert all(n["provider"] == "fake" for n in app.tree(S1)["nodes"])


def test_a7_fork_without_prefix_fork_is_400_and_writes_nothing(app_nofork):
    """Acceptance 7, Rule 5: a session of a provider without `prefix_fork` cannot be forked: 400 naming the provider
    and `prefix_fork`, nothing written (no file, no session, no fork, no run); the other provider still can."""
    app = app_nofork
    from tests.fake_provider.nofork import PROVIDER as nofork
    assert app.provider("fake_nofork")["capabilities"] == ["headless"]
    p3 = app.fake_session(S3, provider=nofork)
    assert os.path.dirname(p3) == nofork.data_dir()
    assert app.session_row(S3)["provider"] == "fake_nofork"
    cut = app.session(S3)["messages"][1]
    before = app.counts()
    files = sorted(os.listdir(nofork.data_dir()))
    st, out = app.post("/api/fork", {"session_id": S3, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "why?", "model": "fake-1", "perm": "edits"})
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake_nofork" in e and "prefix_fork" in e, e
    assert app.counts() == before
    assert sorted(os.listdir(nofork.data_dir())) == files
    assert app.session(S3)["forks"] == [] and len(app.session(S3)["messages"]) == 4
    assert app.runs(S3) == []
    # the fake provider (with prefix_fork) still forks
    app.fake_session(S1)
    cut = app.session(S1)["messages"][1]
    st, out = app.post("/api/fork", {"session_id": S1, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "why?", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    app.wait_thread(out["id"])


def test_a7_lean_fork_without_lean_fork_is_400(app_nofork):
    """Rule 5: a lean fork on a provider without `lean_fork` is a 400 naming the provider and `lean_fork`."""
    app = app_nofork
    from tests.fake_provider.nofork import PROVIDER as nofork
    app.fake_session(S3, provider=nofork)
    cut = app.session(S3)["messages"][1]
    before = app.counts()
    st, out = app.post("/api/fork", {"session_id": S3, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "why?", "model": "fake-1", "perm": "edits", "lean": True})
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake_nofork" in e and "lean_fork" in e, e
    assert app.counts() == before


def test_a7_fork_estimate_answers_for_a_fake_session(app):
    """Interface: POST/GET /api/fork/estimate uses the session's provider (model_table / context_window); it answers
    for a fake session (200, or a 400 that is not a server error)."""
    app.fake_session()
    st, out = app.get("/api/fork/estimate?id=%s&line=1" % S1)
    assert st in (200, 400), (st, out)
    if st == 200:
        assert set(out) >= {"inherits", "lean_start", "offer_lean", "summarizer"}, out


# ---------------------------------------------------------------- Acceptance 8: images


def test_a8_images_rejected_for_provider_without_images(app):
    """Acceptance 8, Rule 5: POST /api/new and POST /api/continue with `images` for a provider without `images`
    are 400s naming the provider and `images`; nothing is created; an empty `images` list is accepted."""
    app.fake_session()
    before = app.counts()
    files = sorted(os.listdir(app.env.fake_dir))
    st, out = app.new(question="look", images=[IMAGE])
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake" in e and "images" in e, e
    st, out = app.post("/api/continue", {"id": S1, "question": "look", "model": "fake-1", "perm": "edits",
                                         "images": [IMAGE]})
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake" in e and "images" in e, e
    assert app.counts() == before and sorted(os.listdir(app.env.fake_dir)) == files
    assert app.runs(S1) == []
    st, out = app.post("/api/continue", {"id": S1, "question": "no pictures", "model": "fake-1", "perm": "edits",
                                         "images": []})
    assert st == 200, (st, out)
    run = app.wait_run(S1, out["run_id"])
    assert run["status"] == "succeeded" and run["stdin_format"] is None
    assert text_of(app.wait_messages(S1, 6)["messages"][-1]) == "fake reply to: no pictures"


def test_a8_images_on_thread_ask_rejected(app):
    """Acceptance 8 on POST /api/thread/ask (a fake thread): 400 naming the provider and `images`."""
    app.fake_session()
    cut = app.session(S1)["messages"][1]
    st, out = app.post("/api/fork", {"session_id": S1, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "q", "model": "fake-1", "perm": "edits"})
    assert st == 200, (st, out)
    t = out["id"]
    app.wait_thread(t)
    n_runs = len(app.runs(t))
    st, out = app.post("/api/thread/ask", {"id": t, "question": "pic", "model": "fake-1", "perm": "edits",
                                           "images": [IMAGE]})
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake" in e and "images" in e, e
    assert len(app.runs(t)) == n_runs


# ---------------------------------------------------------------- Acceptance 9: terminal targets


def test_a9_terminal_targets_rejected_for_provider_without_interactive(app):
    """Acceptance 9, Rule 5: POST /api/thread/open (and the terminal launches of /api/new and /api/fork) for a
    provider without `interactive` are 400s naming the provider and `interactive`."""
    app.fake_session()
    for launch in ("terminal", "warp"):
        st, out = app.post("/api/thread/open", {"id": S1, "launch": launch})
        assert st == 400, (launch, st, out)
        e = err(out) or ""
        assert "fake" in e and "interactive" in e, e
    assert app.runs(S1) == []
    before = app.counts()
    st, out = app.new(question="in a terminal", launch="warp")
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake" in e and "interactive" in e, e
    cut = app.session(S1)["messages"][1]
    st, out = app.post("/api/fork", {"session_id": S1, "line": cut["line"], "uuid": cut["uuid"], "selection": "striped",
                                     "question": "q", "model": "fake-1", "perm": "edits", "launch": "terminal"})
    assert st == 400, (st, out)
    e = err(out) or ""
    assert "fake" in e and "interactive" in e, e
    assert app.counts()["run"] == before["run"]


# ---------------------------------------------------------------- Acceptance 10: Claude Code alongside


def test_a10_claude_code_sessions_unchanged_alongside(app):
    """Acceptance 10 (lite; the full existing suite is run separately): with the fake provider registered, the
    Claude Code fixture sessions list, fork and run as before, with provider = claude_code everywhere."""
    rows = {r["id"]: r for r in app.rows()}
    assert {A, B, C, D} <= set(rows)
    assert all(rows[s]["provider"] == "claude_code" for s in (A, B, C, D))
    assert app.session(A)["provider"] == "claude_code"
    assert all(n["provider"] == "claude_code" for n in app.tree(A)["nodes"])
    assert app.thread(C)["provider"] == "claude_code"
    st, out = app.post("/api/fork", {"path": app.env.path(A), "line": 6, "uuid": "b1", "selection": "quokka",
                                     "question": "What is the quokka?", "model": "haiku"})
    assert st == 200, (st, out)
    t = out["id"]
    th = app.wait_thread(t)
    assert th["provider"] == "claude_code" and text_of(th["messages"][-1]).startswith("FAKE REPLY to:")
    run = app.wait_run(t, out["run_id"])
    assert run["provider"] == "claude_code" and run["output_format"] == "stream-json"
    assert run["status"] == "succeeded" and "--resume" in run["argv"] and FAKECLI not in run["argv"]
    assert os.path.basename(run["argv"][0]) == "claude"
    assert run["reported_native_session_id"] == t
    db = app.db()
    try:
        assert db.execute("SELECT provider FROM session WHERE session_id = ?", (t,)).fetchone()[0] == "claude_code"
        assert db.execute("SELECT provider FROM run WHERE run_id = ?", (out["run_id"],)).fetchone()[0] == "claude_code"
        assert db.execute("SELECT provider FROM source_file WHERE path = ?", (app.env.path(A),)).fetchone()[0] == "claude_code"
    finally:
        db.close()
    st, out = app.post("/api/continue", {"id": A, "question": "still claude?"})
    assert st == 200, (st, out)
    assert app.wait_run(A, out["run_id"])["provider"] == "claude_code"


# ---------------------------------------------------------------- Acceptance 11: TranscriptWriter


def test_a11_writer_twice_on_a_grown_file_stores_each_message_once(fake_env, fconn, monkeypatch):
    """Acceptance 11 + Interface TranscriptWriter: used twice on the same grown file (replaying every line), each
    message is stored once; finish returns `ok` and the source_file row is `ok`."""
    from forks.providers.writer import TranscriptWriter
    cwd = fake_env.cwd
    p = fake_env.fpath(S1)
    first = write_transcript(p, cwd, [("user", "unique quuxwordone?"), ("assistant", "Yes, quuxwordone.")])

    def replay(lines, expected_n):
        w = TranscriptWriter(fconn, "fake", p, S1, cwd)
        for o in lines:
            w.message(o["id"], o["parent"], "human" if o["role"] == "user" else "assistant", o["text"], o["ts"])
        assert w.finish(size_bytes=os.path.getsize(p), lines=expected_n) == "ok"

    replay(first, 2)
    more = write_transcript(p, cwd, [("user", "and quuxwordtwo?"), ("assistant", "Also quuxwordtwo.")], start=3,
                            parent="m2")
    replay(first + more, 4)
    replay(first + more, 4)
    sf = fconn.execute("SELECT file_id, status, provider, kind, ingested_lines, size_bytes FROM source_file "
                       "WHERE path = ?", (p,)).fetchone()
    assert sf is not None and sf["status"] == "ok" and sf["provider"] == "fake" and sf["kind"] == "fake_transcript"
    assert sf["ingested_lines"] == 4 and sf["size_bytes"] == os.path.getsize(p)
    s = fconn.execute("SELECT provider, native_session_id, file_id FROM session WHERE session_id = ?", (S1,)).fetchone()
    assert tuple(s) == ("fake", S1, sf["file_id"])
    app = start(fake_env, monkeypatch)
    try:
        s = app.session(S1)
        assert [text_of(m) for m in s["messages"]] == ["unique quuxwordone?", "Yes, quuxwordone.", "and quuxwordtwo?",
                                                       "Also quuxwordtwo."]
        assert app.session_row(S1)["messageCount"] == 4
        for word in ("quuxwordone", "quuxwordtwo"):
            st, hits = app.get("/api/search?q=" + word)
            assert st == 200 and len(hits) == 2 and {h["session_id"] for h in hits} == {S1}, (word, hits)
            assert {h["kind"] for h in hits} == {"prompt", "reply"}
    finally:
        app.close()


# ---------------------------------------------------------------- Rules 6 and 7, CLI ingest


def test_r6_session_ids_are_the_apps(app):
    """Rule 6: every session has a 36-character UUID session_id (forks.ids.is_session_id, a core function);
    native_session_id is the provider's own."""
    from forks.ids import is_session_id
    assert is_session_id(A) and is_session_id(S1)
    assert not is_session_id("nope") and not is_session_id(A + "x") and not is_session_id("")
    st, out = app.new(question="ids")
    assert st == 200, (st, out)
    assert len(out["id"]) == 36 and is_session_id(out["id"])
    app.wait_run(out["id"], out["run_id"])
    db = app.db()
    try:
        for sid, prov in db.execute("SELECT session_id, provider FROM session"):
            assert len(sid) == 36 and is_session_id(sid), (sid, prov)
        assert db.execute("SELECT native_session_id FROM session WHERE session_id = ?", (out["id"],)).fetchone()[0] \
            == out["id"]
    finally:
        db.close()
    st, out = app.get("/api/session?id=not-a-session-id")
    assert st in (400, 404), (st, out)


def test_r7_core_helpers_live_in_the_core():
    """Rule 7: forks.ids, forks.terminal, forks.prompts and forks.ingest.git expose the provider-neutral helpers."""
    from forks.ids import is_session_id
    from forks.terminal import sh_quote, launch_warp, launch_terminal
    from forks.prompts import build_prompt
    from forks.ingest.git import git_info, upsert_git_repo, check_directory
    assert callable(is_session_id) and callable(launch_warp) and callable(launch_terminal)
    assert callable(git_info) and callable(upsert_git_repo) and callable(check_directory)
    assert shlex.split(sh_quote("it's a b"))[0] == "it's a b"
    prompt = build_prompt("the passage", "my question", "assistant")
    assert isinstance(prompt, str) and "the passage" in prompt and "my question" in prompt


def test_cli_ingest_runs_every_provider(app):
    """Interface `python -m forks ingest`: runs full_scan of every registered provider, one entry per provider key;
    the fake session it ingests is then listed by the running server."""
    p = app.env.fpath(S1)
    write_transcript(p, app.env.cwd, TURNS)
    r = run_cli("ingest")
    assert r.returncode == 0, (r.stdout, r.stderr)
    out = json.loads(r.stdout)
    assert dicts_with_keys(out, ("claude_code", "fake")), out
    assert app.session_row(S1)["provider"] == "fake"
    assert len(app.session(S1)["messages"]) == 4
