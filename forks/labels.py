"""Outcome labels: open / adopted / dead_end on any session (docs/features/outcome-labels.md).

  set_label   POST /api/label: one session_label_event (set_by 'user'); with dead_end, the thread's pending
              merges are dismissed in the same transaction.
  detail      GET /api/label: the label, the effective outcome, the nearest dead-end ancestor, the history.
  Outcomes    the label / outcome / outcome_inherited objects and thread_outcomes counts for many sessions at
              once (two queries: v_session_label and fork), used by repo for list rows, tree nodes and chips.
  auto_adopt  called by actions.ask inside the prompt's transaction, after merge.mark_used: each used merge's
              thread becomes 'adopted' (set_by 'auto') unless the user labelled it.
"""
from . import db
from .providers.claude_code import paths

LABELS = ("adopted", "dead_end", "open")
NOTE_MAX = 500
LABEL_ERROR = "label must be one of adopted, dead_end, open"
NOTE_ERROR = f"note must be a string of at most {NOTE_MAX} characters"


def _errors():
    """The action layer's errors (BadRequest / NotFound -> 400 / 404); imported late, actions imports this module."""
    from . import actions
    return actions


def label_obj(r):
    """The label object of a v_session_label row, or None (no event, or the latest is 'open')."""
    if r is None or r["label"] == "open":
        return None
    return {"value": r["label"], "note": r["note"], "set_by": r["set_by"], "set_at": db.iso_to_epoch(r["set_at"])}


class Outcomes:
    """Effective outcomes of every session, from the latest label events and the fork parents."""

    def __init__(self, conn):
        self.latest = {r["session_id"]: r for r in conn.execute("SELECT * FROM v_session_label")}
        self.parent, self.kids = {}, {}
        for sid, parent in conn.execute("SELECT session_id, parent_session_id FROM fork"):
            self.parent[sid] = parent
            self.kids.setdefault(parent, []).append(sid)
        self._memo = {}

    def dead_ancestor(self, sid):
        """The nearest ancestor whose own label is dead_end, or None."""
        p, seen = self.parent.get(sid), {sid}
        while p and p not in seen:
            seen.add(p)
            r = self.latest.get(p)
            if r is not None and r["label"] == "dead_end":
                return p
            p = self.parent.get(p)
        return None

    def of(self, sid):
        """{"label", "outcome", "outcome_inherited"} of a session (a fresh dict)."""
        if sid not in self._memo:
            own = label_obj(self.latest.get(sid))
            if own:
                self._memo[sid] = (own, own["value"], False)
            elif self.dead_ancestor(sid):
                self._memo[sid] = (None, "dead_end", True)
            else:
                self._memo[sid] = (None, "open", False)
        own, outcome, inherited = self._memo[sid]
        return {"label": dict(own) if own else None, "outcome": outcome, "outcome_inherited": inherited}

    def outcome(self, sid):
        return self.of(sid)["outcome"]

    def thread_outcomes(self, sid):
        """Counts of the session's direct children by effective outcome."""
        out = {"open": 0, "adopted": 0, "dead_end": 0}
        for k in self.kids.get(sid, []):
            out[self.outcome(k)] += 1
        return out


def _check_id(conn, sid):
    a = _errors()
    if not isinstance(sid, str) or not paths.UUID_RE.match(sid):
        raise a.BadRequest("id is required")
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
        raise a.NotFound("unknown session")
    return sid


def _event_dict(r):
    return {"event_id": r["event_id"], "label": r["label"], "note": r["note"], "set_by": r["set_by"],
            "reason": r["reason"], "merge_id": r["merge_id"], "set_at": db.iso_to_epoch(r["set_at"])}


# ------------------------------------------------------------------ POST / GET /api/label
def set_label(conn, body):
    a = _errors()
    sid = _check_id(conn, body.get("id"))
    label = body.get("label")
    if not isinstance(label, str) or label not in LABELS:
        raise a.BadRequest(LABEL_ERROR)
    note = None
    if "note" in body:
        if not isinstance(body["note"], str):
            raise a.BadRequest(NOTE_ERROR)
        note = body["note"].strip()
        if len(note) > NOTE_MAX:
            raise a.BadRequest(NOTE_ERROR)
    if not note or label == "open":
        note = None
    with db.write(conn):
        previous = Outcomes(conn).outcome(sid)
        event_id = conn.execute("""INSERT INTO session_label_event (session_id, label, note, set_by)
                                   VALUES (?, ?, ?, 'user') RETURNING event_id""", (sid, label, note)).fetchone()[0]
        dismissed = []
        if label == "dead_end":   # rule 5: nothing of a dead end is sent to the parent later
            dismissed = [r[0] for r in conn.execute("""SELECT merge_id FROM merge WHERE thread_session_id = ?
                                                       AND status = 'pending' ORDER BY merge_id""", (sid,))]
            if dismissed:
                conn.execute(f"""UPDATE merge SET status = 'dismissed', dismissed_at = ?
                                 WHERE merge_id IN ({",".join("?" * len(dismissed))})""", (db.now_iso(), *dismissed))
    return {"ok": True, "id": sid, **Outcomes(conn).of(sid), "previous": previous, "event_id": event_id,
            "dismissed_merges": dismissed}


def detail(conn, sid):
    sid = _check_id(conn, sid)
    oc = Outcomes(conn)
    out = {"id": sid, **oc.of(sid)}
    out["inherited_from"] = oc.dead_ancestor(sid) if out["outcome_inherited"] else None
    out["history"] = [_event_dict(r) for r in conn.execute(
        "SELECT * FROM session_label_event WHERE session_id = ? ORDER BY event_id DESC", (sid,))]
    return out


# ------------------------------------------------------------------ merge hook (rule 4)
def auto_adopt(conn, merge_ids):
    """Inside the prompt's transaction: each used merge's thread gets an auto 'adopted' event, unless its latest
    event was made by the user (and is not 'open'). Returns the new event ids."""
    out = []
    for mid in merge_ids or []:
        tid = db.one(conn, "SELECT thread_session_id FROM merge WHERE merge_id = ?", mid)
        if tid is None:
            continue
        last = conn.execute("SELECT label, set_by FROM v_session_label WHERE session_id = ?", (tid,)).fetchone()
        if last is not None and last["label"] != "open" and last["set_by"] != "auto":
            continue
        out.append(conn.execute("""INSERT INTO session_label_event (session_id, label, set_by, reason, merge_id)
                                   VALUES (?, 'adopted', 'auto', 'merge_used', ?) RETURNING event_id""",
                                (tid, mid)).fetchone()[0])
    return out
