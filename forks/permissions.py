"""Permission approval (docs/features/permission-approval.md): requests, answers, "Always" rules.

  active_run, decide   a provider's adapter: insert a request of its run and wait for the answer
  settle          pending rows whose run ended or whose time is up get their final status; every read calls it
  answer, rules…  the HTTP API

Nothing here knows how a tool asks: a provider adds argv that makes its CLI ask (Provider.permission_argv) and an
adapter process that calls decide(). That process imports this module, so it only imports config, db and ids at the top.
"""
import json
import os
import re
import sqlite3
import time

from . import config, db
from .ids import is_session_id

DEFAULT_TIMEOUT_S = 300
POLL_S = 0.2
CANCEL_RETRY_S = 10
MAX_TIMEOUT_S = 3600
SUMMARY_MAX = 200
HISTORY_MAX = 100
DECISIONS = ("allow", "deny", "always")
SCOPES = ("session", "project")
NONE = {"pending": 0, "timed_out": 0, "denied": 0}
DENIED = "Denied in the app"
SHELL_SPECIAL = re.compile(r"[;&|`$()<>\n]")
PATH_KEYS = ("file_path", "notebook_path")   # as Claude Code's file tools name them
# programs that run whatever their arguments say: a prefix of one is close to "any command"
RUNNERS = frozenset("""sh bash zsh dash ksh fish env sudo doas xargs nohup time nice timeout watch exec eval command find
    python node deno bun ruby perl php osascript npx bunx uvx pipx ssh docker kubectl""".split())
RUN_ACTIVE = "SELECT run_id FROM run WHERE status IN ('starting', 'running', 'orphaned')"


def _errors():
    """The action layer's errors (BadRequest / NotFound / Conflict -> 400 / 404 / 409); actions imports this module."""
    from . import actions
    return actions


# ------------------------------------------------------------------ launch
def enabled(conn):
    return db.get_setting(conn, "permission_prompts", True) is not False


def timeout_s(conn):
    return db.get_setting(conn, "permission_timeout_s", DEFAULT_TIMEOUT_S)


def adapter_env():
    """What an adapter process needs to import forks and open this app's database, whatever its cwd is."""
    return {"PYTHONPATH": config.REPO_DIR, "CLAUDE_FORKS_HOME": os.path.abspath(config.app_home()),
            "CLAUDE_FORKS_DB": os.path.abspath(config.db_path())}


# ------------------------------------------------------------------ rules
def _prefix_matches(prefix, command):
    if not isinstance(command, str):
        return False
    command = command.strip()
    return (command == prefix or command.startswith(prefix + " ")) and not SHELL_SPECIAL.search(command)


def suggested_prefix(tool_name, tool_input):
    """The prefix the UI offers for an "Always" rule, or None when none is safe to offer."""
    command = tool_input.get("command")
    if tool_name != "Bash" or not isinstance(command, str) or SHELL_SPECIAL.search(command):
        return None
    words = command.split()
    if not words or "=" in words[0] or (len(words) > 1 and words[1].startswith("-")):
        return None
    if os.path.basename(words[0]).rstrip("0123456789.") in RUNNERS:   # python3.12 as python
        return None
    prefix = " ".join(words[:2])
    return prefix if _prefix_matches(prefix, command) else None


def _inside(directory, path):
    """Whether path, relative to directory unless absolute, is directory or below it, with symlinks resolved."""
    if not directory:
        return False
    full = os.path.join(directory, os.path.expanduser(path))
    try:
        top = os.path.realpath(directory)
        # `link/..` differs between the OS and a tool that shortens the path first: both readings must be inside
        return all(os.path.commonpath([top, os.path.realpath(p)]) == top for p in (full, os.path.normpath(full)))
    except ValueError:   # a NUL byte
        return False


def rule_applies(rule, session_id, directory, tool_name, tool_input):
    if rule["scope"] == "session":
        in_scope = rule["session_id"] == session_id
    else:
        in_scope = rule["directory"] == directory
    if not in_scope or rule["tool_name"] != tool_name:
        return False
    if rule["prefix"] is not None:
        return _prefix_matches(rule["prefix"], tool_input.get("command"))
    return all(_inside(directory, tool_input[k]) for k in PATH_KEYS if isinstance(tool_input.get(k), str))


def _create_rule(conn, request, scope, prefix):
    session_id = request["session_id"] if scope == "session" else None
    directory = request["cwd"] if scope == "project" else None
    key = (scope, session_id, directory, request["tool_name"], prefix)
    same = conn.execute("""SELECT * FROM permission_rule WHERE scope = ? AND session_id IS ? AND directory IS ?
                           AND tool_name = ? AND prefix IS ?""", key).fetchone()
    return same or conn.execute("""INSERT INTO permission_rule (scope, session_id, directory, tool_name, prefix,
                                   created_from_request_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                                (*key, request["request_id"], db.now_iso())).fetchone()


# ------------------------------------------------------------------ requests
REQUEST_SQL = """SELECT p.*, d.path AS cwd FROM permission_request p LEFT JOIN run r ON r.run_id = p.run_id
                 LEFT JOIN directory d ON d.directory_id = r.cwd_directory_id """


def settle(conn):
    """Cancelled wins over timed out: runs that ended are looked at first."""
    now = db.now_iso()
    if not db.one(conn, f"""SELECT 1 FROM permission_request WHERE status = 'pending'
                            AND (expires_at <= ? OR run_id NOT IN ({RUN_ACTIVE})) LIMIT 1""", now):
        return
    with db.write(conn):
        conn.execute(f"""UPDATE permission_request SET status = 'cancelled'
                         WHERE status = 'pending' AND run_id NOT IN ({RUN_ACTIVE})""")
        conn.execute("""UPDATE permission_request SET status = 'timed_out', decided_by = 'timeout'
                        WHERE status = 'pending' AND expires_at <= ?""", (now,))


def active_run(conn, session_id):
    """The session's one active run (unique index run_one_active_per_session): {run_id, session_id, cwd}, or None."""
    return conn.execute("""SELECT r.run_id, r.session_id, d.path AS cwd FROM run r
                           LEFT JOIN directory d ON d.directory_id = r.cwd_directory_id
                           WHERE r.session_id = ? AND r.status IN ('starting', 'running', 'orphaned')""",
                        (session_id,)).fetchone()


def ask(conn, run, tool_name, tool_input, tool_use_id):
    """Insert a request of a run: 'allowed' when a rule matches, else 'pending'. Returns its id."""
    with db.write(conn):
        rule = next((r for r in conn.execute("SELECT * FROM permission_rule ORDER BY rule_id")
                     if rule_applies(r, run["session_id"], run["cwd"], tool_name, tool_input)), None)
        limit, now = timeout_s(conn), time.time()
        created = db.now_iso(now)
        return conn.execute("""INSERT INTO permission_request (run_id, session_id, tool_name, tool_use_id, input_json, status,
                               decided_by, rule_id, timeout_s, created_at, expires_at, answered_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING request_id""",
                            (run["run_id"], run["session_id"], tool_name, tool_use_id, json.dumps(tool_input),
                             "allowed" if rule else "pending", "rule" if rule else None, rule["rule_id"] if rule else None,
                             limit, created, db.now_iso(now + limit), created if rule else None)).fetchone()[0]


def outcome(conn, request_id):
    """None while the request waits, else (allowed, deny message)."""
    settle(conn)
    return _recorded(conn, request_id)


def _recorded(conn, request_id):
    r = conn.execute("SELECT status, message, timeout_s FROM permission_request WHERE request_id = ?", (request_id,)).fetchone()
    status = r["status"] if r else "cancelled"
    if status == "pending":
        return None
    if status == "allowed":
        return True, None
    if status == "denied":
        return False, f"{DENIED}: {r['message']}" if r["message"] else f"{DENIED}."
    if status == "timed_out":
        return False, f"No answer in the app within {r['timeout_s']} s: denied."
    return False, "The run ended before the request was answered."


def _when_free(step, *args):
    """step(*args), repeated for as long as the database is busy."""
    while True:
        try:
            return step(*args)
        except sqlite3.OperationalError as e:
            if not db.is_busy(e):
                raise
        time.sleep(POLL_S)


def _cancel(request_id):
    """Cancel a request whose wait failed. Returns the outcome when it already had a final status, else None."""
    deadline = time.monotonic() + CANCEL_RETRY_S
    while (left := deadline - time.monotonic()) > 0:
        try:
            with db.connection() as conn:   # the caller's connection may be what failed
                conn.execute(f"PRAGMA busy_timeout = {int(left * 1000)}")
                if conn.execute("UPDATE permission_request SET status = 'cancelled' WHERE request_id = ? AND status = 'pending'",
                                (request_id,)).rowcount:
                    return None
                return _recorded(conn, request_id)
        except Exception:  # noqa: BLE001 - the caller raises the error that ended the wait
            time.sleep(POLL_S)
    return None


def decide(conn, run, tool_name, tool_input, tool_use_id=None):
    """Ask the user (or a rule) about a tool call of an active run and wait: (allowed, deny message or None).
    When it raises, the call must be denied: its request, if there is one, is cancelled."""
    request_id = _when_free(ask, conn, run, tool_name, tool_input, tool_use_id)
    try:
        while (result := _when_free(outcome, conn, request_id)) is None:
            time.sleep(POLL_S)
    except Exception:
        result = _cancel(request_id)
        if result is None:
            raise
    return result


# ------------------------------------------------------------------ JSON shapes
def summary(tool_name, tool_input):
    from .repo import _cap
    if tool_name == "Bash" and isinstance(tool_input.get("command"), str):
        text = tool_input["command"]
    elif isinstance(tool_input.get("file_path"), str):
        text = tool_input["file_path"]
    else:
        text = json.dumps(tool_input, separators=(",", ":"), ensure_ascii=False)
    return _cap(text, SUMMARY_MAX)


def _request_dicts(conn, rows):
    from .merge import thread_title
    titles = {}
    cwds = {i: db.one(conn, """SELECT d.path FROM run r JOIN directory d ON d.directory_id = r.cwd_directory_id
                               WHERE r.run_id = ?""", i) for i in {r["run_id"] for r in rows}}
    out = []
    for r in rows:
        sid, tool_input = r["session_id"], json.loads(r["input_json"])
        if sid not in titles:
            titles[sid] = thread_title(conn, sid)
        out.append({"request_id": r["request_id"], "session_id": sid, "session_title": titles[sid], "run_id": r["run_id"],
                    "cwd": cwds[r["run_id"]],
                    "tool_name": r["tool_name"], "tool_use_id": r["tool_use_id"], "input": tool_input,
                    "suggested_prefix": suggested_prefix(r["tool_name"], tool_input),
                    "summary": summary(r["tool_name"], tool_input), "status": r["status"], "decided_by": r["decided_by"],
                    "rule_id": r["rule_id"], "message": r["message"], "timeout_s": r["timeout_s"],
                    "created_at": db.iso_to_epoch(r["created_at"]), "expires_at": db.iso_to_epoch(r["expires_at"]),
                    "answered_at": db.iso_to_epoch(r["answered_at"])})
    return out


def _rule_dict(r):
    return {**dict(r), "created_at": db.iso_to_epoch(r["created_at"])}


def counts(conn, session_id=None):
    """{session_id: {pending, timed_out, denied}}; a session without requests is absent (NONE)."""
    settle(conn)
    where, args = ("WHERE session_id = ?", (session_id,)) if session_id else ("", ())
    return {r["session_id"]: {k: r[k] for k in NONE} for r in conn.execute(f"""
        WITH q AS (SELECT session_id, status, run_id = (SELECT run_id FROM run WHERE session_id = p.session_id
                              AND prompt_id IS NOT NULL ORDER BY started_at DESC, run_id DESC LIMIT 1) AS latest
                   FROM permission_request p {where})
        SELECT session_id, sum(status = 'pending') AS pending, coalesce(sum(status = 'timed_out' AND latest), 0) AS timed_out,
               coalesce(sum(status = 'denied' AND latest), 0) AS denied FROM q GROUP BY session_id""", args)}


def count(conn, session_id):
    return counts(conn, session_id).get(session_id) or dict(NONE)


# ------------------------------------------------------------------ GET /api/permissions, /api/permission/rules
def pending(conn):
    settle(conn)
    return {"pending": _request_dicts(conn, conn.execute(
        "SELECT * FROM permission_request WHERE status = 'pending' ORDER BY request_id").fetchall())}


def _known_session(conn, session_id):
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", session_id):
        raise _errors().NotFound("unknown session")


def for_session(conn, session_id):
    if not is_session_id(session_id):
        raise _errors().BadRequest("bad session id")
    _known_session(conn, session_id)
    settle(conn)
    waiting = conn.execute("""SELECT * FROM permission_request WHERE session_id = ? AND status = 'pending'
                              ORDER BY request_id""", (session_id,)).fetchall()
    history = conn.execute("""SELECT * FROM permission_request WHERE session_id = ? AND status <> 'pending'
                              ORDER BY request_id DESC LIMIT ?""", (session_id, HISTORY_MAX)).fetchall()
    return {"id": session_id, "pending": _request_dicts(conn, waiting), "history": _request_dicts(conn, history)}


def rules(conn, session_id=None):
    if session_id is None:
        rows = conn.execute("SELECT * FROM permission_rule ORDER BY rule_id DESC")
    else:
        _known_session(conn, session_id)
        rows = conn.execute("SELECT * FROM permission_rule WHERE session_id = ? OR directory = ? ORDER BY rule_id DESC",
                            (session_id, _errors().session_cwd(conn, session_id)))
    return {"rules": [_rule_dict(r) for r in rows]}


# ------------------------------------------------------------------ POST
def _id(body, key):
    value = body.get(key)
    if value is None:
        raise _errors().BadRequest(f"{key} is required")
    if not isinstance(value, int) or isinstance(value, bool):
        raise _errors().BadRequest(f"{key} must be an integer")
    return value


def answer(conn, body):
    a = _errors()
    request_id, decision = _id(body, "request_id"), body.get("decision")
    if decision not in DECISIONS:
        raise a.BadRequest("decision must be allow, deny or always")
    message = scope = prefix = None
    if decision == "deny":
        message = body.get("message")
        if message is not None and not isinstance(message, str):
            raise a.BadRequest("message must be a string")
        if message is not None and not message.strip():
            message = None
    if decision == "always":
        scope = "session" if body.get("scope") is None else body["scope"]
        if scope not in SCOPES:
            raise a.BadRequest("scope must be session or project")
        prefix = body.get("prefix")
        if prefix is not None:
            prefix = prefix.strip() if isinstance(prefix, str) else ""
            if not prefix:
                raise a.BadRequest("prefix must be a non-empty string")
    rule, also_allowed = None, []
    with db.write(conn):
        settle(conn)
        r = conn.execute(REQUEST_SQL + "WHERE p.request_id = ?", (request_id,)).fetchone()
        if r is None:
            raise a.NotFound("unknown request")
        if prefix is not None and r["tool_name"] != "Bash":
            raise a.BadRequest("prefix applies to Bash only")
        was_pending = r["status"] == "pending"
        if was_pending:
            if prefix is not None and not _prefix_matches(prefix, json.loads(r["input_json"]).get("command")):
                raise a.BadRequest("prefix does not match this command")
            if decision == "always":
                rule = _create_rule(conn, r, scope, prefix)
            now = db.now_iso()
            conn.execute("""UPDATE permission_request SET status = ?, decided_by = 'user', message = ?, rule_id = ?,
                            answered_at = ? WHERE request_id = ?""",
                         ("denied" if decision == "deny" else "allowed", message, rule["rule_id"] if rule else None, now, request_id))
            if rule:
                also_allowed = [o["request_id"] for o in conn.execute(
                    REQUEST_SQL + "WHERE p.status = 'pending' ORDER BY p.request_id").fetchall()
                    if rule_applies(rule, o["session_id"], o["cwd"], o["tool_name"], json.loads(o["input_json"]))]
                conn.executemany("""UPDATE permission_request SET status = 'allowed', decided_by = 'rule', rule_id = ?,
                                    answered_at = ? WHERE request_id = ?""", [(rule["rule_id"], now, i) for i in also_allowed])
    if not was_pending:   # raised after the commit: what settle() found stays written
        raise a.Conflict(f"request is {r['status']}")
    row = conn.execute("SELECT * FROM permission_request WHERE request_id = ?", (request_id,)).fetchone()
    return {"ok": True, "request": _request_dicts(conn, [row])[0], "rule": _rule_dict(rule) if rule else None,
            "also_allowed": also_allowed}


def delete_rule(conn, body):
    rule_id = _id(body, "rule_id")
    if not conn.execute("DELETE FROM permission_rule WHERE rule_id = ?", (rule_id,)).rowcount:
        raise _errors().NotFound("unknown rule")
    return {"ok": True, "rule_id": rule_id}


# ------------------------------------------------------------------ settings
def check_settings(body):
    a = _errors()
    if "permission_prompts" in body and not isinstance(body["permission_prompts"], bool):
        raise a.BadRequest("permission_prompts must be true or false")
    if "permission_timeout_s" in body:
        t = body["permission_timeout_s"]
        if not isinstance(t, int) or isinstance(t, bool) or not 1 <= t <= MAX_TIMEOUT_S:
            raise a.BadRequest(f"permission_timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}")
