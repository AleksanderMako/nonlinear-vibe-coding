"""Headless runs and permissions: --add-dir from the session's history; denials surfaced in the run state."""
import json
import os
import time

from conftest import A, C, D, wait_runs
from test_last_interacted import append_line


def append_bash(path, sid, uuid, ts, command, parent=None):
    with open(path, "a") as f:
        f.write(json.dumps({"type": "assistant", "uuid": uuid, "parentUuid": parent, "timestamp": ts, "sessionId": sid,
                            "message": {"role": "assistant", "model": "claude-fake-1",
                                        "content": [{"type": "tool_use", "id": "toolu_" + uuid, "name": "Bash",
                                                     "input": {"command": command}}]}}) + "\n")


def append_tool_result(path, sid, uuid, ts, text, parent=None):
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "uuid": uuid, "parentUuid": parent, "timestamp": ts, "sessionId": sid,
                            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_x",
                                                                     "content": text, "is_error": True}]}}) + "\n")


def test_session_dirs_from_history(scanned, env, tmp_path):
    """Directories the session worked in (entry cwd, `cd` targets of its Bash commands) and nothing else."""
    from forks import actions
    from forks.providers.claude_code import ingest
    other = tmp_path / "other-repo"; other.mkdir()
    nested = tmp_path / "deep" / "inside"; nested.mkdir(parents=True)
    gone = tmp_path / "removed"            # does not exist: skipped
    assert actions.session_dirs(scanned, A, env.cwd) == []
    append_bash(env.path(A), A, "b-1", "2026-11-02T10:00:00.000Z", f"cd {other} && ls", parent="c1")
    append_bash(env.path(A), A, "b-2", "2026-11-02T10:00:01.000Z", f"ls; cd '{nested}'; pwd", parent="b-1")
    append_bash(env.path(A), A, "b-3", "2026-11-02T10:00:02.000Z", f"cd {gone} && ls", parent="b-2")
    append_bash(env.path(A), A, "b-4", "2026-11-02T10:00:03.000Z", f"cd {other}/.. && cd relative/dir && cd {env.cwd}", parent="b-3")
    append_bash(env.path(A), A, "b-5", "2026-11-02T10:00:04.000Z", "cd / && cd ~ && echo home", parent="b-4")
    ingest.full_scan(scanned)
    dirs = actions.session_dirs(scanned, A, env.cwd)
    assert dirs == [os.path.realpath(str(other)), os.path.realpath(str(nested)), os.path.realpath(str(tmp_path))]
    assert os.path.realpath(env.cwd) not in dirs and "/" not in dirs and os.path.expanduser("~") not in dirs


def test_run_argv_has_add_dirs(svc, scanned, env, tmp_path):
    from forks import actions
    from forks.providers.claude_code import ingest
    other = tmp_path / "proj2"; other.mkdir()
    append_bash(env.path(D), D, "b-d", "2026-11-02T10:00:00.000Z", f"cd {other} && make", parent="r-4444")
    ingest.full_scan(scanned)
    actions.ask(scanned, svc.runs, {"id": D, "question": "go on"}, "thread_follow_up")
    wait_runs(svc)
    argv = json.loads(scanned.execute("SELECT argv_json FROM run WHERE session_id = ? ORDER BY run_id DESC", (D,)).fetchone()[0])
    assert argv[argv.index("--add-dir") + 1] == os.path.realpath(str(other))
    assert argv[-2:] == ["--", "go on"]
    # a fork of C passes C's directories (the copy is not ingested yet when the run starts)
    append_bash(env.path(C), C, "b-c", "2026-11-02T10:00:00.000Z", f"cd {other} && make", parent="r-3333")
    ingest.full_scan(scanned)
    fid = actions.fork(scanned, svc.runs, {"path": env.path(C), "line": 8, "uuid": "r-3333", "selection": "x",
                                           "question": "why?", "model": "haiku"})["id"]
    wait_runs(svc)
    argv = json.loads(scanned.execute("SELECT argv_json FROM run WHERE session_id = ?", (fid,)).fetchone()[0])
    assert argv[argv.index("--add-dir") + 1] == os.path.realpath(str(other))


def test_denials_in_run_state(svc, scanned, env):
    """Tool results of the latest run that are permission denials are counted; earlier ones are not."""
    from forks import actions, repo
    from forks.providers.claude_code import ingest
    before = repo.session_view(scanned, D)
    assert before["deniedCount"] == 0 and before["deniedSample"] is None
    # a denial before any app run does not count
    append_tool_result(env.path(D), D, "tr-0", "2026-11-02T09:00:00.000Z",
                       "wc in '/x' was blocked. For security, Claude Code may only count lines in allowed directories.")
    ingest.full_scan(scanned)
    assert repo.session_view(scanned, D)["deniedCount"] == 0
    actions.ask(scanned, svc.runs, {"id": D, "question": "check the logs"}, "thread_follow_up")
    wait_runs(svc)
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 2))  # clearly after the run started
    append_tool_result(env.path(D), D, "tr-1", now, "This Bash command contains multiple operations. The following part requires approval: cd ~/x && pgrep -fl y")
    append_tool_result(env.path(D), D, "tr-2", now, "Claude requested permissions to read from /x/y.log, but you haven't granted it yet.")
    append_tool_result(env.path(D), D, "tr-3", now, "ordinary output, 3 files")
    ingest.full_scan(scanned)
    v = repo.session_view(scanned, D)
    assert v["deniedCount"] == 2 and v["deniedSample"].startswith("This Bash command contains multiple operations")
    t = repo.thread_view(scanned, D)
    assert t["deniedCount"] == 2 and t["deniedSample"] == v["deniedSample"]
    assert repo.session_view(scanned, A)["deniedCount"] == 0   # the parent is untouched
