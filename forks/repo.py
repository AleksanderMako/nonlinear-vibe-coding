"""Read queries (design §9, Q1-Q12) returning the JSON shapes the UI already consumes."""
import json
import os
import re

from . import db, present, providers
from .instance import instance_dead

PERM_TO_UI = {"settings": ""}


class NotFound(LookupError):
    pass


def _perm_ui(p):
    return PERM_TO_UI.get(p, p) if p else ""


def _epoch(iso):
    return db.iso_to_epoch(iso)


# ------------------------------------------------------------------ fork descriptors (legacy shape)
FORK_SQL = """
SELECT s.session_id AS id, f.parent_session_id AS source, f.cut_seq, f.cut_role, f.cut_native_id, f.created_at,
       f.created_by, a.selection_text, a.char_offset, a.entry_native_id, p.question,
       sp.model, sp.permission_preset, sf.path, d.path AS cwd, np.question AS root_question, np.created_at AS root_created,
       ls.lean_id IS NOT NULL AS lean, ls.pre_tokens AS lean_pre, ls.predicted_tokens AS lean_predicted, ls.model AS lean_model,
       ls.summarizer AS lean_summarizer, ls.cost_usd AS lean_cost
FROM session s
LEFT JOIN fork f ON f.session_id = s.session_id
LEFT JOIN lean_summary ls ON ls.session_id = s.session_id AND ls.status = 'done'
LEFT JOIN anchor a ON a.anchor_id = f.anchor_id
LEFT JOIN app_prompt p ON p.session_id = s.session_id AND p.kind = 'fork_opening'
LEFT JOIN app_prompt np ON np.session_id = s.session_id AND np.kind = 'new_session'
LEFT JOIN session_pref sp ON sp.session_id = s.session_id
LEFT JOIN source_file sf ON sf.file_id = s.file_id
LEFT JOIN directory d ON d.directory_id = s.launch_directory_id
"""


def file_path(conn, session_id):
    """Where a session's main transcript is (or will be), per its provider; None for an unknown session."""
    try:
        return providers.for_session(conn, session_id).session_file_path(conn, session_id)
    except (LookupError, KeyError):
        return None


def _fork_dict(conn, r):
    if r is None:
        return None
    path = r["path"] or file_path(conn, r["id"])
    if r["source"]:
        cwd = r["cwd"]
        if not cwd:
            cwd = db.one(conn, """SELECT d.path FROM session s JOIN directory d ON d.directory_id = s.launch_directory_id
                                  WHERE s.session_id = ?""", r["source"])
        return {"id": r["id"], "root": False, "source": r["source"], "path": path, "cwd": cwd, "line": r["cut_seq"],
                "uuid": r["cut_native_id"], "role": r["cut_role"], "selection": r["selection_text"] or "",
                "offset": r["char_offset"], "question": r["question"] or "", "model": r["model"],
                "perm": _perm_ui(r["permission_preset"]), "created": _epoch(r["created_at"]), "createdBy": r["created_by"],
                "lean": _lean_dict(r)}
    if r["root_question"] is not None:
        return {"id": r["id"], "root": True, "source": None, "path": path, "cwd": r["cwd"], "line": -1, "selection": "",
                "question": r["root_question"], "model": r["model"], "perm": _perm_ui(r["permission_preset"]),
                "created": _epoch(r["root_created"])}
    if r["model"] is not None or r["permission_preset"] is not None:
        return {"id": r["id"], "root": True, "external": True, "source": None, "path": path, "cwd": r["cwd"], "line": -1,
                "selection": "", "question": "", "model": r["model"], "perm": _perm_ui(r["permission_preset"]), "created": None}
    return None


def _lean_dict(r):
    """docs/features/lean-fork.md: how a lean fork started, or None for a full fork."""
    if not r["lean"]:
        return None
    return {"pre_tokens": r["lean_pre"], "predicted_tokens": r["lean_predicted"], "model": r["lean_model"],
            "summarizer": r["lean_summarizer"], "cost_usd": r["lean_cost"]}


def leans(conn):
    """{session_id: lean dict} for every lean fork."""
    return {r["id"]: _lean_dict(r) for r in conn.execute("""
        SELECT ls.session_id AS id, 1 AS lean, ls.pre_tokens AS lean_pre, ls.predicted_tokens AS lean_predicted,
               ls.model AS lean_model, ls.summarizer AS lean_summarizer, ls.cost_usd AS lean_cost
        FROM lean_summary ls WHERE ls.status = 'done' AND ls.session_id IS NOT NULL""")}


def fork_info(conn, session_id):
    return _fork_dict(conn, conn.execute(FORK_SQL + " WHERE s.session_id = ?", (session_id,)).fetchone())


# ------------------------------------------------------------------ Q1 session list
# ------------------------------------------------------------------ context size and usage (docs/features/context-usage.md)
DEFAULT_CONTEXT_WINDOW = 200_000


def context_window(model, overrides=None, models=None, version=None, provider=None):
    """(tokens the model accepts, where that came from). In order: the 'context_windows' setting (exact
    name, then a substring of it), the provider's model table (`models`, as provider.model_table returns it;
    provider.context_window reads it), the setting's "default", then DEFAULT_CONTEXT_WINDOW."""
    model = model or ""
    overrides = overrides if isinstance(overrides, dict) else {}
    if isinstance(overrides.get(model), int):
        return overrides[model], "setting"
    for key, window in overrides.items():
        if key != "default" and key in model and isinstance(window, int):
            return window, "setting"
    if models:
        provider = provider or providers.default()
        w = provider.context_window(model, models)
        if w:
            return w, provider.label + " " + version if version else provider.label
    if isinstance(overrides.get("default"), int):
        return overrides["default"], "setting (default)"
    return DEFAULT_CONTEXT_WINDOW, "default"


def _usage_dict(r, overrides, table, provider):
    model = r["context_requested_model"] or r["context_model"]
    tokens = r["context_tokens"]
    window = source = None
    if tokens is not None:
        table = table if isinstance(table, dict) else {}
        window, source = context_window(model, overrides, table, table.get("version"), provider)
        if table.get("source") == "snapshot" and source.startswith(provider.label):
            source += " (built-in table)"
    return {
        "context_tokens": tokens, "context_window": window, "context_window_source": source,
        "context_pct": round(100 * tokens / window) if tokens is not None and window else None,
        "context_model": model, "context_at": _epoch(r["context_at"]),
        "compactions": r["compactions"] or 0, "responses": r["responses"] or 0,
        "input_tokens": r["input_tokens"] or 0, "output_tokens": r["output_tokens"] or 0,
        "cache_read_tokens": r["cache_read_tokens"] or 0, "cache_write_tokens": r["cache_write_tokens"] or 0,
        "reported_cost_usd": r["reported_cost_usd"],
    }


def usage(conn, session_id):
    """Context size at the last reply, its window and percentage, compactions, own token totals and the
    cost Claude Code reported (v_session_usage). None for an unknown session."""
    r = conn.execute("SELECT * FROM v_session_usage WHERE session_id = ?", (session_id,)).fetchone()
    if not r:
        return None
    p = providers.for_session(conn, session_id)
    return _usage_dict(r, db.get_setting(conn, "context_windows"), p.model_table(conn), p)


def usages(conn):
    """{session_id: usage} for every session."""
    ov = db.get_setting(conn, "context_windows")
    by = {}
    out = {}
    for r in conn.execute("SELECT u.*, s.provider FROM v_session_usage u JOIN session s ON s.session_id = u.session_id"):
        key = r["provider"]
        if key not in by:
            try:
                p = providers.get(key)
                by[key] = (p, p.model_table(conn))
            except KeyError:
                by[key] = None
        if by[key] is None:
            continue
        p, t = by[key]
        out[r["session_id"]] = _usage_dict(r, ov, t, p)
    return out


def list_title(title, origin, depth):
    title = present.short_title(title)
    return "↳ " * depth + title if origin == "fork" else title


def list_sessions(conn):
    rows = conn.execute("""
        SELECT l.*, sf.path, sf.size_bytes, sf.mtime_ns, x.last_interacted_at, x.effective_last_interacted_at
        FROM v_session_list l
        JOIN session s ON s.session_id = l.session_id
        LEFT JOIN source_file sf ON sf.file_id = s.file_id
        LEFT JOIN v_session_effective x ON x.session_id = l.session_id
        WHERE l.title IS NOT NULL AND l.message_count > 0""").fetchall()
    forks = {r["id"]: _fork_dict(conn, r) for r in conn.execute(FORK_SQL + """
        WHERE s.session_id IN (SELECT session_id FROM fork UNION SELECT session_id FROM app_prompt
                               UNION SELECT session_id FROM session_pref)""")}
    first = {r[0]: r[1] for r in conn.execute("SELECT session_id, first_prompt FROM v_session_title")}
    use = usages(conn)
    from . import commits, labels, merge, permissions
    mstates = merge.states(conn)
    asks = permissions.counts(conn)
    ccount = commits.counts_by_session(conn)
    oc = labels.Outcomes(conn)
    capabilities = {p.key: sorted(p.capabilities) for p in providers.providers()}
    out = []
    for r in rows:
        fork = forks.get(r["session_id"])
        depth = r["depth"] or 0
        title = list_title(r["title"], r["origin"], depth)
        mtime = _epoch(r["last_activity_at"]) or ((r["mtime_ns"] or 0) / 1e9)
        out.append({
            "id": r["session_id"], "path": r["path"] or file_path(conn, r["session_id"]), "provider": r["provider"],
            "capabilities": capabilities.get(r["provider"], []),
            "project": present.project_label(r["cwd"]), "cwd": r["cwd"], "title": title,
            "titleSource": r["title_source"], "firstPrompt": present.short_title(first.get(r["session_id"]), 300),
            "mtime": mtime, "size": r["size_bytes"], "messageCount": r["message_count"],
            "ownMessageCount": r["own_message_count"], "fork": fork, "depth": depth,
            "rootSessionId": r["root_session_id"], "origin": r["origin"],
            "transcriptStatus": r["transcript_status"], "running": bool(r["running"]),
            "openInCli": bool(r["open_in_cli"]),
            "last_interacted_at": _epoch(r["last_interacted_at"]),
            "effective_last_interacted_at": _epoch(r["effective_last_interacted_at"]),
            "usage": use.get(r["session_id"]),
            "merges": mstates.get(r["session_id"]) or dict(merge.NONE),
            "permissions": asks.get(r["session_id"]) or dict(permissions.NONE),
            "commit_count": ccount.get(r["session_id"], 0),
            **oc.of(r["session_id"]), "thread_outcomes": oc.thread_outcomes(r["session_id"]),
        })
    # Most recently prompted first, a parent where its most recently prompted descendant would be
    # (feature: last-interacted ordering); ties (and unknowns, last) by mtime. Opening a session
    # does not move it.
    out.sort(key=lambda s: (s["effective_last_interacted_at"] is not None, s["effective_last_interacted_at"] or 0,
                            s["mtime"] or 0), reverse=True)
    return out


def interaction(conn, session_id):
    """Own and effective last-interacted times of one session (epoch seconds, None if unknown)."""
    r = conn.execute("""SELECT i.last_prompt_at, i.last_run_at, i.last_view_at, x.last_interacted_at,
                               x.effective_last_interacted_at
                        FROM v_session_interaction i JOIN v_session_effective x USING (session_id)
                        WHERE i.session_id = ?""", (session_id,)).fetchone()
    if r is None:
        return None
    return {k: _epoch(r[k]) for k in r.keys()}


# ------------------------------------------------------------------ Q2/Q3 transcript and thread messages
def messages(conn, session_id, own_only=False):
    rows = conn.execute(f"""
        SELECT m.entry_id, m.seq, m.native_id, m.role, m.model, m.timestamp, m.inherited,
               b.block_id, b.position, b.block_type, b.text, b.tool_name, b.input_json, b.is_error, a.sha256,
               ce.is_meta
        FROM v_message m
        JOIN v_block b ON b.entry_id = m.entry_id
        LEFT JOIN attachment a ON a.attachment_id = b.attachment_id
        LEFT JOIN cc_entry ce ON ce.entry_id = m.entry_id
        WHERE m.session_id = ? {"AND m.inherited = 0" if own_only else ""}
          AND coalesce(ce.is_sidechain, 0) = 0
          AND m.entry_id NOT IN (SELECT entry_id FROM v_redundant_marker_entry)
        ORDER BY m.seq, b.position""", (session_id,)).fetchall()
    markers = {}
    for r in conn.execute("""SELECT im.block_id, im.path, a.sha256 FROM cc_image_marker im
                             JOIN content_block b ON b.block_id = im.block_id JOIN entry e ON e.entry_id = b.entry_id
                             LEFT JOIN attachment a ON a.attachment_id = im.attachment_id
                             WHERE e.session_id = ?""", (session_id,)):
        markers.setdefault(r["block_id"], {})[r["path"]] = r["sha256"]
    out, cur, cur_id = [], None, None
    for r in rows:
        if r["entry_id"] != cur_id:
            if cur is not None:
                _push(out, cur)
            cur_id = r["entry_id"]
            role = ("assistant" if r["role"] == "assistant" else "tool" if r["role"] == "tool_result"
                    else "summary" if r["role"] == "compact_summary" else "user")
            cur = {"line": r["seq"], "uuid": r["native_id"], "role": role,
                   "model": r["model"] if r["role"] == "assistant" else None, "ts": r["timestamp"], "blocks": [],
                   "_meta": bool(r["is_meta"]), "inherited": bool(r["inherited"])}
        bt = r["block_type"]
        if bt == "text":
            text = present.clean_text(r["text"])
            if text:
                cur["blocks"].extend(present.text_blocks_with_images(text, markers.get(r["block_id"])))
        elif bt == "tool_call":
            cur["blocks"].append({"type": "tool_use", "name": r["tool_name"] or "?",
                                  "summary": present.summarize_tool_input(r["tool_name"], r["input_json"])})
        elif bt == "tool_result":
            cur["blocks"].append({"type": "tool_result", "text": (r["text"] or "")[:present.TOOL_TEXT_MAX],
                                  "isError": bool(r["is_error"])})
        elif bt == "thinking" and r["text"]:
            cur["blocks"].append({"type": "thinking", "text": r["text"][:present.THINKING_MAX]})
        elif bt == "image" and r["sha256"]:
            cur["blocks"].append({"type": "image", "src": present.attachment_url(r["sha256"])})
    if cur is not None:
        _push(out, cur)
    return out


def _push(out, m):
    meta = m.pop("_meta")
    if not m["blocks"]:
        return
    # Claude Code records a pasted image twice: inline and as a marker-only meta line. Skip the copy.
    if (meta and all(b["type"] == "image" for b in m["blocks"]) and out
            and any(b["type"] == "image" for b in out[-1]["blocks"])):
        return
    if m["role"] == "user" and all(b["type"] == "tool_result" for b in m["blocks"]):
        m["role"] = "tool"
    out.append(m)


def session_meta(conn, session_id):
    r = conn.execute("""SELECT d.path AS cwd, t.title,
                               (SELECT e.git_branch FROM entry e WHERE e.session_id = s.session_id AND e.thread_key = ''
                                  AND e.git_branch IS NOT NULL ORDER BY e.seq LIMIT 1) AS branch
                        FROM session s LEFT JOIN directory d ON d.directory_id = s.launch_directory_id
                        LEFT JOIN v_session_title t ON t.session_id = s.session_id WHERE s.session_id = ?""",
                     (session_id,)).fetchone()
    if r is None:
        return {"cwd": None, "sessionId": session_id, "gitBranch": None, "title": None}
    return {"cwd": r["cwd"], "sessionId": session_id, "gitBranch": r["branch"],
            "title": present.short_title(r["title"]) or None}


# ------------------------------------------------------------------ Q7 running state
FAILED_RUN = ("failed", "lost", "killed", "launch_failed")
DENIAL_RE = re.compile(r"requires approval|was blocked\. For security|haven't granted it yet|Claude requested permissions")


def denials(conn, session_id):
    """Permission denials among the tool results of the latest prompted app run on the session.

    A tool call the CLI denies without asking (permission prompts off, a deny rule, a block) comes
    back as a tool result like "... requires approval", "... was blocked. For security, ..." or
    "Claude requested permissions to ..., but you haven't granted it yet". A deny given in the app is
    not one of them, whatever its message says (docs/features/permission-approval.md). Counted per tool result; deniedSample is the first one, capped.
    """
    started = db.one(conn, """SELECT started_at FROM run WHERE session_id = ? AND prompt_id IS NOT NULL
                              ORDER BY started_at DESC LIMIT 1""", session_id)
    if not started:
        return {"deniedCount": 0, "deniedSample": None}
    from . import permissions
    hits, seen = [], set()
    for r in conn.execute("""SELECT e.entry_id, b.text FROM entry e JOIN content_block b ON b.entry_id = e.entry_id
                             WHERE e.session_id = ? AND e.thread_key = '' AND e.role = 'tool_result'
                               AND e.timestamp >= ? AND b.block_type = 'tool_result' AND b.text IS NOT NULL
                             ORDER BY e.seq, b.position""", (session_id, started)):
        if r["entry_id"] not in seen and not r["text"].startswith(permissions.DENIED) and DENIAL_RE.search(r["text"]):
            seen.add(r["entry_id"])
            hits.append(r["text"])
    return {"deniedCount": len(hits), "deniedSample": _cap(hits[0], 200) if hits else None}


def run_error(status, result_status, stderr):
    """The error text of an ended run, or None when it did not fail."""
    if status not in FAILED_RUN or result_status == "success":
        return None
    error = (stderr or "").strip()
    if not error and status == "lost":
        error = "the run ended while no app instance was watching it (exit code unknown)"
    return (error or "claude exited with an error")[-2000:]


def activity(conn, session_id):
    from . import permissions
    r = conn.execute("""SELECT a.active_run_id, a.open_in_cli, a.last_run_status, a.last_run_stderr,
                               (SELECT result_status FROM run WHERE session_id = a.session_id ORDER BY started_at DESC LIMIT 1) AS rs,
                               (SELECT stdout FROM run WHERE session_id = a.session_id ORDER BY started_at DESC LIMIT 1) AS so
                        FROM v_session_activity a WHERE a.session_id = ?""", (session_id,)).fetchone()
    if r is None:
        return {"running": False, "error": None, "openInCli": False, "lastRunStatus": None, "deniedCount": 0,
                "deniedSample": None, "permissions": dict(permissions.NONE)}
    error = run_error(r["last_run_status"], r["rs"], r["last_run_stderr"])
    return {"running": r["active_run_id"] is not None, "error": error, "openInCli": bool(r["open_in_cli"]),
            "lastRunStatus": r["last_run_status"], **denials(conn, session_id), "permissions": permissions.count(conn, session_id)}


# ------------------------------------------------------------------ Q4 chips / children
def chips(conn, host_session_id):
    """Threads anchored in this session, numbered per anchored message (v_chip)."""
    from . import labels
    oc = labels.Outcomes(conn)
    out = []
    for c in conn.execute("""SELECT v.*, (SELECT m.seq FROM v_main_entry m WHERE m.session_id = v.host_session_id
                                           AND m.native_id = v.entry_native_id) AS cur_seq
                             FROM v_chip v WHERE v.host_session_id = ? ORDER BY v.seq, v.chip_no""", (host_session_id,)):
        f = fork_info(conn, c["thread_session_id"]) or {}
        f.update({"id": c["thread_session_id"], "line": c["cur_seq"], "anchorLine": c["seq"], "n": c["chip_no"],
                  "selection": c["selection_text"], "offset": c["char_offset"], "running": bool(c["running"]),
                  "orphan": c["cur_seq"] is None, "outcome": oc.outcome(c["thread_session_id"])})
        out.append(f)
    out.sort(key=lambda f: (f.get("created") or 0, f["id"]))
    return out


def children(conn, session_id, cut_native_id=None):
    """Q5: forks of a session (optionally of one message)."""
    q = "SELECT session_id FROM fork WHERE parent_session_id = ?"
    args = [session_id]
    if cut_native_id:
        q += " AND cut_native_id = ?"
        args.append(cut_native_id)
    return [r[0] for r in conn.execute(q + " ORDER BY created_at", args)]


def breadcrumbs(conn, session_id):
    """Q5 breadcrumbs, root first."""
    return [dict(r) for r in conn.execute("""
        WITH RECURSIVE up(session_id, lvl) AS (
            SELECT ?, 0
            UNION ALL
            SELECT f.parent_session_id, up.lvl + 1 FROM up JOIN fork f ON f.session_id = up.session_id WHERE up.lvl < 64)
        SELECT up.lvl, up.session_id, t.title FROM up LEFT JOIN v_session_title t USING (session_id)
        ORDER BY up.lvl DESC""", (session_id,))]


def session_view(conn, session_id):
    data = {"id": session_id, "meta": session_meta(conn, session_id), "messages": messages(conn, session_id)}
    data["path"] = file_path(conn, session_id)
    data["provider"] = db.one(conn, "SELECT provider FROM session WHERE session_id = ?", session_id)
    data["usage"] = usage(conn, session_id)
    data.update(activity(conn, session_id))
    data["forks"] = chips(conn, session_id)
    from . import commits   # docs/features/commit-link.md: the header chip
    data["commit_count"] = commits.counts_by_session(conn).get(session_id, 0)
    data["commits"] = commits.previews(conn, [session_id]).get(session_id, [])
    data["meta"]["commit_count"] = data["commit_count"]
    from . import labels   # docs/features/outcome-labels.md
    data.update(labels.Outcomes(conn).of(session_id))
    data["transcriptStatus"] = db.one(conn, """SELECT coalesce(sf.status, 'pending') FROM session s
                                              LEFT JOIN source_file sf ON sf.file_id = s.file_id WHERE s.session_id = ?""", session_id)
    return data


def thread_view(conn, session_id):
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", session_id):
        raise NotFound("unknown fork")
    f = fork_info(conn, session_id)
    if f is None:
        m = session_meta(conn, session_id)
        f = {"id": session_id, "root": True, "source": None, "line": -1, "selection": "", "question": "",
             "path": file_path(conn, session_id), "cwd": m["cwd"], "model": None, "perm": ""}
    msgs = messages(conn, session_id, own_only=bool(f.get("source")))
    data = {"fork": f, "provider": db.one(conn, "SELECT provider FROM session WHERE session_id = ?", session_id),
            "messages": msgs, "forks": chips(conn, session_id), "usage": usage(conn, session_id),
            "crumbs": [{"id": c["session_id"], "title": present.short_title(c["title"])} for c in breadcrumbs(conn, session_id)]}
    data.update(activity(conn, session_id))
    from . import merge
    data["merges"] = merge.state(conn, session_id)
    from . import labels   # docs/features/outcome-labels.md
    data.update(labels.Outcomes(conn).of(session_id))
    return data


# ------------------------------------------------------------------ Q8 costs
def costs(conn, session_id):
    by_model = [dict(r) for r in conn.execute("""
        SELECT model, count(*) AS responses, sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
               sum(cache_write_tokens) AS cache_write_tokens, sum(cache_read_tokens) AS cache_read_tokens,
               sum(cost_usd) AS list_cost_usd
        FROM v_response_cost WHERE session_id = ? AND inherited = 0 GROUP BY model ORDER BY model""", (session_id,))]
    r = conn.execute("""SELECT cumulative_cost_usd, inherited_cost_usd FROM v_session_cost WHERE session_id = ?""",
                     (session_id,)).fetchone()
    cum = r["cumulative_cost_usd"] if r else None
    inh = r["inherited_cost_usd"] if r else 0
    return {"session_id": session_id, "by_model": by_model, "cumulative_cost_usd": cum, "inherited_cost_usd": inh,
            "own_cost_usd": (cum - inh) if cum is not None else None, "app_runs_cost_usd": app_runs_cost(conn, session_id)}


def app_runs_cost(conn, session_id):
    """What the app's runs added. Claude Code reports the session's *cumulative* cost on --resume
    (result.total_cost_usd), so each run contributes its increase over the previous figure; the
    first run is measured against the last cost-state line before it in the transcript. A figure
    lower than the previous one means the CLI started counting afresh and is taken whole."""
    runs = conn.execute("""SELECT result_cost_usd, transcript_start_offset FROM run
                           WHERE session_id = ? AND result_cost_usd IS NOT NULL ORDER BY started_at, run_id""",
                        (session_id,)).fetchall()
    if not runs:
        return None
    prev = db.one(conn, """SELECT c.total_cost_usd FROM cost_snapshot c
                           JOIN session s ON s.session_id = c.session_id AND s.file_id = c.file_id
                           JOIN transcript_line l ON l.file_id = c.file_id AND l.line_no = c.seq
                           WHERE c.session_id = ? AND l.byte_offset < ? ORDER BY c.seq DESC LIMIT 1""",
                  session_id, runs[0]["transcript_start_offset"] or 0) or 0.0
    total = 0.0
    for r in runs:
        cost = r["result_cost_usd"]
        total += cost - prev if cost >= prev else cost
        prev = cost
    return total


# ------------------------------------------------------------------ Q9 search
SEARCH_KINDS = ("prompt", "reply", "thinking", "tool_output")
SEARCH_SORTS = ("rank", "oldest", "newest")
# Words that carry no recall ("learn the step size" is about learn, step, size); dropped unless nothing else remains.
SEARCH_STOP = frozenset("a an and are as at be but by for from has have i if in is it its me my of on or so that the "
                        "then there this to was we were what when where which with you your".split())


def search_words(q):
    """User text -> the FTS5 terms searched: each token quoted (a trailing * keeps prefix search), stop words
    dropped when other words remain, at most 20."""
    toks = re.findall(r'[^\s"]+', q or "")
    terms = []
    for t in toks[:20]:
        star = t.endswith("*") and len(t) > 1
        t = t.rstrip("*")
        if t:
            terms.append((t.lower(), '"' + t.replace('"', '""') + '"' + ("*" if star else "")))
    keep = [term for word, term in terms if word not in SEARCH_STOP]
    return keep or [term for _, term in terms]


def fts_query(q, any_word=False):
    """User text -> a safe FTS5 query. any_word: the terms are OR-ed, else all must match (FTS5's implicit AND)."""
    return (" OR " if any_word else " ").join(search_words(q))


def _family_scope(conn, family):
    root = db.one(conn, "SELECT root_session_id FROM v_fork_lineage WHERE session_id = ?", family) or family
    return ("""AND e.session_id IN (SELECT s.session_id FROM session s LEFT JOIN v_fork_lineage fl ON fl.session_id = s.session_id
                                     WHERE coalesce(fl.root_session_id, s.session_id) = ?)""", [root])


def _asked_before(conn, session_id, seq):
    """The prompt that led to a reply: the nearest earlier human prompt in the same session (its text, capped)."""
    row = conn.execute("""
        SELECT d.body, p.seq FROM v_main_entry p
        JOIN content_block b ON b.entry_id = p.entry_id
        JOIN search_doc d ON d.block_id = b.block_id AND d.kind = 'prompt'
        WHERE p.session_id = ? AND p.seq < ? AND p.role = 'human'
        ORDER BY p.seq DESC LIMIT 1""", (session_id, seq)).fetchone()
    if row is None:
        return None, None
    return _cap(present.clean_title(_strip_fork_preamble(row["body"] or "")), 240), row["seq"]


def _prompt_blocks(conn, cands):
    """For each candidate reply / thinking block, the block of the prompt that led to it (the nearest earlier
    human prompt of the same session): the question is often what one remembers, so its words count."""
    import bisect
    rows = conn.execute("""
        SELECT b.block_id, e.session_id, e.seq, d.kind FROM content_block b
        JOIN search_doc d ON d.block_id = b.block_id
        JOIN v_main_entry e ON e.entry_id = b.entry_id
        WHERE b.block_id IN (""" + ",".join("?" * len(cands)) + ")", [c["block_id"] for c in cands]).fetchall()
    need = [r for r in rows if r["kind"] in ("reply", "thinking")]
    if not need:
        return {}
    sessions = sorted({r["session_id"] for r in need})
    prompts = {}
    for r in conn.execute("""
            SELECT e.session_id, e.seq, d.block_id FROM v_main_entry e
            JOIN content_block b ON b.entry_id = e.entry_id
            JOIN search_doc d ON d.block_id = b.block_id AND d.kind = 'prompt'
            WHERE e.role = 'human' AND e.session_id IN (""" + ",".join("?" * len(sessions)) + """)
            ORDER BY e.session_id, e.seq""", sessions):
        prompts.setdefault(r["session_id"], ([], []))
        prompts[r["session_id"]][0].append(r["seq"])
        prompts[r["session_id"]][1].append(r["block_id"])
    out = {}
    for r in need:
        seqs, ids = prompts.get(r["session_id"], ([], []))
        i = bisect.bisect_left(seqs, r["seq"])
        if i:
            out[r["block_id"]] = ids[i - 1]
    return out


def search(conn, q, limit=50, family=None, sort="rank", kinds=None, log=None):
    """Full-text hits (docs/features/search-recall.md).

    family: a session id; only hits in its fork family (the root and every fork below it); None = everywhere.
    A fork's inherited prefix is never a hit, so a message is found once, under the session that owns it.
    sort: 'rank' (best first), 'oldest' or 'newest'. kinds: search_doc kinds to keep (default: all four).
    Words are stemmed by the index (migration 0011) and stop words dropped (search_words). A hit need not hold
    every word: hits are tiered by how many of the words they hold ("matched" of "words"), every-word hits first,
    then those with fewer, down to half the words; the sort orders each tier. A reply (or thinking) holds the words
    of the prompt it answered too, since the question is often what one remembers. Reply and thinking hits carry the
    prompt that led to them ("asked"); every hit carries its date, title and project.
    log: a dict (instance_id) -> the search is recorded in search_event and the row id is returned as
    "search_id" on every hit, for /api/search/pick."""
    if sort not in SEARCH_SORTS:
        raise ValueError("sort must be one of " + ", ".join(SEARCH_SORTS))
    kinds = [k for k in (kinds or SEARCH_KINDS) if k in SEARCH_KINDS] or list(SEARCH_KINDS)
    limit = max(1, int(limit))
    hits = _search_hits(conn, search_words(q), limit, family, sort, kinds)
    if log is not None:
        cur = conn.execute("""INSERT INTO search_event (query, family, sort, kinds, hit_count, instance_id)
                              VALUES (?, ?, ?, ?, ?, ?)""",
                           (q or "", family, sort, ",".join(kinds), len(hits), log.get("instance_id")))
        for hit in hits:
            hit["search_id"] = cur.lastrowid
    return hits


def _search_hits(conn, terms, limit, family, sort, kinds):
    if not terms:
        return []
    scope, args = "", []
    if family:
        scope, args = _family_scope(conn, family)
    kind_scope = "AND d.kind IN (" + ",".join("?" * len(kinds)) + ")"
    n = len(terms)
    # 1. every candidate (any term) with what the sort needs; a message holds a term when it is in that term's set
    cands = conn.execute(f"""
        SELECT search_fts.rowid AS block_id, e.timestamp, e.seq, rank AS score
        FROM search_fts
        JOIN search_doc d ON d.block_id = search_fts.rowid
        JOIN content_block b ON b.block_id = search_fts.rowid
        JOIN v_main_entry e ON e.entry_id = b.entry_id
        WHERE search_fts MATCH ? AND e.inherited = 0 {scope} {kind_scope}""",
        (" OR ".join(terms), *args, *kinds)).fetchall()
    if not cands:
        return []
    if n > 1:
        sets = [{r[0] for r in conn.execute("SELECT rowid FROM search_fts WHERE search_fts MATCH ?", (t,))} for t in terms]
        asked_of = _prompt_blocks(conn, cands)   # a reply or thinking block -> the prompt block it answered
        tier = {c["block_id"]: sum(c["block_id"] in s or asked_of.get(c["block_id"]) in s for s in sets) for c in cands}
    else:
        tier = {c["block_id"]: 1 for c in cands}
    floor = max(1, (n + 1) // 2)
    cands = [c for c in cands if tier[c["block_id"]] >= floor]
    if sort == "rank":
        cands.sort(key=lambda c: (-tier[c["block_id"]], c["score"], c["timestamp"] or ""))
    else:
        cands.sort(key=lambda c: (-tier[c["block_id"]], c["timestamp"] or "", c["seq"]) if sort == "oldest"
                   else (tier[c["block_id"]], c["timestamp"] or "", c["seq"]), reverse=(sort == "newest"))
    chosen = cands[:limit]
    # 2. the chosen hits in full (snippet needs the MATCH; the OR query marks whichever words are there)
    ids = [c["block_id"] for c in chosen]
    rows = {r["block_id"]: r for r in conn.execute(f"""
        SELECT search_fts.rowid AS block_id, e.session_id, e.native_id, e.seq, e.role, e.timestamp, d.kind,
               snippet(search_fts, 0, '[', ']', '…', 14) AS hit, t.title, s.provider,
               coalesce(dd.path, pr.dir_path) AS cwd
        FROM search_fts
        JOIN search_doc d ON d.block_id = search_fts.rowid
        JOIN content_block b ON b.block_id = search_fts.rowid
        JOIN v_main_entry e ON e.entry_id = b.entry_id
        JOIN session s ON s.session_id = e.session_id
        LEFT JOIN directory dd ON dd.directory_id = s.launch_directory_id
        LEFT JOIN v_session_title t ON t.session_id = e.session_id
        LEFT JOIN cc_session cs ON cs.session_id = e.session_id
        LEFT JOIN cc_project pr ON pr.cc_project_id = cs.cc_project_id
        WHERE search_fts MATCH ? AND search_fts.rowid IN ({",".join("?" * len(ids))})""",
        (" OR ".join(terms), *ids))}
    out = []
    for c in chosen:
        r = rows.get(c["block_id"])
        if r is None:
            continue
        asked, asked_seq = (None, None)
        if r["kind"] in ("reply", "thinking"):
            asked, asked_seq = _asked_before(conn, r["session_id"], r["seq"])
        k = tier[c["block_id"]]
        out.append({"session_id": r["session_id"], "uuid": r["native_id"], "line": r["seq"], "role": r["role"],
                    "ts": r["timestamp"], "provider": r["provider"], "kind": r["kind"], "snippet": r["hit"],
                    "matched": k, "words": n, "all": 1 if k == n else 0,
                    "title": present.clean_title(r["title"]),
                    "project": present.project_label(r["cwd"]) if r["cwd"] else None,
                    "asked": asked, "asked_line": asked_seq})
    return out


def search_pick(conn, search_id, session_id, native_id, rank):
    """The user opened a hit of an earlier search: recorded on its search_event row."""
    n = conn.execute("""UPDATE search_event SET picked_session_id = ?, picked_native_id = ?, picked_rank = ?,
                        picked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE search_id = ?""",
                     (session_id, native_id, int(rank) if rank else None, int(search_id))).rowcount
    return {"ok": n == 1}


# ------------------------------------------------------------------ Q11 health
def health(conn, full=False):
    integrity = conn.execute("PRAGMA integrity_check" if full else "PRAGMA quick_check").fetchone()[0]
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    out = {
        "db_path": conn.execute("PRAGMA database_list").fetchone()["file"],
        "integrity": integrity, "integrity_mode": "integrity_check" if full else "quick_check",
        "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
        "foreign_key_violations": len(fk),
        "fts": {"search_fts": db.fts_integrity(conn, "search_fts"), "history_fts": db.fts_integrity(conn, "history_fts")},
        "dangling_parents": db.one(conn, "SELECT count(*) FROM v_dangling_parent"),
        "branch_points": db.one(conn, "SELECT count(*) FROM v_branch_point"),
        "duplicate_entries": db.one(conn, "SELECT count(*) - count(DISTINCT session_id || '|' || thread_key || '|' || native_id) FROM entry"),
        "orphan_anchors": [dict(r) for r in conn.execute(
            "SELECT anchor_id, session_id, entry_native_id, seq, substr(selection_text, 1, 80) AS selection FROM v_orphan_anchor")],
        "orphan_forks": [dict(r) for r in conn.execute(
            "SELECT session_id, parent_session_id, cut_native_id, cut_seq, created_by FROM v_orphan_fork")],
        "files": {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM source_file GROUP BY status")},
        "file_errors": [dict(r) for r in conn.execute("SELECT path, error FROM source_file WHERE status = 'error' LIMIT 20")],
        "counts": {t: db.one(conn, f"SELECT count(*) FROM {t}") for t in
                   ("session", "entry", "subagent", "model_response", "content_block", "search_doc", "tool_call",
                    "attachment", "history_prompt", "instruction_file", "fork", "anchor", "run")},
        "runs": {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM run GROUP BY status")},
        "instances": [dict(dict(r), alive=not instance_dead(r)) for r in conn.execute(
            """SELECT instance_id, pid, proc_started_at, entrypoint, port, started_at, heartbeat_at, stopped_at
               FROM app_instance WHERE stopped_at IS NULL""")],
        "last_scan": db.get_setting(conn, "last_scan"),
        "last_backup": db.get_setting(conn, "last_backup"),
        "legacy_import": db.get_setting(conn, "legacy_import_done"),
        "recovery": db.get_setting(conn, "last_recovery"),
        "migrations": [r[0] for r in conn.execute("SELECT migration_id FROM _yoyo_migration ORDER BY applied_at_utc")],
    }
    from . import commits   # docs/features/commit-link.md
    out["commits"] = commits.health(conn)
    out["ok"] = (integrity == "ok" and not fk and out["fts"]["search_fts"] == "ok"
                 and out["fts"]["history_fts"] == "ok" and out["duplicate_entries"] == 0)
    return out


def runs_for(conn, session_id=None, run_id=None, limit=50):
    q = "SELECT * FROM run"
    args = []
    if run_id is not None:
        q += " WHERE run_id = ?"
        args.append(run_id)
    elif session_id:
        q += " WHERE session_id = ?"
        args.append(session_id)
    q += " ORDER BY started_at DESC LIMIT ?"
    args.append(limit)
    out = []
    for r in conn.execute(q, args):
        d = dict(r)
        d["argv"] = json.loads(d.pop("argv_json"))
        d["entries"] = [dict(e) for e in conn.execute("SELECT entry_id, native_id, role, timestamp FROM v_run_entry WHERE run_id = ?",
                                                      (r["run_id"],))]
        for k in ("stdout", "stderr"):
            if d.get(k) and len(d[k]) > 4000:
                d[k] = d[k][-4000:]
        out.append(d)
    return out


def attachment(conn, sha256):
    return conn.execute("SELECT media_type, content FROM attachment WHERE sha256 = ?", (sha256,)).fetchone()


def directories(conn):
    return [r[0] for r in conn.execute("SELECT DISTINCT d.path FROM session s JOIN directory d ON d.directory_id = s.launch_directory_id")
            if r[0] and os.path.isdir(r[0])]


# ------------------------------------------------------------------ tree view (docs/features/tree-view.md)
PREVIEW_MAX = 280
SELECTION_MAX = 280


def _strip_fork_preamble(text):
    """A thread's first prompt quotes the passage (runner.py); keep only the question after the quote."""
    if not text.startswith("I'm picking this conversation up"):
        return text
    lines = text.split("\n")
    i = len(lines) - 1
    while i > 0 and not lines[i].startswith("> "):
        i -= 1
    return "\n".join(lines[i + 1:]).strip() or text


def _cap(text, limit):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def last_message(conn, session_id):
    """(preview, role) of the last prompt or reply with text; (None, None) without one."""
    for p in conn.execute("""SELECT m.role, b.text FROM v_main_entry m
                             JOIN content_block b ON b.entry_id = m.entry_id AND b.parent_block_id IS NULL
                                  AND b.block_type = 'text'
                             LEFT JOIN cc_entry ce ON ce.entry_id = m.entry_id
                             WHERE m.session_id = ? AND m.role IN ('human', 'assistant')
                               AND coalesce(ce.is_sidechain, 0) = 0 AND coalesce(ce.is_meta, 0) = 0
                             ORDER BY m.seq DESC, b.position DESC LIMIT 12""", (session_id,)):
        text = present.IMAGE_MARKER_RE.sub("[image]", present.clean_text(p["text"]))
        if text.strip():
            return _cap(_strip_fork_preamble(text), PREVIEW_MAX), "user" if p["role"] == "human" else "assistant"
    return None, None


def family_root(conn, session_id):
    """The root of the fork family a session belongs to (itself for a root)."""
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", session_id):
        raise NotFound("unknown session")
    return db.one(conn, "SELECT root_session_id FROM v_fork_lineage WHERE session_id = ?", session_id) or session_id


def tree(conn, session_id):
    """The whole fork family of a session: root id and one node per session, depth-first from the
    root, siblings ordered by effective_last_interacted_at descending (ties: last message, id).

    Reuses the same views as the session list: v_session_list (title, counts, running),
    v_session_effective (ordering), v_session_activity (run state), fork/anchor (cut, selection).
    """
    root = family_root(conn, session_id)
    ids = [r[0] for r in conn.execute("""
        WITH RECURSIVE fam(session_id) AS (
            SELECT ?
            UNION
            SELECT f.session_id FROM fork f JOIN fam ON f.parent_session_id = fam.session_id)
        SELECT session_id FROM fam""", (root,))]
    marks = ",".join("?" * len(ids))
    rows = {r["session_id"]: r for r in conn.execute(f"""
        SELECT l.session_id, l.provider, l.title, l.message_count, l.own_message_count, l.last_activity_at, l.running,
               l.depth, f.parent_session_id, f.cut_seq, a.selection_text, act.last_run_status,
               x.last_interacted_at, x.effective_last_interacted_at, t.first_prompt
        FROM v_session_list l
        LEFT JOIN fork f ON f.session_id = l.session_id
        LEFT JOIN anchor a ON a.anchor_id = f.anchor_id
        LEFT JOIN v_session_activity act ON act.session_id = l.session_id
        LEFT JOIN v_session_effective x ON x.session_id = l.session_id
        LEFT JOIN v_session_title t ON t.session_id = l.session_id
        WHERE l.session_id IN ({marks})""", ids)}
    use = usages(conn)
    lean_by = leans(conn)
    from . import commits, labels, merge, permissions
    mstates = merge.states(conn)
    asks = permissions.counts(conn)
    ccount = commits.counts_by_session(conn)
    cprev = commits.previews(conn, ids)
    oc = labels.Outcomes(conn)
    nodes = {}
    for sid in ids:
        r = rows.get(sid)
        if r is None:
            continue
        model = db.one(conn, """SELECT m.model FROM v_message m WHERE m.session_id = ? AND m.role = 'assistant'
                                  AND m.model IS NOT NULL AND m.model <> '<synthetic>' ORDER BY m.seq DESC LIMIT 1""", sid)
        preview, preview_role = last_message(conn, sid)
        status = r["last_run_status"]
        nodes[sid] = {
            "id": sid, "parent_id": r["parent_session_id"], "provider": r["provider"],
            "title": present.short_title(r["title"] or r["first_prompt"]) or sid[:8],
            "last_interacted_at": _epoch(r["last_interacted_at"]),
            "effective_last_interacted_at": _epoch(r["effective_last_interacted_at"]),
            "last_model": model,
            "selection": _cap(r["selection_text"], SELECTION_MAX) if r["parent_session_id"] else None,
            "last_message_preview": preview, "last_message_role": preview_role,
            "message_count": r["message_count"] or 0, "own_message_count": r["own_message_count"] or 0,
            "running": bool(r["running"]), "last_run_status": status,
            "last_run_failed": bool(status in FAILED_RUN and not r["running"]),
            "cut_line": r["cut_seq"], "depth": r["depth"] or 0,
            "last_message_at": _epoch(r["last_activity_at"]),
            "usage": use.get(sid), "lean": lean_by.get(sid),
            "merges": mstates.get(sid) or dict(merge.NONE),
            "permissions": asks.get(sid) or dict(permissions.NONE),
            "commit_count": ccount.get(sid, 0), "commits": cprev.get(sid, []),
            **oc.of(sid), "thread_outcomes": oc.thread_outcomes(sid),
        }
    kids = {}
    for n in nodes.values():
        if n["parent_id"] in nodes:
            kids.setdefault(n["parent_id"], []).append(n)
    key = lambda n: (n["effective_last_interacted_at"] is not None, n["effective_last_interacted_at"] or 0,
                     n["last_message_at"] or 0, n["id"])
    out = []

    def walk(n):
        children = sorted(kids.get(n["id"], []), key=key, reverse=True)
        n["children"] = [c["id"] for c in children]
        out.append(n)
        for c in children:
            walk(c)
    if root in nodes:
        walk(nodes[root])
    return {"root_id": root, "id": session_id, "nodes": out}
