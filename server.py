"""Backend for the Claude session fork UI: a thin HTTP layer over the SQLite model.

Coding-tool transcripts are ingested into the database by the providers (forks/providers/, one package per
tool, reached only through the registry forks.providers), and every endpoint is a query over that model
(forks/repo.py) or an action that writes it (forks/actions.py). See docs/data-model/03-design-final.md.

    .venv/bin/python server.py [--port 8765]
"""
import json
import os
import re
import signal
import socket
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from forks import actions, commits, db, inbox, labels, merge, permissions, providers, repo, summarize
from forks.ids import is_session_id
from forks.service import Service

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
SHA_RE = re.compile(r"^/api/attachment/([0-9a-f]{64})$")
SETTING_KEYS = {"default_model", "default_preset", "default_launch", "ui_defaults_migrated", "index_tool_output",
                "context_windows",   # {"<model name or substring>": tokens, "default": tokens} or null (built-in windows)
                "lean_summarizer", "lean_summary_model",   # docs/features/lean-fork.md: registry key / model, or null
                "default_provider",                        # docs/features/provider-interface.md: a registered key, or null
                "permission_prompts", "permission_timeout_s",   # docs/features/permission-approval.md
                "inbox_notify"}                                  # docs/features/attention-inbox.md

SERVICE = None


def _tail(conn, session_id):
    """Pick up lines appended since the last scan before answering (live tail)."""
    try:
        provider = providers.for_session(conn, session_id)
    except (LookupError, KeyError):
        return
    p = provider.session_file_path(conn, session_id)
    if p and os.path.isfile(p) and provider.is_transcript_path(p):
        provider.ingest_session_file(conn, p)


def _session_id_from(conn, q):
    sid = q.get("id", [""])[0]
    path = q.get("path", [""])[0]
    if path:
        sid = actions.session_from_path(conn, path)
    if not sid or not is_session_id(sid):
        raise actions.BadRequest("bad session id")
    return sid


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC_DIR, **kw)

    def log_message(self, *a):
        pass

    def send_json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_bytes(self, data, ctype, cache="max-age=3600"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    # -------------------------------------------------------------- who may ask (04-interface.md §2)
    def parse_request(self):
        """Refuse foreign hosts and origins here: every method passes through before its do_* runs."""
        if not super().parse_request():
            return False
        error = self._refusal()
        if error:
            self.send_json({"error": error}, 403)
            self._discard_body()
        return not error

    def _refusal(self):
        port = self.server.server_address[1]
        allowed = {f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")}
        hosts = self.headers.get_all("Host") if self.headers else None   # HTTP/0.9: headers is a plain {}
        if not hosts or any(h.strip().lower() not in allowed for h in hosts):
            return "host not allowed"
        if self.command not in ("GET", "HEAD"):
            origins = {f"http://{h}" for h in allowed}
            if any(o.strip().lower() not in origins for o in self.headers.get_all("Origin", [])):
                return "cross-origin request refused"
        return None

    def _discard_body(self):
        """Closing with unread input resets the connection, and the client may then never see the 403."""
        deadline = time.monotonic() + 2
        try:
            self.connection.shutdown(socket.SHUT_WR)
            while (left := deadline - time.monotonic()) > 0:
                self.connection.settimeout(left)
                if not self.connection.recv(65536):
                    break
        except OSError:
            pass

    def _guard(self, fn):
        try:
            return fn()
        except (actions.BadRequest, commits.BadRequest) as e:
            return self.send_json({"error": str(e)}, 400)
        except commits.Ambiguous as e:
            return self.send_json({"error": str(e), "candidates": e.candidates}, 409)
        except actions.Conflict as e:
            return self.send_json({"error": str(e)}, 409)
        except (actions.NotFound, repo.NotFound, commits.NotFound) as e:
            return self.send_json({"error": str(e.args[0] if e.args else e)}, 404)
        except ValueError as e:  # input validation (models, images, presets)
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001 - surface errors to the UI
            return self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    # -------------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not u.path.startswith("/api/"):
            if u.path == "/":
                self.path = "/index.html"
            return super().do_GET()
        return self._guard(lambda: self._get(u, q))

    def _get(self, u, q):
        with db.connection() as conn:
            if u.path == "/api/sessions":
                return self.send_json(repo.list_sessions(conn))
            if u.path == "/api/session":
                sid = _session_id_from(conn, q)
                if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
                    provider, p = providers.find_transcript(sid)
                    if not p:
                        raise actions.NotFound("unknown session")
                    provider.ingest_session_file(conn, p)
                    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
                        raise actions.NotFound("session transcript is unavailable")
                _tail(conn, sid)
                return self.send_json(repo.session_view(conn, sid))
            if u.path == "/api/thread":
                sid = q.get("id", [""])[0]
                if not is_session_id(sid):
                    raise actions.NotFound("unknown fork")
                _tail(conn, sid)
                return self.send_json(repo.thread_view(conn, sid))
            if u.path == "/api/fork/estimate":   # docs/features/lean-fork.md: what a fork at this cut would inherit
                sid = _session_id_from(conn, q)
                try:
                    line = int(q.get("line", [""])[0])
                except ValueError:
                    raise actions.BadRequest("line is required") from None
                if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
                    raise actions.NotFound("unknown session")
                return self.send_json(summarize.estimate(conn, sid, line))
            if u.path == "/api/tree":
                sid = q.get("id", [""])[0]
                if not sid:
                    raise actions.BadRequest("id is required")
                if not is_session_id(sid):
                    raise actions.NotFound("unknown session")
                fam = repo.tree(conn, sid)
                # live tail of running nodes (like /api/session and /api/thread) and of forks whose copied
                # transcript is not ingested yet, so a new fork shows the same in the tree and in /api/sessions
                running = [n["id"] for n in fam["nodes"] if n["running"] or not n["message_count"]]
                if running:
                    providers.tail(conn, running)
                    fam = repo.tree(conn, sid)
                return self.send_json(fam)
            if u.path == "/api/file":
                path = q.get("path", [""])[0]
                media_type = providers.servable_image(path) if path else None
                if not media_type:
                    return self.send_json({"error": "not found"}, 404)
                with open(os.path.realpath(path), "rb") as f:
                    data = f.read()
                return self.send_bytes(data, media_type)
            m = SHA_RE.match(u.path)
            if m:
                row = repo.attachment(conn, m.group(1))
                if row is None or row["content"] is None:
                    return self.send_json({"error": "not found"}, 404)
                return self.send_bytes(bytes(row["content"]), row["media_type"], cache="max-age=31536000, immutable")
            if u.path == "/api/search":   # docs/features/search-recall.md
                family = q.get("family", [""])[0] or None
                if family and not is_session_id(family):
                    raise actions.BadRequest("family must be a session id")
                sort = q.get("sort", ["rank"])[0] or "rank"
                if sort not in repo.SEARCH_SORTS:
                    raise actions.BadRequest("sort must be rank, oldest or newest")
                kinds = [k for k in (q.get("kinds", [""])[0] or "").split(",") if k] or None
                log = {"instance_id": SERVICE.instance.instance_id if SERVICE and SERVICE.instance else None} \
                    if q.get("log", ["1"])[0] not in ("0", "false") else None
                return self.send_json(repo.search(conn, q.get("q", [""])[0], int(q.get("limit", ["50"])[0]),
                                                  family=family, sort=sort, kinds=kinds, log=log))
            if u.path == "/api/health":
                h = repo.health(conn, full=q.get("full", ["0"])[0] in ("1", "true"))
                h["instance_id"] = SERVICE.instance.instance_id if SERVICE and SERVICE.instance else None
                h["scheduler_error"] = SERVICE.scheduler.last_error if SERVICE and SERVICE.scheduler else None
                h["startup"] = SERVICE.startup if SERVICE else None
                h["providers"] = {"loaded": providers.keys(), "errors": providers.errors()}
                return self.send_json(h)
            if u.path == "/api/providers":   # docs/features/provider-interface.md
                return self.send_json(providers.describe(conn))
            if u.path == "/api/commits":   # docs/features/commit-link.md
                if q.get("sha", [""])[0]:
                    return self.send_json(commits.by_sha(conn, q["sha"][0]))
                for key, fn in (("session", commits.session_commits), ("unshipped", commits.unshipped)):
                    sid = q.get(key, [""])[0]
                    if sid:
                        if not is_session_id(sid):
                            raise actions.NotFound("unknown session")
                        return self.send_json(fn(conn, sid))
                raise actions.BadRequest("one of session, sha or unshipped is required")
            if u.path == "/api/merges":   # docs/features/merge-back.md: merges into a session
                return self.send_json(merge.listing(conn, _session_id_from(conn, q)))
            if u.path == "/api/label":    # docs/features/outcome-labels.md
                return self.send_json(labels.detail(conn, q.get("id", [""])[0]))
            if u.path in ("/api/permissions", "/api/permission/rules"):   # docs/features/permission-approval.md
                sid = parse_qs(u.query, keep_blank_values=True).get("session", [None])[0]
                if u.path == "/api/permission/rules":
                    return self.send_json(permissions.rules(conn, sid))
                return self.send_json(permissions.pending(conn) if sid is None else permissions.for_session(conn, sid))
            if u.path == "/api/inbox":   # docs/features/attention-inbox.md
                return self.send_json(inbox.listing(conn))
            if u.path == "/api/costs":
                return self.send_json(repo.costs(conn, _session_id_from(conn, q)))
            if u.path == "/api/runs":
                rid = q.get("run_id", [None])[0]
                sid = q.get("session_id", [None])[0] or q.get("id", [None])[0]
                return self.send_json(repo.runs_for(conn, session_id=sid, run_id=int(rid) if rid else None))
            if u.path == "/api/settings":
                return self.send_json({r["key"]: json.loads(r["value_json"])
                                       for r in conn.execute("SELECT key, value_json FROM app_setting")})
            if u.path == "/api/directories":
                return self.send_json(repo.directories(conn))
        return self.send_json({"error": "not found"}, 404)

    # -------------------------------------------------------------- POST
    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send_json({"error": "invalid JSON body"}, 400)
        return self._guard(lambda: self._post(u, body))

    def _post(self, u, body):
        if u.path == "/api/commits":   # docs/features/commit-link.md: a hook delivery
            with db.connection() as conn:
                return self.send_json(commits.receive(conn, body))
        if u.path == "/api/commits/scan":
            with db.connection() as conn:
                return self.send_json(commits.scan_now(conn))
        mgr = SERVICE.runs
        with db.connection() as conn:
            if u.path == "/api/fork":
                return self.send_json(actions.fork(conn, mgr, body))
            if u.path == "/api/new":
                return self.send_json(actions.new_session(conn, mgr, body))
            if u.path == "/api/continue":
                return self.send_json(actions.ask(conn, mgr, body, "continue"))
            if u.path == "/api/thread/ask":
                return self.send_json(actions.ask(conn, mgr, body, "thread_follow_up"))
            if u.path == "/api/merge":    # docs/features/merge-back.md
                return self.send_json(merge.create(conn, body))
            if u.path == "/api/merge/dismiss":
                return self.send_json(merge.dismiss(conn, body))
            if u.path == "/api/label":    # docs/features/outcome-labels.md
                return self.send_json(labels.set_label(conn, body))
            if u.path == "/api/permission/answer":   # docs/features/permission-approval.md
                return self.send_json(permissions.answer(conn, body))
            if u.path == "/api/permission/rule/delete":
                return self.send_json(permissions.delete_rule(conn, body))
            if u.path == "/api/inbox/dismiss":   # docs/features/attention-inbox.md
                return self.send_json(inbox.dismiss(conn, body))
            if u.path == "/api/thread/open":
                return self.send_json(actions.open_in_terminal(conn, mgr, body))
            if u.path == "/api/search/pick":   # docs/features/search-recall.md: a hit was opened
                if not body.get("search_id") or not body.get("session_id"):
                    raise actions.BadRequest("search_id and session_id are required")
                return self.send_json(repo.search_pick(conn, body["search_id"], body["session_id"],
                                                       body.get("uuid"), body.get("rank")))
            if u.path == "/api/view":
                iid = SERVICE.instance.instance_id if SERVICE and SERVICE.instance else None
                return self.send_json(actions.record_view(conn, body, iid))
            if u.path == "/api/ingest":
                stats = SERVICE.scheduler.sweep_once(conn)
                return self.send_json({"ok": True, "stats": stats})
            if u.path == "/api/backup":
                return self.send_json({"ok": True, **db.backup(conn)})
            if u.path == "/api/settings":
                unknown = set(body) - SETTING_KEYS
                if unknown:
                    raise actions.BadRequest("unknown setting: " + ", ".join(sorted(unknown)))
                cw = body.get("context_windows")
                if cw is not None and not (isinstance(cw, dict) and all(isinstance(k, str) and isinstance(v, int)
                                                                       and not isinstance(v, bool) and v > 0 for k, v in cw.items())):
                    raise actions.BadRequest("context_windows must be {\"<model name or substring>\": <tokens>, ...} or null")
                lk = body.get("lean_summarizer")
                if lk is not None and lk not in summarize.REGISTRY:
                    raise actions.BadRequest("lean_summarizer must be one of " + ", ".join(sorted(summarize.REGISTRY)) + ", or null")
                lm = body.get("lean_summary_model")
                if lm is not None and not (isinstance(lm, str) and lm and summarize.runner_model_ok(lm)):
                    raise actions.BadRequest("lean_summary_model must be a model name or null")
                dp = body.get("default_provider")
                if dp is not None and (not isinstance(dp, str) or dp not in providers.keys()):
                    raise actions.BadRequest("default_provider must be one of " + ", ".join(providers.keys()) + ", or null")
                permissions.check_settings(body)
                inbox.check_settings(body)
                for k, v in body.items():
                    db.set_setting(conn, k, v)
                out = {"ok": True}
                if "index_tool_output" in body:  # backfill (or remove) tool output already ingested, for every provider
                    by = {p.key: p.maintain_search_docs(conn) for p in providers.providers()}
                    first = by[providers.keys()[0]] or {}
                    out["search_maintenance"] = {**(first if isinstance(first, dict) else {}), "by_provider": by}
                return self.send_json(out)
        return self.send_json({"error": "not found"}, 404)


def serve(port=0, entrypoint="server.py"):
    """Start the app service (recovery, migrations, instance, legacy import, scheduler) and bind HTTP."""
    global SERVICE
    if SERVICE is None:
        SERVICE = Service(entrypoint).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    SERVICE.set_port(httpd.server_address[1])
    return httpd


def main(argv):
    port = 8765
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))  # clean shutdown: instance marked stopped
    httpd = serve(port)
    print(f"http://127.0.0.1:{httpd.server_address[1]}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SERVICE.stop()


if __name__ == "__main__":
    main(sys.argv[1:])
