"""Merge back: a thread's result carried into its parent's next prompt (docs/features/merge-back.md).

  create      POST /api/merge: a `merge` row for a thread, 'pending' on its parent. The text is the thread's
              last own reply (verbatim, no model call) or a summary of the thread's own messages through the
              lean-fork summariser registry (summary; the row exists, 'summarising', before the call, so the
              scanner skips the headless session; it stays 'failed' when the call fails). A newer merge of the
              same thread replaces (dismisses) its pending one.
  take        called by actions.ask inside the prompt's transaction: every pending merge into the session,
              oldest first, composed ahead of the user's question; each becomes 'used' with that prompt's id.
  dismiss     POST /api/merge/dismiss.
  listing     GET /api/merges, and the `merges` object on session rows, the thread view and tree nodes.
"""
import re
import uuid

from . import db, present, repo, summarize
from . import providers

MODES = ("verbatim", "summary")
SELECTION_MAX = 200
ARROW_RE = re.compile(r"^(?:↳\s*)+")
NONE = {"pending": 0, "merged_into": None, "merged_at": None}


def _errors():
    """The action layer's errors (BadRequest / NotFound -> 400 / 404); imported late, actions imports this module."""
    from . import actions
    return actions


# ------------------------------------------------------------------ what a thread is
def thread_title(conn, sid):
    """The sidebar's title (v_session_list, as repo.list_sessions shows it) without the "↳ " depth marks."""
    r = conn.execute("""SELECT l.title, t.first_prompt FROM session s LEFT JOIN v_session_list l ON l.session_id = s.session_id
                        LEFT JOIN v_session_title t ON t.session_id = s.session_id WHERE s.session_id = ?""", (sid,)).fetchone()
    t = present.short_title((r["title"] or r["first_prompt"]) if r else None)
    return ARROW_RE.sub("", t).strip() or sid[:8]


def _thread(conn, sid):
    """(parent id, selection, question, cut role) of a thread, or None for a root."""
    r = conn.execute("""SELECT f.parent_session_id, f.cut_role, a.selection_text, p.question FROM fork f
                        LEFT JOIN anchor a ON a.anchor_id = f.anchor_id
                        LEFT JOIN app_prompt p ON p.session_id = f.session_id AND p.kind = 'fork_opening'
                        WHERE f.session_id = ?""", (sid,)).fetchone()
    if r is None:
        return None
    sel = (r["selection_text"] or "").strip()
    return {"parent": r["parent_session_id"], "selection": "" if sel == "-" else sel, "question": r["question"] or "",
            "role": r["cut_role"] or "assistant"}


def last_reply(conn, sid):
    """Text of the thread's last own assistant reply: main thread (no subagent), not an API error (a reply
    written by a run that later failed still counts), text blocks only, <system-reminder> stripped, joined with blank lines.
    A reply is the assistant text after the last prompt that has any (Claude Code writes one line per block)."""
    prompts = [r[0] for r in conn.execute("""SELECT m.seq FROM v_message m LEFT JOIN cc_entry ce ON ce.entry_id = m.entry_id
                                             WHERE m.session_id = ? AND m.inherited = 0 AND m.role IN ('human', 'command')
                                               AND coalesce(ce.is_sidechain, 0) = 0 AND coalesce(ce.is_meta, 0) = 0""", (sid,))]
    rows = conn.execute("""
        SELECT m.seq, b.text FROM v_message m
        JOIN v_block b ON b.entry_id = m.entry_id AND b.block_type = 'text'
        LEFT JOIN cc_entry ce ON ce.entry_id = m.entry_id
        WHERE m.session_id = ? AND m.inherited = 0 AND m.role = 'assistant' AND coalesce(ce.is_sidechain, 0) = 0
          AND coalesce(m.is_error, 0) = 0 AND coalesce(m.model, '') <> '<synthetic>'
        ORDER BY m.seq, b.position""", (sid,)).fetchall()
    turns = {}
    for r in rows:
        t = present.clean_text(r["text"])
        if t:
            turn = max((p for p in prompts if p < r["seq"]), default=-1)
            turns.setdefault(turn, []).append(t)
    return "\n\n".join(turns[max(turns)]) if turns else ""


def _words(text):
    return len((text or "").split())


# ------------------------------------------------------------------ create / dismiss
def create(conn, body):
    a = _errors()
    tid = body.get("id") or body.get("thread_id") or ""
    mode = body.get("mode") or "verbatim"
    if mode not in MODES:
        raise a.BadRequest("unknown mode: use 'verbatim' or 'summary'")
    if not tid:
        raise a.BadRequest("id is required")
    if not isinstance(tid, str) or not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", tid):
        raise a.NotFound("unknown session")
    th = _thread(conn, tid)
    if th is None:
        raise a.BadRequest("not a thread: it has no parent")
    provider = providers.for_session(conn, tid)
    p = provider.session_file_path(conn, tid)   # the latest reply is ingested, as GET /api/thread would
    if p and not conn.in_transaction:
        try:
            provider.ingest_session_file(conn, p)
        except OSError:
            pass
    if repo.activity(conn, tid)["running"]:
        raise a.BadRequest("the thread is still running")
    reply = last_reply(conn, tid)
    if not reply:
        raise a.BadRequest("nothing to merge yet")
    if mode == "verbatim":
        with db.write(conn):
            mid = conn.execute("""INSERT INTO merge (thread_session_id, parent_session_id, mode, status, text, words)
                                  VALUES (?, ?, 'verbatim', 'pending', ?, ?) RETURNING merge_id""",
                               (tid, th["parent"], reply, _words(reply))).fetchone()[0]
            replaced = _replace(conn, tid, mid)
        return _created(conn, mid, replaced)
    # summary: through the registry (docs/features/lean-fork.md), outside any transaction
    prefix = summarize.render_prefix(conn, tid, own_only=True)
    focus = summarize.Focus(selection=th["selection"], question=th["question"], role=th["role"], kind="merge")
    summ, model, native = summarize.summarizer(conn), summarize.summary_model(conn), str(uuid.uuid4())
    with db.write(conn):
        mid = conn.execute("""INSERT INTO merge (thread_session_id, parent_session_id, mode, status, summarizer, model,
                              native_session_id) VALUES (?, ?, 'summary', 'summarising', ?, ?, ?) RETURNING merge_id""",
                           (tid, th["parent"], summ.key, model, native)).fetchone()[0]
    try:
        s = summ.summarize(conn, prefix, focus, model=model, native_session_id=native)
        summarize.validate(s, prefix, kind="merge")
    except summarize.SummarizeError as ex:
        with db.write(conn):
            conn.execute("UPDATE merge SET status = 'failed', error = ? WHERE merge_id = ?", (str(ex)[:2000], mid))
        raise a.BadRequest(f"summarising failed: {ex}") from ex
    except BaseException as ex:
        with db.write(conn):
            conn.execute("UPDATE merge SET status = 'failed', error = ? WHERE merge_id = ?", (str(ex)[:2000], mid))
        raise
    text = s.text.strip()
    with db.write(conn):
        conn.execute("""UPDATE merge SET status = 'pending', text = ?, words = ?, model = coalesce(?, model), cost_usd = ?,
                        duration_ms = ? WHERE merge_id = ?""", (text, _words(text), s.model, s.cost_usd, s.duration_ms, mid))
        replaced = _replace(conn, tid, mid)
    return _created(conn, mid, replaced)


def _replace(conn, tid, mid):
    """A thread has at most one pending merge: the older one (if any) is dismissed. Returns its id."""
    old = db.one(conn, "SELECT max(merge_id) FROM merge WHERE thread_session_id = ? AND status = 'pending' AND merge_id <> ?",
                 tid, mid)
    conn.execute("""UPDATE merge SET status = 'dismissed', dismissed_at = ?
                    WHERE thread_session_id = ? AND status = 'pending' AND merge_id <> ?""", (db.now_iso(), tid, mid))
    return old


def _created(conn, mid, replaced):
    r = conn.execute("SELECT * FROM merge WHERE merge_id = ?", (mid,)).fetchone()
    return {"merge_id": mid, "thread_id": r["thread_session_id"], "parent_id": r["parent_session_id"], "mode": r["mode"],
            "status": r["status"], "text": r["text"], "words": r["words"], "summarizer": r["summarizer"],
            "model": r["model"], "cost_usd": r["cost_usd"], "replaced_merge_id": replaced}


def dismiss(conn, body):
    a = _errors()
    mid = body.get("merge_id")
    if mid is None:
        raise a.BadRequest("merge_id is required")
    if not isinstance(mid, int) or isinstance(mid, bool):
        raise a.BadRequest("merge_id must be an integer")
    with db.write(conn):
        st = db.one(conn, "SELECT status FROM merge WHERE merge_id = ?", mid)
        if st is None:
            raise a.NotFound("unknown merge")
        if st != "pending":
            raise a.BadRequest(f"merge is {st}")
        conn.execute("UPDATE merge SET status = 'dismissed', dismissed_at = ? WHERE merge_id = ?", (db.now_iso(), mid))
    return {"ok": True, "merge_id": mid, "status": "dismissed"}


# ------------------------------------------------------------------ delivery
def passage(selection):
    s = (selection or "").strip()
    return s if len(s) <= SELECTION_MAX else s[:SELECTION_MAX] + "…"


def compose(blocks, question):
    """The prompt: one block per merge (header, blank line, text, blank line, '---'), a blank line, the question."""
    parts = []
    for title, selection, text in blocks:
        sel = passage(selection)
        head = f'Findings merged from the thread "{title}"' + (f' (started from the passage: "{sel}")' if sel else "") + ":"
        parts.append(f"{head}\n\n{text}\n\n---")
    return "\n\n".join(parts + [question])


def take(conn, sid, question):
    """Inside the prompt's transaction: (composed prompt, [merge ids]) for every pending merge into sid."""
    rows = conn.execute("""SELECT merge_id, thread_session_id, text FROM merge WHERE parent_session_id = ? AND status = 'pending'
                           ORDER BY created_at, merge_id""", (sid,)).fetchall()
    if not rows:
        return question, []
    blocks = []
    for r in rows:
        th = _thread(conn, r["thread_session_id"]) or {}
        blocks.append((thread_title(conn, r["thread_session_id"]), th.get("selection", ""), r["text"]))
    return compose(blocks, question), [r["merge_id"] for r in rows]


def mark_used(conn, ids, prompt_id):
    if ids:
        conn.execute(f"""UPDATE merge SET status = 'used', used_at = ?, used_prompt_id = ?
                         WHERE status = 'pending' AND merge_id IN ({",".join("?" * len(ids))})""",
                     (db.now_iso(), prompt_id, *ids))


# ------------------------------------------------------------------ queries
def _merge_dict(conn, r):
    return {"merge_id": r["merge_id"], "thread_id": r["thread_session_id"], "thread_title": thread_title(conn, r["thread_session_id"]),
            "parent_id": r["parent_session_id"], "mode": r["mode"], "status": r["status"], "text": r["text"],
            "words": r["words"], "created_at": db.iso_to_epoch(r["created_at"]), "used_at": db.iso_to_epoch(r["used_at"]),
            "dismissed_at": db.iso_to_epoch(r["dismissed_at"]), "used_prompt_id": r["used_prompt_id"],
            "summarizer": r["summarizer"], "model": r["model"], "cost_usd": r["cost_usd"]}


def listing(conn, sid):
    """GET /api/merges: merges into sid (as parent), by status, newest first."""
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
        raise _errors().NotFound("unknown session")
    out = {"id": sid, "pending": [], "used": [], "dismissed": []}
    for r in conn.execute("""SELECT * FROM merge WHERE parent_session_id = ? AND status IN ('pending', 'used', 'dismissed')
                             ORDER BY created_at DESC, merge_id DESC""", (sid,)):
        out[r["status"]].append(_merge_dict(conn, r))
    return out


def pending(conn):
    """Every pending merge into an existing session, newest first."""
    return [_merge_dict(conn, r) for r in conn.execute("""SELECT m.* FROM merge m JOIN session s ON s.session_id = m.parent_session_id
                                                          WHERE m.status = 'pending' ORDER BY m.created_at DESC, m.merge_id DESC""")]


_STATE_SQL = """
SELECT s.session_id,
       (SELECT count(*) FROM merge m WHERE m.parent_session_id = s.session_id AND m.status = 'pending') AS pending,
       l.status AS last_status, l.parent_session_id AS last_parent, l.used_at AS last_used_at
FROM session s
LEFT JOIN merge l ON l.merge_id = (SELECT max(merge_id) FROM merge x WHERE x.thread_session_id = s.session_id
                                   AND x.status IN ('pending', 'used', 'dismissed'))"""


def _state(r):
    used = r["last_status"] == "used"
    return {"pending": r["pending"] or 0, "merged_into": r["last_parent"] if used else None,
            "merged_at": db.iso_to_epoch(r["last_used_at"]) if used else None}


def states(conn):
    """{session_id: merges object} for every session that has merges either way (others: NONE)."""
    return {r["session_id"]: _state(r) for r in conn.execute(_STATE_SQL + """
        WHERE s.session_id IN (SELECT parent_session_id FROM merge UNION SELECT thread_session_id FROM merge)""")}


def state(conn, sid):
    r = conn.execute(_STATE_SQL + " WHERE s.session_id = ?", (sid,)).fetchone()
    return _state(r) if r else dict(NONE)
