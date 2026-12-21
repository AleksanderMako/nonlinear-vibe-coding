import os
import re
import shutil
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
FIX = os.path.join(REPO, "tests", "fixtures")
A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
D = "44444444-4444-4444-8444-444444444444"
E = "55555555-5555-4555-8555-555555555555"
ENC = "-tmp-forks-fixture-proj"
FIXTURE_CWD = "/tmp/forks-fixture-proj"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A private app home, a copy of the fixture ~/.claude and of the legacy files, and the fake claude on PATH."""
    home = tmp_path / "home"
    claude = tmp_path / "claude"
    legacy = tmp_path / "legacy"
    shutil.copytree(os.path.join(FIX, "claude"), claude)
    shutil.copytree(os.path.join(FIX, "legacy"), legacy)
    # Relocate the fixture project (/tmp/forks-fixture-proj) into a real directory, so runs can use it as cwd.
    work = tmp_path / "proj"
    work.mkdir()
    real = os.path.realpath(work)
    enc = re.sub(r"[^A-Za-z0-9]", "-", real)
    for root, _, names in os.walk(tmp_path):
        for n in names:
            fp = os.path.join(root, n)
            with open(fp, "rb") as f:
                data = f.read()
            if FIXTURE_CWD.encode() in data:
                with open(fp, "wb") as f:
                    f.write(data.replace(FIXTURE_CWD.encode(), real.encode()).replace(ENC.encode(), enc.encode()))
    os.rename(claude / "projects" / ENC, claude / "projects" / enc)
    monkeypatch.setenv("CLAUDE_FORKS_CODEX_DIR", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_FORKS_HOME", str(home))
    monkeypatch.delenv("CLAUDE_FORKS_DB", raising=False)
    monkeypatch.setenv("CLAUDE_FORKS_CLAUDE_DIR", str(claude))
    monkeypatch.setenv("CLAUDE_FORKS_LEGACY_DIR", str(legacy))
    monkeypatch.setenv("PATH", os.path.join(REPO, "tests", "bin") + os.pathsep + os.environ["PATH"])
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_EXIT", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_COST", raising=False)
    monkeypatch.delenv("FAKE_SUMMARY_WORDS", raising=False)
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    from forks.providers.claude_code import models as cc_models
    cc_models.reset()   # the model-table cache is per process; every env starts afresh

    class Env:
        pass
    e = Env()
    e.home, e.claude, e.legacy, e.tmp = home, claude, legacy, tmp_path
    e.cwd, e.enc = real, enc
    e.proj = claude / "projects" / enc
    e.path = lambda sid: str(e.proj / (sid + ".jsonl"))
    return e


@pytest.fixture
def conn(env):
    from forks import db, service
    service.prepare_database()
    c = db.connect()
    yield c
    c.close()


@pytest.fixture
def scanned(conn):
    """Database after a full scan and the legacy import, like a first app start."""
    from forks import detect, legacy
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    legacy.import_legacy(conn)
    detect.detect_forks(conn)
    return conn


@pytest.fixture
def svc(env):
    from forks.service import Service
    s = Service("pytest").start(threads=False)
    yield s
    wait_runs(s)
    s.stop()


def wait_runs(s, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        with s.runs.lock:
            if not s.runs.watchers:
                return
        time.sleep(0.05)
    raise AssertionError("runs did not finish")
