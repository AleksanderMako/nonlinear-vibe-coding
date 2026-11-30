"""Byte-exact prefix copy of a transcript under a new session id (design §8.4, critique C10).

Lines are split on b"\\n" only (str.splitlines would also split on U+2028/U+2029, \\x85,
\\x0c inside JSON strings). Each copied line keeps its exact bytes except the top-level
"sessionId" value; the cut line additionally loses tool calls whose results would fall
after the cut, so the resumed transcript never ends on an unanswered tool_use.
"""
import json
import os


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
