import json
import os
import shutil

from conftest import A, B, C, D


def q(c, sql, *a):
    return c.execute(sql, a).fetchall()


def one(c, sql, *a):
    r = c.execute(sql, a).fetchone()
    return r[0] if r else None


def test_full_scan_counts(conn):
    from forks.providers.claude_code import ingest
    stats = ingest.full_scan(conn)
    assert stats["transcript_ingested"] == 4
    assert stats["subagent_ingested"] == 1
    assert one(conn, "SELECT count(*) FROM session") == 4
    assert one(conn, "SELECT count(*) FROM source_file WHERE status = 'error'") == 0
    assert one(conn, "SELECT count(*) FROM v_dangling_parent") == 0
    # line rows for every physical line; A has 14 lines
    assert one(conn, "SELECT ingested_lines FROM source_file WHERE path LIKE ?", f"%{A}.jsonl") == 14


def test_idempotent_rescan(conn):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    before = {t: one(conn, f"SELECT count(*) FROM {t}") for t in ("entry", "transcript_line", "content_block", "search_doc",
                                                                   "history_prompt", "instruction_file", "model_response")}
    stats = ingest.full_scan(conn)
    assert stats.get("transcript_unchanged") == 4 and "transcript_ingested" not in stats
    after = {t: one(conn, f"SELECT count(*) FROM {t}") for t in before}
    assert before == after


def test_streaming_partial_usage_last_line_wins(conn):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    r = conn.execute("""SELECT output_tokens, stop_reason, part_count, first_seq, last_seq FROM model_response
                        WHERE native_message_id = 'msg_1' AND session_id = ?""", (A,)).fetchone()
    assert tuple(r) == (827, "tool_use", 3, 2, 4)
    # Acceptance 15: total output tokens = sum of the last line per message.id in the file
    last = {}
    with open(conn.execute("SELECT f.path FROM session s JOIN source_file f ON f.file_id = s.file_id WHERE s.session_id = ?",
                           (A,)).fetchone()[0], "rb") as f:
        for line in f:
            o = json.loads(line)
            if o.get("type") == "assistant":
                last[o["message"]["id"]] = o["message"]["usage"]["output_tokens"]
    # the main transcript's responses (subagent responses also belong to the session, in their own files)
    total = one(conn, "SELECT sum(output_tokens) FROM model_response WHERE session_id = ? AND subagent_id IS NULL", A)
    assert total == sum(last.values()) == 827 + 50 + 30


def test_blocks_tools_roles_omissions(conn):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    roles = dict(q(conn, "SELECT native_id, role FROM entry WHERE session_id = ? AND thread_key = ''", A))
    assert roles["u1"] == "human" and roles["t1"] == "tool_result" and roles["a1"] == "assistant"
    assert roles["w1"] == "other"            # unknown type with an id still becomes an entry
    assert roles["at1"] == "context"
    assert one(conn, "SELECT omitted FROM entry WHERE session_id = ? AND native_id = 'at1'", A) == 1
    assert one(conn, "SELECT payload_json FROM entry WHERE session_id = ? AND native_id = 'at1'", A) is None
    assert one(conn, "SELECT omitted FROM entry WHERE session_id = ? AND native_id = 'a1'", A) == 1  # thinking signature
    assert "SIG" not in json.dumps([tuple(r) for r in q(conn, "SELECT * FROM content_block")])
    tc = conn.execute("SELECT * FROM v_tool_call WHERE session_id = ? AND call_id = 'toolu_1'", (A,)).fetchone()
    assert tc["tool_name"] == "Bash" and tc["result_text"] == "file.txt" and tc["interrupted"] == 0
    # nested tool_result content became a child block
    assert one(conn, "SELECT count(*) FROM content_block WHERE parent_block_id IS NOT NULL") >= 1
    # unknown line type auto-registered as raw and kept verbatim
    assert one(conn, "SELECT handling FROM line_type WHERE line_type = 'mystery-type'") == "raw"
    raw = one(conn, "SELECT raw FROM transcript_line WHERE line_type = 'mystery-type'")
    assert json.loads(raw)["foo"] == 1
    # modeled lines
    assert one(conn, "SELECT title FROM session_title WHERE session_id = ? AND source = 'ai'", A) == "Zebra protocol question"
    assert one(conn, "SELECT total_cost_usd FROM cost_snapshot WHERE session_id = ?", A) == 0.5
    assert one(conn, "SELECT key FROM cc_session_state WHERE session_id = ?", A) == "permission-mode"


def test_subagent_thread(conn):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    s = conn.execute("SELECT * FROM subagent WHERE session_id = ?", (A,)).fetchone()
    assert s["native_agent_id"] == "sub1" and s["agent_type"] == "Explore" and s["spawn_call_id"] == "toolu_1"
    rows = q(conn, "SELECT role, thread_key FROM entry WHERE subagent_id = ? ORDER BY seq", s["subagent_id"])
    assert [tuple(r) for r in rows] == [("subagent_prompt", "sub1"), ("assistant", "sub1")]
    # subagent entries are not part of the main transcript
    assert one(conn, "SELECT count(*) FROM v_message WHERE native_id IN ('s1', 's2')") == 0


def test_search_doc_cleaned(conn):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    body = one(conn, """SELECT d.body FROM search_doc d JOIN content_block b ON b.block_id = d.block_id
                        JOIN entry e ON e.entry_id = b.entry_id WHERE e.native_id = 'u1' AND e.session_id = ?""", A)
    assert "secret boilerplate" not in body and "zebra protocol" in body


def test_truncated_last_line_then_completed(conn, env):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    p = env.path(A)
    line = json.dumps({"type": "user", "uuid": "late1", "parentUuid": "c1", "timestamp": "2026-11-01T11:00:00.000Z",
                       "sessionId": A, "cwd": "/tmp/forks-fixture-proj", "message": {"role": "user", "content": "late words"}})
    with open(p, "ab") as f:
        f.write(line[:40].encode())
    assert ingest.ingest_session_file(conn, p) in ("appended", "unchanged")
    assert one(conn, "SELECT count(*) FROM entry WHERE native_id = 'late1'") == 0
    assert one(conn, "SELECT count(*) FROM source_file WHERE status = 'error'") == 0
    with open(p, "ab") as f:
        f.write(line[40:].encode() + b"\n")
        f.write(b'{"type":"brand-new-type","x":2}\n')
    assert ingest.ingest_session_file(conn, p) == "appended"
    assert one(conn, "SELECT count(*) FROM entry WHERE native_id = 'late1'") == 1
    assert one(conn, "SELECT handling FROM line_type WHERE line_type = 'brand-new-type'") == "raw"
    assert one(conn, "SELECT rewrite_count FROM source_file WHERE path = ?", p) == 0


def test_invalid_json_line_kept(conn, env):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    with open(env.path(A), "ab") as f:
        f.write(b"{not json\n")
    ingest.ingest_session_file(conn, env.path(A))
    r = conn.execute("SELECT parse_error, raw FROM transcript_line WHERE raw = '{not json'").fetchone()
    assert r["parse_error"].startswith("invalid JSON")


def test_duplicate_id_kept_as_line(conn, env):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    with open(env.path(A)) as f:
        first_entry = f.readlines()[1]
    with open(env.path(A), "a") as f:
        f.write(first_entry)
    assert ingest.ingest_session_file(conn, env.path(A)) == "appended"
    assert one(conn, "SELECT count(*) FROM transcript_line WHERE parse_error = 'duplicate id'") == 1
    assert one(conn, "SELECT count(*) FROM entry WHERE session_id = ? AND native_id = 'u1'", A) == 1


def test_rewritten_file_reingested(scanned, env):
    from forks import repo
    from forks.providers.claude_code import ingest
    c = scanned
    p = env.path(A)
    with open(p, "rb") as f:
        lines = f.read().split(b"\n")
    with open(p, "wb") as f:          # truncate below the threads' cut line (6)
        f.write(b"\n".join(lines[:3]) + b"\n")
    assert ingest.ingest_session_file(c, p) == "rewritten"
    assert one(c, "SELECT rewrite_count FROM source_file WHERE path = ?", p) == 1
    assert one(c, "SELECT count(*) FROM entry WHERE session_id = ? AND thread_key = ''", A) == 2
    h = repo.health(c)
    assert {a["session_id"] for a in h["orphan_anchors"]} == {A}
    assert {f["session_id"] for f in h["orphan_forks"]} >= {C, D}
    # app rows untouched, ingestion continues
    assert one(c, "SELECT count(*) FROM fork WHERE parent_session_id = ? AND created_by = 'app'", A) == 2
    with open(p, "ab") as f:
        f.write(json.dumps({"type": "user", "uuid": "n1", "parentUuid": "a1", "timestamp": "2026-11-02T00:00:00.000Z",
                            "sessionId": A, "message": {"role": "user", "content": "after rewrite"}}).encode() + b"\n")
    assert ingest.ingest_session_file(c, p) == "appended"
    assert one(c, "SELECT count(*) FROM entry WHERE native_id = 'n1'") == 1
    assert h["ok"]


def test_missing_file_is_archived(scanned, env):
    from forks import repo
    from forks.providers.claude_code import ingest
    os.remove(env.path(B))
    ingest.full_scan(scanned)
    assert one(scanned, "SELECT status FROM source_file WHERE path = ?", env.path(B)) == "missing"
    lst = {s["id"]: s for s in repo.list_sessions(scanned)}
    assert lst[B]["transcriptStatus"] == "missing"
    view = repo.session_view(scanned, B)
    assert any("aardvark" in b.get("text", "") for m in view["messages"] for b in m["blocks"])


def test_history_settings_memory(conn, env):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    assert one(conn, "SELECT count(*) FROM history_prompt") == 2
    assert one(conn, "SELECT content FROM history_paste") == "pasted"
    s = conn.execute("SELECT * FROM cc_settings_file WHERE scope = 'user'").fetchone()
    assert s["default_model"] == "haiku" and s["cleanup_period_days"] == 30
    assert "\"x\"" not in s["content_json"] and "<redacted>" in s["content_json"]
    rules = [tuple(r) for r in q(conn, "SELECT list, tool_name, specifier FROM cc_permission_rule ORDER BY list, position")]
    assert ("allow", "Bash", "ls *") in rules and ("deny", "WebFetch", None) in rules
    parsers = dict(q(conn, """SELECT f.path, i.frontmatter_parser FROM instruction_file i JOIN source_file f USING (file_id)"""))
    assert any(p.endswith("note.md") and v == "lenient" for p, v in parsers.items())
    assert one(conn, "SELECT memory_type FROM instruction_file WHERE name = 'note'") == "project"
    assert one(conn, "SELECT count(*) FROM instruction_file WHERE kind = 'user_instructions'") == 1
    assert one(conn, "SELECT resolution FROM cc_project WHERE encoded_name = ?", env.enc) == "sessions_index"


def test_two_ingesters_concurrently(env):
    """Design §7.4: two processes on an empty database; both exit 0, counts equal a single run."""
    import subprocess
    import sys
    from conftest import REPO
    cmd = [sys.executable, "-m", "forks", "ingest"]
    ps = [subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    outs = [p.communicate(timeout=120) for p in ps]
    assert [p.returncode for p in ps] == [0, 0], outs
    from forks import db, repo
    c = db.connect()
    assert one(c, "SELECT count(*) - count(DISTINCT session_id || thread_key || native_id) FROM entry") == 0
    assert one(c, "SELECT count(*) FROM entry WHERE session_id = ?", A) == 12  # 10 main + 2 subagent
    assert one(c, "SELECT count(*) FROM fork WHERE created_by = 'app'") == 2  # legacy import ran exactly once
    h = repo.health(c)
    assert h["fts"] == {"search_fts": "ok", "history_fts": "ok"}


def test_rewrite_detected_by_head_hash(conn, env):
    from forks.providers.claude_code import ingest
    ingest.full_scan(conn)
    p = env.path(D)
    with open(p, "rb") as f:
        data = f.read()
    shutil.copy(p, p + ".bak")
    with open(p, "wb") as f:   # same size, different first bytes
        f.write(data.replace(b'"permission-mode"', b'"permission-MODE"', 1))
    assert ingest.ingest_session_file(conn, p) == "rewritten"
