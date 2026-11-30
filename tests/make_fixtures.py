"""Regenerate tests/fixtures (synthetic, small): .venv/bin/python tests/make_fixtures.py

claude/   a fake ~/.claude
  projects/-tmp-forks-fixture-proj/
    A.jsonl   main session: streaming 3-part response (usage 7, 7, 827), thinking with a signature,
              tool call + nested tool result, ai-title, cost-state, an unknown line type, an unknown
              type WITH an id, an omitted attachment type, a raw U+2028 inside a JSON string
    A/subagents/agent-sub1.jsonl + .meta.json
    B.jsonl   a copy of A's first 7 lines under another id plus its own turn (detected fork)
    C.jsonl, D.jsonl   app forks of A at line 6 (recorded in legacy/forks.json)
    sessions-index.json
    memory/MEMORY.md, memory/note.md (frontmatter with an unquoted ': ' -> lenient parser)
  history.jsonl, settings.json, CLAUDE.md
legacy/   forks.json (C, D: two threads on one message; E: a root whose transcript never existed)
          prompts/C.txt
"""
import json
import os
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fixtures")
CWD = "/tmp/forks-fixture-proj"
ENC = "-tmp-forks-fixture-proj"
A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
D = "44444444-4444-4444-8444-444444444444"
E = "55555555-5555-4555-8555-555555555555"


def ts(n):
    return f"2026-11-01T10:{n // 60:02d}:{n % 60:02d}.000Z"


def base(sid, uuid, parent, n, **kw):
    o = {"parentUuid": parent, "isSidechain": False, "userType": "external", "cwd": CWD, "sessionId": sid,
         "version": "2.1.326", "gitBranch": "main", "uuid": uuid, "timestamp": ts(n)}
    o.update(kw)
    return o


def user(sid, uuid, parent, n, content, **kw):
    kw.setdefault("entrypoint", "cli")
    return base(sid, uuid, parent, n, type="user", message={"role": "user", "content": content}, **kw)


def asst(sid, uuid, parent, n, mid, content, out_tokens, stop=None):
    return base(sid, uuid, parent, n, type="assistant", requestId="req_" + mid,
                message={"model": "claude-haiku-5-5", "id": mid, "type": "message", "role": "assistant", "content": content,
                         "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": out_tokens,
                                                        "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000,
                                                        "service_tier": "standard"}})


def main_lines(sid):
    return [
        {"type": "permission-mode", "permissionMode": "default", "sessionId": sid},                                   # 0
        user(sid, "u1", None, 1, "Hello <system-reminder>secret boilerplate</system-reminder>what is the zebra protocol?",
             promptId="p1"),                                                                                         # 1
        asst(sid, "a1", "u1", 2, "msg_1", [{"type": "thinking", "thinking": "pondering stripes", "signature": "SIG"}], 7),  # 2
        asst(sid, "a2", "a1", 3, "msg_1", [{"type": "text", "text": "The zebra protocol is striped. Really."}], 7),   # 3
        asst(sid, "a3", "a2", 4, "msg_1", [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                             "input": {"command": "ls", "description": "list"}}], 827, "tool_use"),   # 4
        user(sid, "t1", "a3", 5, [{"type": "tool_result", "tool_use_id": "toolu_1",
                                    "content": [{"type": "text", "text": "file.txt"}]}],
             toolUseResult={"stdout": "file.txt", "interrupted": False}, sourceToolAssistantUUID="a3"),               # 5
        asst(sid, "b1", "t1", 6, "msg_2", [{"type": "text", "text": "Done: one file, quokka."}], 50, "end_turn"),    # 6
    ]


def write_jsonl(path, lines, tail=b""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        for o in lines:
            f.write(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        f.write(tail)


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    proj = os.path.join(OUT, "claude", "projects", ENC)
    a = main_lines(A) + [
        {"type": "ai-title", "aiTitle": "Zebra protocol question", "sessionId": A},                                  # 7
        {"type": "cost-state", "totalCostUSD": 0.5, "totalDuration": 1000, "sessionId": A,
         "modelUsage": {"claude-haiku-5-5": {"inputTokens": 20, "outputTokens": 877, "costUSD": 0.5}}},             # 8
        {"type": "mystery-type", "foo": 1, "sessionId": A},                                                          # 9
        user(A, "u2", "b1", 10, "Second question about llamas", promptId="p2"),                                      # 10
        asst(A, "c1", "u2", 11, "msg_3", [{"type": "text", "text": "Llamas hum softly."}], 30, "end_turn"),         # 11
        base(A, "w1", "c1", 12, type="weird-entry", payload={"x": 1}),                                               # 12
        base(A, "at1", "w1", 13, type="attachment", attachment={"type": "skill_listing", "content": "huge"}),        # 13
    ]
    write_jsonl(os.path.join(proj, A + ".jsonl"), a)
    sub = os.path.join(proj, A, "subagents")
    write_jsonl(os.path.join(sub, "agent-sub1.jsonl"), [
        dict(user(A, "s1", None, 20, "Find bananas"), isSidechain=True, agentId="sub1"),
        dict(asst(A, "s2", "s1", 21, "msg_s1", [{"type": "text", "text": "bananas found"}], 5, "end_turn"), isSidechain=True),
    ])
    with open(os.path.join(sub, "agent-sub1.meta.json"), "w") as f:
        json.dump({"agentType": "Explore", "description": "look for bananas", "toolUseId": "toolu_1", "spawnDepth": 1}, f)
    # B: an unregistered copy of A's prefix (lines 0..6) with its own turn -> detected fork of A at b1.
    b = [dict(o, sessionId=B) for o in main_lines(A)] + [
        user(B, "u3", "b1", 30, "Fork question: aardvark?"),
        asst(B, "d1", "u3", 31, "msg_b1", [{"type": "text", "text": "Aardvarks dig burrows."}], 12, "end_turn"),
    ]
    write_jsonl(os.path.join(proj, B + ".jsonl"), b)
    for sid, q, ans in ((C, "about quokka?", "Quokkas smile."), (D, "and the file?", "It is file.txt.")):
        write_jsonl(os.path.join(proj, sid + ".jsonl"), [dict(o, sessionId=sid) for o in main_lines(A)] + [
            user(sid, "q-" + sid[:4], "b1", 40, "I'm picking this conversation up from a specific point. Regarding this "
                 f"passage from your earlier reply:\n\n> quokka\n\n{q}\n", entrypoint="sdk-cli"),
            asst(sid, "r-" + sid[:4], "q-" + sid[:4], 41, "msg_" + sid[:4], [{"type": "text", "text": ans}], 9, "end_turn"),
        ])
    with open(os.path.join(proj, "sessions-index.json"), "w") as f:
        json.dump({"version": 1, "originalPath": CWD, "entries": [
            {"sessionId": A, "fullPath": os.path.join(proj, A + ".jsonl"), "projectPath": CWD, "firstPrompt": "Hello",
             "summary": "Index summary for A", "messageCount": 8, "gitBranch": "main", "isSidechain": False,
             "created": ts(1), "modified": ts(13), "fileMtime": 1793527200000}]}, f)
    os.makedirs(os.path.join(proj, "memory"))
    with open(os.path.join(proj, "memory", "MEMORY.md"), "w") as f:
        f.write("- [note](note.md) - a note\n")
    with open(os.path.join(proj, "memory", "note.md"), "w") as f:
        f.write("---\nname: note\ndescription: a note: with an unquoted colon: here\nmetadata:\n  type: project\n---\nBody text.\n")
    cd = os.path.join(OUT, "claude")
    write_jsonl(os.path.join(cd, "history.jsonl"), [
        {"display": "what is the zebra protocol?", "pastedContents": {}, "timestamp": 1793527201000, "project": CWD, "sessionId": A},
        {"display": "Second question about llamas", "pastedContents": {"1": {"id": 1, "type": "text", "content": "pasted"}},
         "timestamp": 1793527210000, "project": CWD, "sessionId": A},
    ])
    with open(os.path.join(cd, "settings.json"), "w") as f:
        json.dump({"model": "haiku", "cleanupPeriodDays": 30, "env": {"SECRET_TOKEN": "x"},
                   "permissions": {"allow": ["Bash(ls *)", "Read"], "deny": ["WebFetch"], "defaultMode": "default"}}, f)
    with open(os.path.join(cd, "CLAUDE.md"), "w") as f:
        f.write("# User instructions\nBe brief.\n")
    leg = os.path.join(OUT, "legacy")
    os.makedirs(os.path.join(leg, "prompts"))
    forks = {
        C: {"source": A, "path": os.path.join(proj, C + ".jsonl"), "cwd": CWD, "line": 6, "role": "assistant",
            "selection": "quokka", "offset": 17, "question": "about quokka?", "model": "haiku", "perm": None,
            "created": 1793527300.0},
        D: {"source": A, "path": os.path.join(proj, D + ".jsonl"), "cwd": CWD, "line": 6, "role": "assistant",
            "selection": "one file", "question": "and the file?", "model": "claude-haiku-5-5", "perm": "edits",
            "created": 1793527400.0},
        E: {"root": True, "source": None, "path": os.path.join(proj, E + ".jsonl"), "cwd": CWD, "line": -1,
            "selection": "", "question": "a root that never ran", "model": None, "perm": None, "created": 1793527500.0},
    }
    with open(os.path.join(leg, "forks.json"), "w") as f:
        json.dump(forks, f, indent=2)
    with open(os.path.join(leg, "prompts", C + ".txt"), "w") as f:
        f.write("I'm picking this conversation up from a specific point. Regarding this passage from your earlier reply:\n\n"
                "> quokka\n\nabout quokka?\n")


if __name__ == "__main__":
    main()
