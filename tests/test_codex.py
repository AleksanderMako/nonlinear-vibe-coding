import json
import os
from pathlib import Path

import pytest

from forks import actions, db, repo
from forks.ingest.scheduler import full_scan
from forks.providers.codex import PROVIDER, app_id

THREAD = "12345678-1234-4123-a123-123456789abc"
STAMP = "2026-12-11T12:00:00.000Z"


def record(kind, **payload):
    return json.dumps({"timestamp": STAMP, "type": kind, "payload": payload}) + "\n"


def item(role, text, item_id):
    return record("event_msg", type="item_completed", turn_id="turn1", item={
        "type": role, "id": item_id, "content": [{"type": "text", "text": text}]})


def message(role, text):
    return record("response_item", type="message", role=role,
                  content=[{"type": "input_text" if role == "user" else "output_text", "text": text}])


def rollout(env, mode):
    path = Path(os.environ["CLAUDE_FORKS_CODEX_DIR"]) / "sessions/2026/12/11" / f"rollout-2026-12-11T12-00-00-{THREAD}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(record("session_meta", id=THREAD, cwd=env.cwd, history_mode=mode))
    return path


def test_open_and_refresh_rollout(env, conn):
    from server import _session_id_from
    path = rollout(env, "paginated")
    with path.open("a") as out:
        out.write(message("user", "<environment_context>internal</environment_context>"))
        out.write(item("UserMessage", "Why narwhals?", "u1") + message("user", "Why narwhals?"))
        out.write(item("AgentMessage", "Narwhals have tusks", "a1") + message("assistant", "Narwhals have tusks"))

    # The first request can arrive before the first full sweep.
    sid = _session_id_from(conn, {"path": [str(path)]})
    assert sid == app_id(THREAD) == _session_id_from(conn, {"id": [app_id(THREAD)]})
    assert [s["provider"] for s in repo.list_sessions(conn)] == ["codex"]
    hits = repo.search(conn, "narwhals")
    assert len(hits) == 2 and all(h["session_id"] == sid and h["provider"] == "codex" for h in hits)
    assert repo.search(conn, "internal") == []
    partial = item("AgentMessage", "freshwater", "a2")
    with path.open("a") as out:
        out.write(partial[:-1])
    PROVIDER.tail_sessions(conn, [sid])
    assert repo.search(conn, "freshwater") == []
    with path.open("a") as out:
        out.write("\n")
    full_scan(conn)
    assert len(repo.search(conn, "freshwater")) == 1
    assert PROVIDER.full_scan(conn)["unchanged"] == 1
    assert [m["role"] for m in repo.session_view(conn, sid)["messages"]] == ["user", "assistant", "assistant"]
    assert repo.tree(conn, sid)["root_id"] == sid
    with pytest.raises(actions.BadRequest, match="headless"):
        actions.ask(conn, None, {"path": str(path), "question": "hello"}, "continue")
    with pytest.raises(actions.BadRequest, match="prefix_fork"):
        actions.fork(conn, None, {"path": str(path), "line": 2, "question": "hello"})
    assert db.one(conn, "SELECT count(*) FROM run") == 0


def test_legacy_rewrite_and_archive(env, conn):
    path = rollout(env, "legacy")
    initial = path.read_text() + record("turn_context", turn_id="turn2") + message("user", "borealis")
    path.write_text(initial + message("assistant", "stale") +
                    record("event_msg", type="agent_message", message="stale"))
    PROVIDER.full_scan(conn)
    assert len(repo.search(conn, "stale")) == 1
    path.write_text(initial + message("assistant", "aurora") +
                    record("response_item", type="function_call", call_id="c", name="shell", arguments='{"cmd":"pwd"}') +
                    record("response_item", type="function_call_output", call_id="c", output="toolword"))
    PROVIDER.full_scan(conn)
    hits = repo.search(conn, "aurora")
    assert len(hits) == 1 and repo.search(conn, "stale") == []
    assert repo.search(conn, "toolword") == []
    db.set_setting(conn, "index_tool_output", True)
    assert PROVIDER.maintain_search_docs(conn)["tool_output_added"] == 1
    assert repo.search(conn, "toolword")[0]["kind"] == "tool_output"
    db.set_setting(conn, "index_tool_output", False)
    assert PROVIDER.maintain_search_docs(conn)["tool_output_removed"] == 1
    assert db.one(conn, "SELECT turn_id FROM entry WHERE native_id = ?", hits[0]["uuid"]) == "turn2"
    assert [m["blocks"][0]["type"] for m in repo.session_view(conn, app_id(THREAD))["messages"]] == [
        "text", "text", "tool_use", "tool_result"]
    archived = Path(os.environ["CLAUDE_FORKS_CODEX_DIR"]) / "archived_sessions" / path.name
    archived.parent.mkdir()
    path.rename(archived)
    PROVIDER.full_scan(conn)
    assert repo.search(conn, "aurora") == hits
    assert actions.session_from_path(conn, str(archived)) == app_id(THREAD)
    archived.unlink()
    PROVIDER.full_scan(conn)
    assert repo.search(conn, "aurora") == hits
    assert repo.session_view(conn, app_id(THREAD))["transcriptStatus"] == "missing"


def test_http_open_non_uuid_filename(env, conn):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from urllib.parse import urlencode

    from server import Handler

    path = rollout(env, "legacy")
    with path.open("a") as out:
        out.write(message("user", "Trace the narwhal") + message("assistant", "Found the tusk"))
    path = path.rename(path.with_name("rollout-imported.jsonl"))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever)
        worker.start()
        try:
            def get(endpoint, **params):
                url = f"http://127.0.0.1:{httpd.server_port}/api/{endpoint}?" + urlencode(params)
                with urllib.request.urlopen(url, timeout=5) as response:
                    return json.load(response)

            cold = get("session", id=app_id(THREAD))
            hit, = get("search", q="tusk")
            assert cold["id"] == hit["session_id"] == app_id(THREAD)
            assert get("session", path=path)["messages"] == cold["messages"]
            assert get("sessions")[0]["capabilities"] == []
        finally:
            httpd.shutdown()
            worker.join()
