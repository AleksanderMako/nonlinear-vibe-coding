"""Attention inbox (docs/features/attention-inbox.md): what needs the user, across all sessions.

  listing   GET /api/inbox
  dismiss   POST /api/inbox/dismiss
  start     at the server's start: the first time, dismisses the runs that ended before the inbox was in use

Computed on every read. _items finds every item with what counting and ordering need; the texts are filled in
(_fill) only for the items returned.
"""
import time

from . import commits, db, merge, permissions, present, providers, repo
from .ids import is_session_id

KINDS = ("approval", "failed", "denied", "merge", "finished", "unshipped")
RUN_KINDS = ("failed", "denied", "finished")
DISMISSABLE = (*RUN_KINDS, "unshipped")
WINDOW_S = 14 * 24 * 3600
MAX_ITEMS = 200
DETAIL_MAX = 200
FILES_MAX = 5
STARTED_KEY = "inbox_started"
JUST_ENDED_S = 10


def _actions():
    """The action layer (its errors give 400 / 404); imported late like in permissions and merge."""
    from . import actions
    return actions


# ------------------------------------------------------------------ the items of each source
def _item(kind, session_id, at, count=1, detail=""):
    return {"kind": kind, "session_id": session_id, "at": at, "count": count, "detail": detail, "files": []}


def _dismissable(kind, session_id, at_iso, count=1, detail=""):
    return {**_item(kind, session_id, db.iso_to_epoch(at_iso), count, detail), "at_iso": at_iso}


def _approvals(conn):
    by = {}
    for r in permissions.pending(conn)["pending"]:   # oldest first
        by.setdefault(r["session_id"], []).append(r)
    return [_item("approval", sid, rs[0]["created_at"], len(rs), f"{rs[0]['tool_name']}: {rs[0]['summary']}")
            for sid, rs in by.items()]


def _merges(conn):
    by = {}
    for m in merge.pending(conn):   # newest first
        by.setdefault(m["parent_id"], []).append(m)
    return [_item("merge", sid, ms[0]["created_at"], len(ms),
                  ", ".join(m["thread_title"] for m in ms)[:DETAIL_MAX]) for sid, ms in by.items()]


RUN_SQL = """
SELECT r.session_id, r.status, r.result_status, r.stderr, r.ended_at FROM run r
WHERE r.ended_at >= ? AND r.prompt_id IS NOT NULL AND r.status IN ('succeeded', 'failed', 'lost', 'killed', 'launch_failed')
  AND r.run_id = (SELECT x.run_id FROM run x WHERE x.session_id = r.session_id AND x.prompt_id IS NOT NULL
                  ORDER BY x.started_at DESC, x.run_id DESC LIMIT 1)
  AND NOT EXISTS (SELECT 1 FROM view_event v WHERE v.session_id = r.session_id AND v.viewed_at >= r.ended_at)"""


def _runs(conn, since):
    rows = conn.execute(RUN_SQL, (since,)).fetchall()
    # A run is marked ended just before its last transcript lines are ingested.
    just_ended = db.now_iso(time.time() - JUST_ENDED_S)
    providers.tail(conn, [r["session_id"] for r in rows if r["ended_at"] >= just_ended])
    out = []
    for r in rows:
        sid = r["session_id"]
        error = repo.run_error(r["status"], r["result_status"], r["stderr"])
        if error is not None:
            out.append(_dismissable("failed", sid, r["ended_at"], detail=error[:DETAIL_MAX]))
            continue
        denied, timed_out = repo.denials(conn, sid)["deniedCount"], permissions.count(conn, sid)["timed_out"]
        if denied + timed_out:
            out.append(_dismissable("denied", sid, r["ended_at"], denied + timed_out, f"{denied} denied, {timed_out} timed out"))
        else:
            out.append(_dismissable("finished", sid, r["ended_at"]))
    return out


def _unshipped(conn, since, in_work_tree):
    newest = commits.unshipped_since(conn, since, in_work_tree)
    skip = {r[0] for r in conn.execute(f"""SELECT session_id FROM run WHERE run_id IN ({permissions.RUN_ACTIVE})
                                           UNION SELECT session_id FROM v_session_label WHERE label = 'dead_end'""")}
    return [_dismissable("unshipped", sid, at) for sid, at in newest.items() if sid not in skip]


def _items(conn, in_work_tree):
    """Every item, in the inbox's order."""
    since = db.now_iso(time.time() - WINDOW_S)
    dismissed = {(r["session_id"], r["kind"]): db.iso_to_epoch(r["dismissed_at"])
                 for r in conn.execute("SELECT * FROM inbox_dismissal WHERE dismissed_at >= ?", (since,))}
    items = [i for i in _approvals(conn) + _merges(conn) + _runs(conn, since) + _unshipped(conn, since, in_work_tree)
             if dismissed.get((i["session_id"], i["kind"]), 0) < i["at"]]
    items.sort(key=lambda i: (KINDS.index(i["kind"]), -i["at"], i["session_id"]))
    return items


# ------------------------------------------------------------------ GET /api/inbox
def _fill(conn, item, in_work_tree):
    if item["kind"] == "finished":
        item["detail"] = repo.last_message(conn, item["session_id"])[0] or ""
    elif item["kind"] == "unshipped":
        edits = commits.unshipped(conn, item["session_id"], in_work_tree)["edits"]   # oldest first
        paths = list(dict.fromkeys(e["file_path"] for e in reversed(edits) if e["file_path"]))
        n, k = len(edits), len(paths)
        item.update(count=n, files=paths[:FILES_MAX],
                    detail=f"{n} edit{'' if n == 1 else 's'} in {k} file{'' if k == 1 else 's'} not in any commit")


def _sessions(conn, ids):
    """What the session list shows of these sessions; one without a transcript yet: its first prompt, its run's cwd."""
    marks = ",".join("?" * len(ids))
    out = {}
    for r in conn.execute(f"""SELECT l.session_id, l.title, l.origin, l.depth, l.cwd, l.root_session_id, l.parent_session_id,
                                     (SELECT question FROM app_prompt p WHERE p.session_id = l.session_id
                                       AND p.kind = 'new_session') AS question
                              FROM v_session_list l WHERE l.session_id IN ({marks})""", ids):
        cwd = r["cwd"] if r["title"] else _actions().session_cwd(conn, r["session_id"])
        title = repo.list_title(r["title"] or r["question"] or r["session_id"][:8], r["origin"], r["depth"])
        out[r["session_id"]] = {"root_id": r["root_session_id"], "parent_id": r["parent_session_id"], "title": title,
                                "project": present.project_label(cwd)}
    return out


def listing(conn):
    in_work_tree = commits.work_tree_test()
    items = _items(conn, in_work_tree)
    counts = dict.fromkeys(KINDS, 0)
    for i in items:
        counts[i["kind"]] += 1
    shown = items[:MAX_ITEMS]
    sessions = _sessions(conn, sorted({i["session_id"] for i in shown}))
    for i in shown:
        _fill(conn, i, in_work_tree)
    return {"count": len(items), "counts": counts,
            "items": [{"kind": i["kind"], "session_id": i["session_id"], **sessions[i["session_id"]], "at": i["at"],
                       "count": i["count"], "detail": i["detail"], "dismissable": i["kind"] in DISMISSABLE,
                       "files": i["files"]} for i in shown]}


# ------------------------------------------------------------------ dismissals
def _dismissals(conn, in_work_tree, now, kinds):
    """The dismissal rows of every item of these kinds."""
    # never earlier than the item, so one stamped after `now` goes too
    return [(i["session_id"], i["kind"], max(now, i["at_iso"])) for i in _items(conn, in_work_tree) if i["kind"] in kinds]


def _record(conn, rows):
    conn.executemany("INSERT OR REPLACE INTO inbox_dismissal (session_id, kind, dismissed_at) VALUES (?, ?, ?)", rows)


def start(conn):
    if db.get_setting(conn, STARTED_KEY) is not None:
        return
    now = db.now_iso()
    rows = _dismissals(conn, commits.work_tree_test(), now, RUN_KINDS)
    with db.write(conn):
        if db.get_setting(conn, STARTED_KEY) is None:   # else another process was first
            _record(conn, rows)
            db.set_setting(conn, STARTED_KEY, now)


# POST /api/inbox/dismiss
def dismiss(conn, body):
    a = _actions()
    in_work_tree = commits.work_tree_test()
    now = db.now_iso()
    if body.get("all") is True:
        rows = _dismissals(conn, in_work_tree, now, DISMISSABLE)
    else:
        sid, kind = body.get("session_id"), body.get("kind")
        if kind not in KINDS:
            raise a.BadRequest("kind must be one of " + ", ".join(DISMISSABLE))
        if kind not in DISMISSABLE:
            raise a.BadRequest("kind cannot be dismissed")
        if not is_session_id(sid):
            raise a.BadRequest("bad session id")
        if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
            raise a.NotFound("unknown session")
        rows = [(sid, kind, now)]
    with db.write(conn):
        _record(conn, rows)
    return {"ok": True, "count": len(_items(conn, in_work_tree))}


# ------------------------------------------------------------------ settings
def check_settings(body):
    if "inbox_notify" in body and not isinstance(body["inbox_notify"], bool):
        raise _actions().BadRequest("inbox_notify must be true or false")
