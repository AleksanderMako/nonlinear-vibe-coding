"""Byte-exact prefix copy of a transcript under a new session id (design §8.4, critique C10).

Lines are split on b"\\n" only (str.splitlines would also split on U+2028/U+2029, \\x85,
\\x0c inside JSON strings). Each copied line keeps its exact bytes except the top-level
"sessionId" value; the cut line additionally loses tool calls whose results would fall
after the cut, so the resumed transcript never ends on an unanswered tool_use.
"""
import json
import os
import uuid


def _compact(o):
    # Claude Code writes compact JSON (JSON.stringify) with non-ASCII kept as is.
    return json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def rewrite_session_id(raw, o, new_id):
    old = o.get("sessionId")
    if not isinstance(old, str):
        return raw
    pat = b'"sessionId":' + json.dumps(old).encode()
    if raw.count(pat) == 1:
        return raw.replace(pat, b'"sessionId":' + json.dumps(new_id).encode())
    o = dict(o, sessionId=new_id)
    return _compact(o)


def copy_prefix(parent_path, cut_line, new_id, dest_dir=None):
    """Write <dest_dir>/<new_id>.jsonl with the parent's lines 0..cut_line.

    Returns {path, inherited_until_seq (lines written), dropped_call_ids, cwd, cut_type}.
    """
    with open(parent_path, "rb") as f:
        data = f.read()
    complete = data.split(b"\n")[:-1]  # only '\n'-terminated lines; a partial tail is not a line yet
    if cut_line < 0 or cut_line >= len(complete):
        raise ValueError("cut line out of range")
    out, dropped, cwd, cut_type = [], [], None, None
    for i, raw in enumerate(complete[: cut_line + 1]):
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            o = None
        if not isinstance(o, dict):
            out.append(raw)  # copied verbatim, as the parent has it
            continue
        if cwd is None and isinstance(o.get("cwd"), str):
            cwd = o["cwd"]
        new_raw = rewrite_session_id(raw, o, new_id)
        if i == cut_line:
            cut_type = o.get("type")
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}
            content = msg.get("content")
            if o.get("type") == "assistant" and isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
                dropped = [b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
                msg = dict(msg, content=[b for b in content if not (isinstance(b, dict) and b.get("type") == "tool_use")])
                new_raw = _compact(dict(o, message=msg, sessionId=new_id) if "sessionId" in o else dict(o, message=msg))
        out.append(new_raw)
    dest_dir = dest_dir or os.path.dirname(parent_path)
    path = os.path.join(dest_dir, new_id + ".jsonl")
    with open(path, "xb") as f:  # never overwrite
        f.write(b"\n".join(out) + b"\n")
    return {"path": path, "inherited_until_seq": len(out), "dropped_call_ids": dropped, "cwd": cwd, "cut_type": cut_type}


# ------------------------------------------------------------------ lean fork (docs/features/lean-fork.md)
TAIL_MAX_BYTES = 64 * 1024

LEAN_PREAMBLE = ("This thread was branched from a longer conversation, which was summarised so that the thread starts "
                 "with a small context. The summary below covers that conversation up to the branch point. The "
                 "messages after it are the last exchange before the branch, kept verbatim, and the first message "
                 "after those quotes the passage this thread is about.\n\n")


def _is_prompt(o):
    """A user line that is a prompt (not a tool result, not a meta line): where a preserved tail may start."""
    if o.get("type") != "user" or o.get("isMeta"):
        return False
    content = (o.get("message") or {}).get("content") if isinstance(o.get("message"), dict) else None
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return False


def _now_iso():
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())


def write_lean(parent_path, cut_line, new_id, summary_text, pre_tokens, dest_dir=None):
    """Write <dest_dir>/<new_id>.jsonl in the shape Claude Code leaves after a compaction: a compact_boundary
    line, the summary as a compaction-summary user message, then the parent's last exchange before the cut
    (from the last prompt up to and including the cut line) verbatim, re-chained under the new session id.
    The tail is at most TAIL_MAX_BYTES (else only the prompt and the cut line) and leaves the fork row's
    inherited_until_seq <= cut_line + 1. The cut line loses tool calls whose results would follow it.

    Returns {path, inherited_until_seq, dropped_call_ids, cwd, cut_type, tail_lines, tail_start}.
    """
    with open(parent_path, "rb") as f:
        data = f.read()
    complete = data.split(b"\n")[:-1]
    if cut_line < 1 or cut_line >= len(complete):
        raise ValueError("cut line out of range")
    parsed, cwd, version, branch = {}, None, None, None
    for i, raw in enumerate(complete[: cut_line + 1]):
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if cwd is None and isinstance(o.get("cwd"), str):
            cwd = o["cwd"]
        if isinstance(o.get("version"), str):
            version = o["version"]
        if isinstance(o.get("gitBranch"), str):
            branch = o["gitBranch"]
        if o.get("type") in ("user", "assistant"):
            parsed[i] = o
    if cut_line not in parsed:
        raise ValueError("the cut line is not a message")
    start = cut_line
    for i in range(cut_line, -1, -1):
        if i in parsed and _is_prompt(parsed[i]):
            start = i
            break
    tail = [i for i in range(start, cut_line + 1) if i in parsed]
    if sum(len(complete[i]) for i in tail) > TAIL_MAX_BYTES:
        tail = sorted({start, cut_line})
    while len(tail) + 2 > cut_line + 1 and len(tail) > 1:
        tail.pop(0)
    cut = parsed[cut_line]
    dropped = []
    msg = cut.get("message") if isinstance(cut.get("message"), dict) else {}
    content = msg.get("content")
    if cut.get("type") == "assistant" and isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
        dropped = [b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        parsed[cut_line] = dict(cut, message=dict(msg, content=[b for b in content
                                                                 if not (isinstance(b, dict) and b.get("type") == "tool_use")]))
    ts = _now_iso()
    b_uuid, s_uuid = str(uuid.uuid4()), str(uuid.uuid4())
    common = {"cwd": cwd, "sessionId": new_id, "version": version, "gitBranch": branch}
    boundary = {"parentUuid": None, "logicalParentUuid": cut.get("uuid"), "isSidechain": False, "type": "system",
                "subtype": "compact_boundary", "content": "Conversation compacted", "isMeta": False, "timestamp": ts,
                "uuid": b_uuid, "level": "info", "compactMetadata": {"trigger": "manual", "preTokens": pre_tokens}, **common}
    summary = {"parentUuid": b_uuid, "isSidechain": False, "type": "user",
               "message": {"role": "user", "content": LEAN_PREAMBLE + summary_text.strip() + "\n"},
               "isVisibleInTranscriptOnly": True, "isCompactSummary": True, "uuid": s_uuid, "timestamp": ts,
               "userType": "external", "entrypoint": "cli", **common}
    out = [_compact(boundary), _compact(summary)]
    prev = s_uuid
    for i in tail:
        o = dict(parsed[i], parentUuid=prev)
        if "sessionId" in o:
            o["sessionId"] = new_id
        out.append(_compact(o))
        prev = o.get("uuid") or prev
    dest_dir = dest_dir or os.path.dirname(parent_path)
    path = os.path.join(dest_dir, new_id + ".jsonl")
    with open(path, "xb") as f:  # never overwrite
        f.write(b"\n".join(out) + b"\n")
    return {"path": path, "inherited_until_seq": len(out), "dropped_call_ids": dropped, "cwd": cwd,
            "cut_type": cut.get("type"), "tail_lines": len(tail), "tail_start": tail[0] if tail else None}
