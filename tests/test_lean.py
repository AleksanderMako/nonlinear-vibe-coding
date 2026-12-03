"""Lean forks (docs/features/lean-fork.md): the rule, the rendering, the writer, the fork flow through the
registered summariser (the fake claude answers the summariser call), and the scanner's skip."""
import glob
import json
import os

import pytest
from conftest import A, wait_runs

from forks import db, summarize

NEW = "99999999-9999-4999-8999-999999999999"


def inflate(conn, seq=6, tokens=400_000):
    """Make fixture A's reply at `seq` look like it read `tokens` tokens from cache (a big parent)."""
    with db.write(conn):
        conn.execute("UPDATE model_response SET cache_read_tokens = ? WHERE session_id = ? AND last_seq = ?", (tokens, A, seq))


def test_decide_rule():
    d = summarize.decide
    assert d(None, 17_000, 5_000)["offer_lean"] is False
    assert d(22_000, 17_000, 5_000) == {"lean_start": 22_000, "offer_lean": False, "default_lean": False}
    assert d(44_000, 17_000, 5_000) == {"lean_start": 22_000, "offer_lean": True, "default_lean": False}
    assert d(110_000, 17_000, 5_000) == {"lean_start": 22_000, "offer_lean": True, "default_lean": True}
    assert d(422_000, 17_000, 5_000)["default_lean"] is True


def test_estimate_on_fixture(scanned):
    e = summarize.estimate(scanned, A, 6)
    assert e["inherits"] == 1110 and e["first_reply_context"] == 1110 and e["summary_allowance"] == summarize.SUMMARY_DEFAULT
    assert e["floor"] == 1110 - summarize.first_prompt_tokens(scanned, A) == 1089   # less the first prompt (~85 chars)
    assert e["lean_start"] == 6089 and e["offer_lean"] is False and e["parent_compactions"] == 0
    assert e["summarizer"] == "cc_headless_v1" and e["summary_model"] == "sonnet"
    inflate(scanned)
    e = summarize.estimate(scanned, A, 6)
    assert e["inherits"] == 400_110 and e["floor"] == 1089 and e["offer_lean"] and e["default_lean"]
    db.set_setting(scanned, "lean_summary_model", "haiku")
    assert summarize.estimate(scanned, A, 6)["summary_model"] == "haiku"
    db.set_setting(scanned, "lean_summarizer", "nonesuch")      # unknown key: the default serves
    assert summarize.summarizer(scanned).key == "cc_headless_v1"


def test_render_prefix(scanned):
    p = summarize.render_prefix(scanned, A, 6)
    assert p.session_id == A and p.cut_seq == 6 and p.tokens_at_cut == 1110 and p.chars == len(p.text)
    assert "## USER" in p.text and "what is the zebra protocol?" in p.text and "striped" in p.text
    assert "(tool call) Bash" in p.text and "## TOOL RESULT" in p.text and "quokka" in p.text
    assert "secret boilerplate" not in p.text             # <system-reminder> stripped
    assert "llamas" not in p.text                        # after the cut
    assert summarize._cut_text("x" * 5000).count("characters omitted") == 1
    assert summarize._cut_text("short") == "short"


def test_write_lean(env, tmp_path, monkeypatch):
    from forks.providers.claude_code import fork as cc_fork
    out = cc_fork.write_lean(env.path(A), 6, NEW, "SUMMARY TEXT", 400_110, dest_dir=str(tmp_path))
    lines = [json.loads(l) for l in open(out["path"], "rb").read().split(b"\n") if l.strip()]
    b, s, tail = lines[0], lines[1], lines[2:]
    assert b["type"] == "system" and b["subtype"] == "compact_boundary" and b["parentUuid"] is None
    assert b["compactMetadata"] == {"trigger": "manual", "preTokens": 400_110} and b["logicalParentUuid"] == "b1"
    assert s["type"] == "user" and s["isCompactSummary"] and s["parentUuid"] == b["uuid"]
    assert s["message"]["content"].startswith(cc_fork.LEAN_PREAMBLE) and "SUMMARY TEXT" in s["message"]["content"]
    assert s["cwd"] == env.cwd and s["version"] == "2.1.326" and s["sessionId"] == NEW
    # the tail: the exchange from the last prompt (line 1) to the cut (line 6), trimmed to fit cut + 1 lines
    assert [t["uuid"] for t in tail] == ["a1", "a2", "a3", "t1", "b1"] and out["inherited_until_seq"] == 7
    assert out["tail_lines"] == 5 and out["tail_start"] == 2 and out["dropped_call_ids"] == []
    assert tail[0]["parentUuid"] == s["uuid"] and [t["parentUuid"] for t in tail[1:]] == ["a1", "a2", "a3", "t1"]
    assert all(t["sessionId"] == NEW for t in tail) and all(t["uuid"] for t in lines)
    assert "tool_use" in json.dumps(tail[2]["message"]["content"])        # a3's tool call keeps its result (t1)
    # a cut on a line with an unanswered tool call drops the call, like copy_prefix
    out2 = cc_fork.write_lean(env.path(A), 4, NEW[:-1] + "8", "S", 100, dest_dir=str(tmp_path))
    last = [json.loads(l) for l in open(out2["path"], "rb").read().split(b"\n") if l.strip()][-1]
    assert last["uuid"] == "a3" and out2["dropped_call_ids"] and "tool_use" not in json.dumps(last["message"]["content"])
    # a long tail keeps only the prompt and the cut line
    monkeypatch.setattr(cc_fork, "TAIL_MAX_BYTES", 10)
    out3 = cc_fork.write_lean(env.path(A), 6, NEW[:-1] + "7", "S", 100, dest_dir=str(tmp_path))
    tail3 = [json.loads(l) for l in open(out3["path"], "rb").read().split(b"\n") if l.strip()][2:]
    assert [t["uuid"] for t in tail3] == ["u1", "b1"] and tail3[1]["parentUuid"] == "u1"
    with pytest.raises(ValueError):
        cc_fork.write_lean(env.path(A), 0, NEW[:-1] + "6", "S", 100, dest_dir=str(tmp_path))
    with pytest.raises(FileExistsError):
        cc_fork.write_lean(env.path(A), 6, NEW, "S", 100, dest_dir=str(tmp_path))


def test_summariser_input_and_argv():
    from forks.providers.claude_code import summarizer as cc
    p = summarize.Prefix(session_id=A, cut_seq=6, text="CONVO", chars=5, messages=1, tokens_at_cut=100)
    txt = cc.build_input(p, summarize.Focus(selection="the passage", question="why?", role="assistant", hint="keep X"))
    assert txt.startswith("Summarise the conversation below") and "<conversation>\nCONVO\n</conversation>" in txt
    assert '<branch_passage role="assistant">' in txt and txt.endswith("Now write the summary, with the eight numbered sections.")
    assert "<question>\nwhy?\n</question>" in txt and "<keep_in_detail>\nkeep X\n</keep_in_detail>" in txt
    assert "<keep_in_detail>" not in cc.build_input(p, summarize.Focus(selection="s", question="q"))
    argv = cc.build_argv("sid", "sonnet", executable="claude")
    assert argv[:4] == ["claude", "-p", "--session-id", "sid"] and "--bare" not in argv and "--disable-slash-commands" in argv
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--max-turns") + 1] == "1"
    assert argv[argv.index("--system-prompt") + 1] == cc.SYSTEM_PROMPT and argv[-2:] == ["--model", "sonnet"]
    assert "--input-format" in argv and "--" not in argv       # the conversation goes on stdin


def test_lean_fork_end_to_end(svc, scanned, env):
    from forks import actions, repo
    inflate(scanned)
    res = actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "quokka", "offset": 17,
                                           "question": "Why quokka?", "model": "haiku", "perm": "edits",
                                           "lean": True, "focus": "keep the zebra protocol"})
    fid = res["id"]
    assert res["launched"] == "inline" and res["lean"]["pre_tokens"] == 400_110 and res["lean"]["predicted_tokens"] == 6089
    assert res["lean"]["summarizer"] == "cc_headless_v1" and res["lean"]["cost_usd"] == 0.0012 and res["lean"]["tail_lines"] == 5
    wait_runs(svc)
    # the transcript: boundary, summary, tail, then the fake's prompt and reply
    lines = [json.loads(l) for l in open(res["path"], "rb").read().split(b"\n") if l.strip()]
    assert lines[0]["subtype"] == "compact_boundary" and lines[1]["isCompactSummary"]
    assert lines[1]["message"]["content"].count("FAKE SUMMARY (") == 1 and "8. Section 8" in lines[1]["message"]["content"]
    assert [l["type"] for l in lines[-2:]] == ["user", "assistant"] and "quokka" in lines[-2]["message"]["content"]
    # rows
    f = scanned.execute("SELECT * FROM fork WHERE session_id = ?", (fid,)).fetchone()
    assert f["inherited_until_seq"] == 7 and f["cut_native_id"] == "b1" and f["created_by"] == "app"
    ls = scanned.execute("SELECT * FROM lean_summary").fetchall()
    assert len(ls) == 1 and ls[0]["status"] == "done" and ls[0]["session_id"] == fid and ls[0]["parent_session_id"] == A
    assert ls[0]["summarizer"] == "cc_headless_v1" and ls[0]["model"] == "sonnet" and ls[0]["focus"] == "keep the zebra protocol"
    assert ls[0]["pre_tokens"] == 400_110 and ls[0]["predicted_tokens"] == 6089 and ls[0]["cost_usd"] == 0.0012
    assert ls[0]["summary"].startswith("1. Section 1\nFAKE SUMMARY") and ls[0]["rendered_chars"] > 100 and ls[0]["ended_at"]
    # the summariser's own session left nothing behind
    assert glob.glob(str(env.claude / "projects" / "*" / (ls[0]["native_session_id"] + ".jsonl"))) == []
    assert os.path.isdir(env.home / "lean") and os.path.exists(env.home / "runs" / ("lean-" + ls[0]["native_session_id"] + ".out"))
    r = scanned.execute("SELECT * FROM run WHERE session_id = ?", (fid,)).fetchone()
    assert r["status"] == "succeeded" and r["result_cost_usd"] == 0.0012
    # what the app shows
    t = repo.thread_view(scanned, fid)           # the thread panel: the fork's own messages
    assert [(m["role"], m["inherited"]) for m in t["messages"]] == [("user", False), ("assistant", False)]
    full_view = repo.session_view(scanned, fid)   # the main screen: the summary and the tail, inherited
    roles = [(m["role"], m["inherited"]) for m in full_view["messages"]]
    assert roles[0] == ("summary", True) and roles[-2:] == [("user", False), ("assistant", False)]
    assert sum(1 for r in roles if r[1]) == 6     # summary + a1 (thinking) + a2 + a3 + t1 + b1
    assert t["fork"]["lean"] == {"pre_tokens": 400_110, "predicted_tokens": 6089, "model": "sonnet",
                                 "summarizer": "cc_headless_v1", "cost_usd": 0.0012}
    assert t["usage"]["compactions"] == 1 and t["usage"]["responses"] == 1
    sess = {s["id"]: s for s in repo.list_sessions(scanned)}
    assert sess[fid]["fork"]["lean"]["pre_tokens"] == 400_110 and sess[A]["fork"] is None or sess[A]["fork"].get("lean") is None
    node = {n["id"]: n for n in repo.tree(scanned, A)["nodes"]}[fid]
    assert node["lean"]["pre_tokens"] == 400_110 and node["parent_id"] == A
    # a full fork of the same cut is untouched by all this
    full = actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "q", "question": "again?"})
    wait_runs(svc)
    assert scanned.execute("SELECT count(*) FROM lean_summary WHERE session_id = ?", (full["id"],)).fetchone()[0] == 0
    assert repo.fork_info(scanned, full["id"])["lean"] is None and "lean" not in full


def test_validate_summary():
    good = "\n".join(f"{n}. Heading\n" + "word " * 20 for n in range(1, 9))
    summarize.validate(good)
    with pytest.raises(summarize.SummarizeError, match="did not return a summary"):
        summarize.validate("LEAN-OK")
    with pytest.raises(summarize.SummarizeError, match="0 of 8 sections"):
        summarize.validate("word " * 200)
    with pytest.raises(summarize.SummarizeError, match="words"):
        summarize.validate("1. a\n2. b\n3. c\n4. d short")


def test_lean_answer_instead_of_summary_is_refused(svc, scanned, env, monkeypatch):
    from forks import actions
    inflate(scanned)
    monkeypatch.setenv("FAKE_SUMMARY_WORDS", "3")
    with pytest.raises(actions.BadRequest, match="did not return a summary"):
        actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "q", "question": "q?", "lean": True})
    ls = scanned.execute("SELECT status, error FROM lean_summary").fetchone()
    assert ls["status"] == "failed" and "did not return a summary" in ls["error"]


def test_lean_refused_when_small(svc, scanned, env):
    from forks import actions
    with pytest.raises(actions.BadRequest, match="too small for a lean fork"):
        actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "q", "question": "q?", "lean": True})
    assert scanned.execute("SELECT count(*) FROM lean_summary").fetchone()[0] == 0


def test_lean_summariser_failure_is_recorded(svc, scanned, env, monkeypatch):
    from forks import actions
    inflate(scanned)
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    with pytest.raises(actions.BadRequest, match="summarising failed"):
        actions.fork(scanned, svc.runs, {"path": env.path(A), "line": 6, "uuid": "b1", "selection": "q", "question": "q?", "lean": True})
    ls = scanned.execute("SELECT * FROM lean_summary").fetchone()
    assert ls["status"] == "failed" and ls["session_id"] is None and "fake failure" in ls["error"] and ls["ended_at"]
    assert scanned.execute("SELECT count(*) FROM lean_summary WHERE session_id IS NOT NULL").fetchone()[0] == 0
    assert scanned.execute("SELECT count(*) FROM session WHERE session_id = ?", (ls["native_session_id"],)).fetchone()[0] == 0
    assert glob.glob(str(env.claude / "projects" / "*" / (ls["native_session_id"] + ".jsonl"))) == []


def test_scanner_skips_summariser_sessions(scanned, env):
    from forks.providers.claude_code import ingest
    native = "77777777-7777-4777-8777-777777777777"
    with db.write(scanned):
        scanned.execute("""INSERT INTO lean_summary (native_session_id, parent_session_id, cut_seq, summarizer, status)
                           VALUES (?, ?, 6, 'cc_headless_v1', 'running')""", (native, A))
    src = open(env.path(A), "rb").read().replace(A.encode(), native.encode())
    with open(env.path(native), "wb") as f:
        f.write(src)
    ingest.full_scan(scanned)
    assert scanned.execute("SELECT count(*) FROM session WHERE session_id = ?", (native,)).fetchone()[0] == 0
