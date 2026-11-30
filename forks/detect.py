"""Fork detection (design §8.3 step 8, critique S5).

A session whose first main-thread native ids equal a prefix of another session's is a fork
of it (Claude Code's --fork-session, or copies made outside the app). Runs only after the
legacy import. Never overwrites a created_by = 'app' row.

Parent choice: among candidates sharing the session's first id, the one in which the last
shared id is its own line (not inherited from its own parent); ties by the longest shared
prefix. A pair of undetected sessions sharing a prefix is ordered by which one continued
first after the shared prefix (the parent's continuation predates the copy), and a
session that is entirely a prefix of the other is taken as the parent; cycles are refused.
"""
from . import db


def _main_entries(conn, sid):
    return conn.execute("""SELECT native_id, seq, native_type, timestamp, inherited FROM v_main_entry
                           WHERE session_id = ? ORDER BY seq""", (sid,)).fetchall()


def _ancestors(conn, sid):
    out, cur = set(), sid
    for _ in range(64):
        cur = db.one(conn, "SELECT parent_session_id FROM fork WHERE session_id = ?", cur)
        if not cur or cur in out:
            break
        out.add(cur)
    return out


def detect_forks(conn):
    """Insert fork(created_by='detected') rows; returns [(child, parent)]."""
    if db.get_setting(conn, "legacy_import_done") is None:
        return []
    rows = conn.execute("""
        WITH first AS (
            SELECT m.session_id, m.native_id FROM v_main_entry m
            JOIN (SELECT session_id, min(seq) AS s FROM v_main_entry GROUP BY session_id) f
              ON f.session_id = m.session_id AND f.s = m.seq
            WHERE m.session_id NOT IN (SELECT session_id FROM fork))
        SELECT DISTINCT first.session_id AS child, e.session_id AS cand
        FROM first JOIN v_main_entry e ON e.native_id = first.native_id AND e.session_id <> first.session_id""").fetchall()
    cands = {}
    for r in rows:
        cands.setdefault(r["child"], []).append(r["cand"])
    found = []
    cache = {}

    def entries(sid):
        if sid not in cache:
            cache[sid] = _main_entries(conn, sid)
        return cache[sid]

    for child, parents in sorted(cands.items()):
        ce = entries(child)
        best = None
        for cand in parents:
            pe = entries(cand)
            pmap = {e["native_id"]: e for e in pe}
            shared = 0
            for e in ce:
                if e["native_id"] in pmap:
                    shared += 1
                else:
                    break
            if shared == 0:
                continue
            last = pmap[ce[shared - 1]["native_id"]]
            child_rest = ce[shared:]
            if not child_rest:
                continue  # the child adds nothing: it is the parent (or a copy), not a fork
            last_pos = next(i for i, e in enumerate(pe) if e["native_id"] == last["native_id"])
            parent_rest = pe[last_pos + 1:]
            if parent_rest and parent_rest[0]["timestamp"] > child_rest[0]["timestamp"]:
                continue  # the candidate continued later than the child: the candidate is the copy
            key = (1 if not last["inherited"] else 0, shared)
            if best is None or key > best[0]:
                best = (key, cand, last, ce[shared - 1])
        if best is None:
            continue
        _, parent, last, child_last = best
        if child in _ancestors(conn, parent) or parent == child:
            continue
        cut_seq = last["seq"]
        inherited = min(child_last["seq"] + 1, cut_seq + 1)
        role = last["native_type"] if last["native_type"] in ("user", "assistant") else None
        with db.write(conn):
            if db.one(conn, "SELECT 1 FROM fork WHERE session_id = ?", child):
                continue
            conn.execute("""INSERT INTO fork (session_id, parent_session_id, cut_native_id, cut_seq, cut_role,
                            inherited_until_seq, created_by) VALUES (?, ?, ?, ?, ?, ?, 'detected')""",
                         (child, parent, last["native_id"], cut_seq, role, max(1, inherited)))
        found.append((child, parent))
    return found
