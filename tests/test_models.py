"""Claude Code's model table (forks/providers/claude_code/models.py): the context window per model."""
import os

from forks.providers.claude_code import models

# Two entries in the shape of the binary (minified JS), with other objects around them.
BLOB = (b'junk{id:"claude-test-1",family:"test",display_name:"Test 1",provider_ids:{first_party:"claude-test-1"},'
        b'context:{window:200000,maximum_window:1e6,supports_1m_suffix:!0},max_output_tokens:{default:32000}},'
        b'{id:"claude-test-2",family:"test",display_name:"Test 2",context:{window:1e6,native_1m:!0},x:{}}'
        b'more junk VERSION:"9.9.9" end')


def test_parse_finds_entries_and_version():
    version, m = models.parse(BLOB)
    assert version == "9.9.9"
    assert m == {"claude-test-1": {"window": 200000, "maximum_window": 1000000, "supports_1m_suffix": True},
                 "claude-test-2": {"window": 1000000, "native_1m": True}}
    assert models.parse(b"#!/bin/sh\necho nothing\n") == (None, {})


def test_window_for_names():
    m = models.SNAPSHOT
    assert models.window_for("claude-fable-5-1", m) == 1_000_000
    assert models.window_for("claude-opus-4-5", m) == 200_000
    assert models.window_for("claude-opus-4-5-20251101", m) == 200_000         # dated snapshot name
    assert models.window_for("claude-opus-4-5[1m]", m) == 1_000_000             # the suffix asks for 1M
    assert models.window_for("claude-opus-4-6[1m]", m) == 1_000_000
    assert models.window_for("claude-sonnet-4-5", m) == 200_000
    assert models.window_for("claude-nonesuch-9", m) is None
    assert models.window_for("", m) is None and models.window_for(None, m) is None
    assert models.entry_for("claude-opus-5-5-20260101", m)[0] == "claude-opus-5-5"   # longest id wins over claude-opus-5


def test_table_reads_the_binary_once_and_falls_back(conn, tmp_path, monkeypatch):
    from forks import db
    models.reset()
    # tests/bin/claude is a shell script: no table, so the snapshot
    t = models.table(conn)
    assert t["source"] == "snapshot" and t["version"] == models.SNAPSHOT_VERSION and db.get_setting(conn, models.SETTING_KEY) is None
    # a binary with a table is read, kept in app_setting, and not read again while unchanged
    exe = tmp_path / "fake-claude-binary"
    exe.write_bytes(BLOB * 1)
    models.reset()
    monkeypatch.setattr(models, "MIN_MODELS", 2)
    t = models.table(conn, str(exe))
    assert t["source"] == "claude" and t["version"] == "9.9.9" and set(t["models"]) == {"claude-test-1", "claude-test-2"}
    stored = db.get_setting(conn, models.SETTING_KEY)
    assert stored["path"] == os.path.realpath(str(exe)) and stored["models"] == t["models"]
    calls = []
    monkeypatch.setattr(models, "read_installed", lambda p: calls.append(p))
    models.reset()
    assert models.table(conn, str(exe))["version"] == "9.9.9" and calls == []     # served from the setting
    # the binary changed (new version): read again
    monkeypatch.undo()
    monkeypatch.setattr(models, "MIN_MODELS", 2)
    exe.write_bytes(BLOB.replace(b'VERSION:"9.9.9"', b'VERSION:"9.9.10"'))
    os.utime(exe, ns=(1, 1))
    models.reset()
    assert models.table(conn, str(exe))["version"] == "9.9.10"
    # unreadable binary: the snapshot again, the last good table left in the setting
    models.reset()
    assert models.table(conn, str(tmp_path / "missing"))["source"] == "snapshot"
    assert db.get_setting(conn, models.SETTING_KEY)["version"] == "9.9.10"


def test_installed_claude_table_if_present():
    """On a machine with Claude Code installed, the real binary parses to a plausible table."""
    import glob
    candidates = glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/claude")) + [
        os.path.expanduser("~/.claude/local/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    real = next((c for c in candidates if os.path.isfile(c) and os.path.getsize(os.path.realpath(c)) > 50_000_000), None)
    if real is None:
        return   # not installed here (CI): nothing to check
    t = models.read_installed(real)
    assert t and t["version"] and len(t["models"]) >= models.MIN_MODELS
    assert all(isinstance(e["window"], int) and e["window"] >= 100_000 for e in t["models"].values())
