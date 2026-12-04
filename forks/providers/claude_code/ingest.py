"""Claude Code adapter, ingester side (design §8.3).

Reads ~/.claude (or $CLAUDE_FORKS_CLAUDE_DIR) strictly read-only:
projects/<enc>/<session>.jsonl, subagents, sessions-index.json, history.jsonl, paste-cache,
settings files, CLAUDE.md and memory files, sessions/<pid>.json process locks, and the
scratch images that image markers point at.
"""
import base64
import binascii
import calendar
import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time

import psutil

from ... import db
from ...ingest import files
from . import paths

PROVIDER = "claude_code"
# An unclosed tag (a model echoing one) is stripped to the end of the text.
REMINDER_RE = re.compile(r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.S)
MARKER_RE = re.compile(r"\[Image(?: #(\d+))?: source: ([^\]]+?\.(?:png|jpe?g|gif|webp))\]", re.I)
COMMAND_RE = re.compile(r"\s*<(command-name|command-message|command-args|local-command-stdout|local-command-stderr|local-command-caveat|bash-input|bash-stdout|bash-stderr)>")
MAX_IMAGE_BYTES = 25 * 1024 * 1024

# Native keys mapped to cc_entry columns.
CC_ENTRY_KEYS = {"version": "cc_version", "entrypoint": "entrypoint", "userType": "user_type",
                 "isSidechain": "is_sidechain", "isMeta": "is_meta",
                 "isVisibleInTranscriptOnly": "is_visible_in_transcript_only", "permissionMode": "permission_mode",
                 "promptSource": "prompt_source", "turnOrigin": "turn_origin", "apiBlockIndex": "api_block_index",
                 "thinkingDurationMs": "thinking_duration_ms", "durationMs": "duration_ms", "level": "level",
                 "session_id": "origin_session_id", "agentId": "agent_id", "slug": "slug",
                 "sourceToolAssistantUUID": "source_tool_assistant_uuid"}
CC_ENTRY_INT = {"api_block_index", "thinking_duration_ms", "duration_ms"}
CC_ENTRY_BOOL = {"is_sidechain", "is_meta", "is_visible_in_transcript_only"}
# Native keys mapped to core columns (or consumed otherwise); everything else goes to extra_json.
CORE_KEYS = {"uuid", "parentUuid", "logicalParentUuid", "type", "subtype", "timestamp", "cwd", "gitBranch", "sessionId",
             "promptId", "message", "content", "attachment", "compactMetadata", "origin", "requestId", "requestedModel",
             "effort", "isApiErrorMessage", "apiError", "apiErrorStatus", "error", "errorDetails", "isCompactSummary",
             "permissionDecision", "toolDenialKind", "hookInfos", "commandRun"}
STATE_LINES = {"mode", "permission-mode", "last-prompt", "tools-used", "session-owner", "atis-latch"}
BLOCK_TYPES = {"text": "text", "thinking": "thinking", "redacted_thinking": "redacted_thinking",
               "tool_use": "tool_call", "server_tool_use": "server_tool_call", "tool_result": "tool_result",
               "tool_reference": "tool_reference", "image": "image", "document": "document"}
SECRET_KEY_RE = re.compile(r"(token|secret|password|passwd|api[_-]?key|auth|credential|cookie)", re.I)


# ------------------------------------------------------------------ small coercions (STRICT tables)
def as_int(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(round(v))
    if isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
        return int(v)
    return None


def as_nonneg(v):
    v = as_int(v)
    return v if v is not None and v >= 0 else 0


def as_text(v):
    if v is None or isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


def as_bool(v):
    return 1 if v else 0


def as_real(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def jdump(v):
    return json.dumps(v, ensure_ascii=False, default=str)


def ms_to_iso(ms):
    ms = as_real(ms)
    return db.now_iso(ms / 1000) if ms is not None else None


def clean_text(text):
    """Display/search cleaning: provider boilerplate removed (design §6.7)."""
    return re.sub(r"[ \t]+\n", "\n", REMINDER_RE.sub("", text or "")).strip()


def redact(obj):
    """Settings may carry credentials (env, MCP headers): never copied."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "env" and isinstance(v, dict):
                out[k] = {kk: "<redacted>" for kk in v}
            elif SECRET_KEY_RE.search(str(k)) and not isinstance(v, (dict, list, bool)) and v is not None:
                out[k] = "<redacted>"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def command_prompt(text):
    """'<command-name>/review</command-name><command-args>PR 42</command-args>' -> '/review PR 42'."""
    m = re.search(r"<command-name>(.*?)</command-name>", text or "", re.S)
    if not m:
        return None
    a = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
    out = (m.group(1).strip() + (" " + a.group(1).strip() if a and a.group(1).strip() else "")).strip()
    return out or None


def classify(o, blocks, thread_key):
    """Core role of an entry line (design §5.3)."""
    t = o.get("type")
    if t == "assistant":
        return "assistant"
    if t == "system":
        return "system"
    if t == "attachment":
        return "context"
    if t != "user":
        return "other"
    if o.get("isCompactSummary"):
        return "compact_summary"
    if blocks and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return "tool_result"
    if o.get("isMeta"):
        return "meta"
    first = blocks[0] if blocks and isinstance(blocks[0], dict) else {}
    txt = first.get("text", "") if isinstance(first.get("text"), str) else ""
    if o.get("turnOrigin") in ("task_notification", "peer") or txt.lstrip().startswith("<task-notification>"):
        return "task_notification"
    if COMMAND_RE.match(txt):
        return "command"
    return "subagent_prompt" if thread_key else "human"


def model_family(name):
    if name == "<synthetic>":
        return "synthetic"
    for fam in ("opus", "sonnet", "haiku", "fable"):
        if fam in name:
            return fam
    return None


def proc_start_matches(pid, proc_start):
    """Is pid alive and (when Claude recorded it) the same process that wrote the lock?"""
    try:
        p = psutil.Process(pid)
        created = p.create_time()
    except (psutil.Error, ValueError, OverflowError):
        return False
    if not proc_start:
        return True
    try:
        parsed = time.strptime(proc_start, "%a %b %d %H:%M:%S %Y")
    except (ValueError, OverflowError):
        return True
    # Claude Code records procStart as a UTC ctime string; accept local time too, to be tolerant.
    return any(abs(created - t) < 3 for t in (calendar.timegm(parsed), time.mktime(parsed)))


def git_info(path):
    def run(*args):
        try:
            r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    top = run("rev-parse", "--show-toplevel")
    if not top:
        return None
    common = run("rev-parse", "--path-format=absolute", "--git-common-dir")
    gitdir = run("rev-parse", "--path-format=absolute", "--git-dir")
    origin = run("config", "--get", "remote.origin.url")
    slug = None
    if origin:
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", origin)
        slug = m.group(1) if m else None
    return {"toplevel": top, "common_dir": os.path.realpath(common) if common else None,
            "is_worktree": int(bool(common and gitdir and os.path.realpath(common) != os.path.realpath(gitdir))),
            "origin": origin, "slug": slug}


def upsert_git_repo(conn, mid, info):
    """The git_repo row of a git_info() result (created or refreshed); its id."""
    conn.execute("""INSERT INTO git_repo (machine_id, common_dir, origin_url, github_slug, checked_at) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (machine_id, common_dir) DO UPDATE SET origin_url = excluded.origin_url,
                      github_slug = excluded.github_slug, checked_at = excluded.checked_at""",
                 (mid, info["common_dir"], info["origin"], info["slug"], db.now_iso()))
    return db.one(conn, "SELECT git_repo_id FROM git_repo WHERE machine_id = ? AND common_dir = ?", mid, info["common_dir"])


def check_directory(conn, mid, directory_id, path):
    """git rev-parse for one directory row: its repo, toplevel, worktree flag (used by the derived pass and by
    forks/commits.py for directories a new Bash call ran in before the next full scan checked them)."""
    exists = os.path.isdir(path)
    info = git_info(path) if exists else None
    with db.write(conn):
        repo_id = None
        if info and info["common_dir"]:
            repo_id = upsert_git_repo(conn, mid, info)
        conn.execute("""UPDATE directory SET git_repo_id = ?, git_toplevel = ?, is_worktree = ?, exists_on_disk = ?, checked_at = ?
                        WHERE directory_id = ?""",
                     (repo_id, info["toplevel"] if info else None, info["is_worktree"] if info else None, int(exists),
                      db.now_iso(), directory_id))
    return repo_id


def parse_frontmatter(text):
    """YAML frontmatter with PyYAML safe_load, falling back to a lenient key: value parser (design §8.3)."""
    if not text.startswith("---\n"):
        return None, "none", text
    end = text.find("\n---", 4)
    if end < 0:
        return None, "none", text
    fm, body = text[4:end], text[end + 4:].lstrip("\n")
    try:
        import yaml
        v = yaml.safe_load(fm)
        if isinstance(v, dict):
            return v, "yaml", body
    except Exception:  # noqa: BLE001 - yaml.YAMLError and friends: fall back
        pass
    out, nested = {}, None
    for line in fm.splitlines():
        m = re.match(r"^(\s*)([A-Za-z_][\w-]*):\s?(.*)$", line)
        if not m:
            continue
        indent, k, v = m.groups()
        if indent and nested is not None:
            nested[k] = v.strip().strip('"')
        elif v.strip() == "":
            nested = out.setdefault(k, {})
        else:
            out[k] = v.strip().strip('"')
            nested = None
    return out, "lenient", body


class Ingester:
    """One scanner over one connection. Caches are per file transaction (rolled-back ids never leak)."""

    def __init__(self, conn):
        self.conn = conn
        self.mid = files.machine_id(conn)
        self.claude_dir = paths.config.claude_dir()
        self.projects = paths.projects_dir()
        self._reset_cache()
        self.stats = {}
        self.seen = set()
        # headless sessions the lean-fork summariser creates (docs/features/lean-fork.md): app artefacts, not sessions
        try:
            self.skip_sids = {r[0] for r in conn.execute("SELECT native_session_id FROM lean_summary")}
        except sqlite3.OperationalError:   # a database from before migration 0007 (tests of older migrations)
            self.skip_sids = set()
        try:   # and those of the merge-back summariser (docs/features/merge-back.md)
            self.skip_sids |= {r[0] for r in conn.execute("SELECT native_session_id FROM merge WHERE native_session_id IS NOT NULL")}
        except sqlite3.OperationalError:   # before migration 0008
            pass
        self._load_rules()

    # -------------------------------------------------------------- helpers
    def _load_rules(self):
        c = self.conn
        self.omit = {"entry_key": set(), "attachment_type": set(), "block_key": set()}
        for r in c.execute("SELECT scope, name FROM ingest_omission WHERE provider = ?", (PROVIDER,)):
            self.omit[r[0]].add(r[1])
        self.index_tool_output = bool(db.get_setting(c, "index_tool_output", False))

    def _reset_cache(self):
        self.dir_cache, self.model_cache, self.tool_cache, self.lt_cache = {}, {}, {}, {}

    def _count(self, key):
        self.stats[key] = self.stats.get(key, 0) + 1

    def one(self, sql, *a):
        return db.one(self.conn, sql, *a)

    def directory(self, path):
        if not path or not isinstance(path, str):
            return None
        if path not in self.dir_cache:
            self.conn.execute("INSERT INTO directory (machine_id, path, exists_on_disk) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                              (self.mid, path, int(os.path.isdir(path))))
            self.dir_cache[path] = self.one("SELECT directory_id FROM directory WHERE machine_id = ? AND path = ?", self.mid, path)
        return self.dir_cache[path]

    def model(self, name):
        name = name if isinstance(name, str) and name else "?"
        if name not in self.model_cache:
            self.conn.execute("""INSERT INTO model (name, vendor, family, first_seen_at) VALUES (?, 'anthropic', ?, ?)
                                 ON CONFLICT DO NOTHING""", (name, model_family(name), db.now_iso()))
            self.model_cache[name] = self.one("SELECT model_id FROM model WHERE name = ?", name)
        return self.model_cache[name]

    def tool(self, name):
        name = name if isinstance(name, str) and name else "?"
        if name not in self.tool_cache:
            if name.startswith("mcp__"):
                p = name.split("__", 2)
                kind, srv, t = "mcp", p[1] or "?", (p[2] if len(p) > 2 else None)
            else:
                kind, srv, t = ("builtin" if name != "?" else "unknown"), None, None
            self.conn.execute("INSERT INTO tool (name, kind, mcp_server, mcp_tool) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                              (name, kind, srv, t))
            self.tool_cache[name] = self.one("SELECT tool_id FROM tool WHERE name = ?", name)
        return self.tool_cache[name]

    def attachment(self, data, media_type, kind="image"):
        sha = hashlib.sha256(data).hexdigest()
        self.conn.execute("""INSERT INTO attachment (sha256, kind, media_type, byte_size, content) VALUES (?, ?, ?, ?, ?)
                             ON CONFLICT (sha256) DO NOTHING""", (sha, kind, media_type, len(data), data))
        return self.one("SELECT attachment_id FROM attachment WHERE sha256 = ?", sha)

    def attachment_from_file(self, path, origin):
        try:
            if os.path.getsize(path) > MAX_IMAGE_BYTES:
                return None
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        ext = path.rsplit(".", 1)[-1].lower()
        mt = paths.IMAGE_EXT.get(ext, "application/octet-stream")
        aid = self.attachment(data, mt, "image" if ext in paths.IMAGE_EXT else "other")
        self.conn.execute("""INSERT INTO attachment_location (attachment_id, path, origin, exists_on_disk, checked_at)
                             VALUES (?, ?, ?, 1, ?) ON CONFLICT DO UPDATE SET exists_on_disk = 1, checked_at = excluded.checked_at""",
                          (aid, path, origin, db.now_iso()))
        return aid

    def line_handling(self, t):
        if t not in self.lt_cache:
            self.conn.execute("""INSERT INTO line_type (provider, line_type, handling, description)
                                 VALUES (?, ?, 'raw', 'auto-registered unknown type') ON CONFLICT DO NOTHING""", (PROVIDER, t))
            self.lt_cache[t] = self.one("SELECT handling FROM line_type WHERE provider = ? AND line_type = ?", PROVIDER, t)
        return self.lt_cache[t]

    # -------------------------------------------------------------- projects / sessions
    def project(self, enc):
        c = self.conn
        c.execute("INSERT INTO cc_project (machine_id, encoded_name, dir_path) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                  (self.mid, enc, os.path.join(self.projects, enc)))
        return self.one("SELECT cc_project_id FROM cc_project WHERE machine_id = ? AND encoded_name = ?", self.mid, enc)

    def ensure_session(self, sid, enc):
        c = self.conn
        known = c.execute("""SELECT p.cc_project_id FROM cc_session cs JOIN cc_project p ON p.cc_project_id = cs.cc_project_id
                             WHERE cs.session_id = ? AND p.machine_id = ? AND p.encoded_name = ?""", (sid, self.mid, enc)).fetchone()
        if known:
            return known[0]
        with db.write(c):
            pid = self.project(enc)
            c.execute("INSERT INTO session (session_id, provider, native_session_id) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                      (sid, PROVIDER, sid))
            c.execute("""INSERT INTO cc_session (session_id, cc_project_id) VALUES (?, ?)
                         ON CONFLICT (session_id) DO UPDATE SET cc_project_id = excluded.cc_project_id""", (sid, pid))
        return pid

    # -------------------------------------------------------------- transcripts
    def ingest_transcript(self, path, sid=None, enc=None):
        """A main transcript projects/<enc>/<session>.jsonl (idempotent, incremental)."""
        sid = sid or os.path.basename(path)[:-6]
        enc = enc or os.path.basename(os.path.dirname(path))
        if not paths.UUID_RE.match(sid):
            self._count("skipped_name")
            return "skipped"
        if sid in self.skip_sids:
            self._count("skipped_lean_summary")
            return "skipped"
        self.seen.add(path)
        pid = self.ensure_session(sid, enc)
        ctx = {"sid": sid, "subagent_id": None, "thread_key": ""}

        def on_file(fid):
            self._reset_cache()
            self.conn.execute("UPDATE session SET file_id = ? WHERE session_id = ? AND file_id IS NOT ?", (fid, sid, fid))

        def after(fid):
            self._after_main(fid, sid, pid, enc)

        r = files.ingest_incremental(self.conn, self.mid, PROVIDER, "cc_transcript", path, on_file,
                                     lambda fid, n, off, raw: self.line(fid, n, off, raw, ctx), after)
        self._count("transcript_" + r)
        return r

    def _after_main(self, fid, sid, pid, enc):
        c = self.conn
        first = c.execute("""SELECT d.path, e.directory_id FROM entry e JOIN directory d ON d.directory_id = e.directory_id
                             WHERE e.file_id = ? AND e.thread_key = '' ORDER BY e.seq LIMIT 1""", (fid,)).fetchone()
        if first:
            c.execute("UPDATE session SET launch_directory_id = ? WHERE session_id = ? AND launch_directory_id IS NOT ?",
                      (first["directory_id"], sid, first["directory_id"]))
        res = c.execute("SELECT resolution FROM cc_project WHERE cc_project_id = ?", (pid,)).fetchone()[0]
        if res in ("unresolved", "transcript_cwd", "ambiguous"):
            cwds = [r[0] for r in c.execute("""SELECT DISTINCT d.path FROM entry e JOIN directory d ON d.directory_id = e.directory_id
                                              JOIN cc_session cs ON cs.session_id = e.session_id
                                              WHERE cs.cc_project_id = ? AND e.thread_key = ''""", (pid,))]
            match = [p for p in cwds if paths.encode_cwd(p) == enc]
            if len(match) == 1:
                c.execute("UPDATE cc_project SET directory_id = ?, resolution = 'transcript_cwd' WHERE cc_project_id = ?",
                          (self.directory(match[0]), pid))
            elif len(match) > 1:
                c.execute("UPDATE cc_project SET resolution = 'ambiguous' WHERE cc_project_id = ?", (pid,))

    def ingest_subagent(self, meta_path, jsonl_path, sid, enc):
        c = self.conn
        name = os.path.basename(jsonl_path or meta_path)
        aid = name[len("agent-"):].split(".", 1)[0]
        if not aid:
            return "skipped"
        self.ensure_session(sid, enc)
        meta = {}
        if meta_path and os.path.exists(meta_path):
            self.seen.add(meta_path)

            def on_meta(fid, data):
                nonlocal meta
                try:
                    meta = json.loads(data)
                except ValueError:
                    meta = {}
            files.ingest_whole(c, self.mid, PROVIDER, "cc_subagent_meta", meta_path, on_meta)
            if not meta:
                try:
                    with open(meta_path) as f:
                        meta = json.load(f)
                except (OSError, ValueError):
                    meta = {}
        with db.write(c):
            if meta:
                c.execute("""INSERT INTO subagent (session_id, native_agent_id, agent_type, description, spawn_call_id, meta_json)
                             VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (session_id, native_agent_id) DO UPDATE SET
                               agent_type = excluded.agent_type, description = excluded.description,
                               spawn_call_id = excluded.spawn_call_id, meta_json = excluded.meta_json""",
                          (sid, aid, as_text(meta.get("agentType")), as_text(meta.get("description")),
                           as_text(meta.get("toolUseId")), jdump(meta)))
            else:
                c.execute("INSERT INTO subagent (session_id, native_agent_id) VALUES (?, ?) ON CONFLICT DO NOTHING", (sid, aid))
        said = self.one("SELECT subagent_id FROM subagent WHERE session_id = ? AND native_agent_id = ?", sid, aid)
        if not jsonl_path or not os.path.exists(jsonl_path):
            return "meta_only"
        self.seen.add(jsonl_path)
        ctx = {"sid": sid, "subagent_id": said, "thread_key": aid}

        def on_file(fid):
            self._reset_cache()
            c.execute("UPDATE subagent SET file_id = ? WHERE subagent_id = ? AND file_id IS NOT ?", (fid, said, fid))

        r = files.ingest_incremental(c, self.mid, PROVIDER, "cc_subagent_transcript", jsonl_path, on_file,
                                     lambda fid, n, off, raw: self.line(fid, n, off, raw, ctx))
        self._count("subagent_" + r)
        return r

    def line(self, fid, line_no, offset, raw, ctx):
        """One physical line: transcript_line row plus whatever it models."""
        c = self.conn
        err = t = None
        o = None
        try:
            o = json.loads(raw)
            if not isinstance(o, dict):
                err, o = "not a JSON object", None
        except (ValueError, UnicodeDecodeError) as e:
            err = ("empty line" if not raw.strip() else f"invalid JSON: {e}")[:200]
        handling = None
        if o is not None:
            t = o.get("type") if isinstance(o.get("type"), str) else None
            if t:
                handling = self.line_handling(t)
            err = self.handle(fid, line_no, o, t, handling, ctx)
        has_id = o is not None and isinstance(o.get("uuid"), str) and isinstance(o.get("timestamp"), str)
        keep = None
        if err or (handling == "raw" and not has_id):
            keep = raw.decode("utf-8", "replace")
            if not err:
                try:
                    json.loads(keep)
                except ValueError:
                    err = "not valid JSON text"
        c.execute("""INSERT INTO transcript_line (file_id, line_no, byte_offset, byte_length, line_type, parse_error, raw)
                     VALUES (?, ?, ?, ?, ?, ?, ?)""", (fid, line_no, offset, len(raw), t, err, keep))

    def handle(self, fid, seq, o, t, handling, ctx):
        """Returns a parse_error string or None."""
        sid, said, tk = ctx["sid"], ctx["subagent_id"], ctx["thread_key"]
        if isinstance(o.get("uuid"), str) and isinstance(o.get("timestamp"), str):
            return self.entry(fid, seq, o, t, sid, said, tk)
        if handling != "modeled":
            return None
        if tk:  # session-level facts come from the main transcript only; subagent copies stay as line rows
            return None
        c = self.conn
        if t in ("ai-title", "custom-title"):
            title = o.get("aiTitle") if t == "ai-title" else o.get("customTitle")
            if not isinstance(title, str) or not title.strip():
                return f"incomplete {t}"
            c.execute("INSERT INTO session_title (file_id, seq, session_id, source, title) VALUES (?, ?, ?, ?, ?)",
                      (fid, seq, sid, "ai" if t == "ai-title" else "custom", title))
        elif t in STATE_LINES:
            c.execute("INSERT INTO cc_session_state (file_id, seq, session_id, key, value_json) VALUES (?, ?, ?, ?, ?)",
                      (fid, seq, sid, t, jdump({k: v for k, v in o.items() if k not in ("type", "sessionId")})))
            if t == "session-owner" and isinstance(o.get("accountUuid"), str):
                c.execute("""INSERT INTO cc_account (account_uuid, organization_uuid) VALUES (?, ?)
                             ON CONFLICT DO UPDATE SET organization_uuid = coalesce(excluded.organization_uuid, organization_uuid)""",
                          (o["accountUuid"], as_text(o.get("organizationUuid"))))
                c.execute("UPDATE cc_session SET account_uuid = ? WHERE session_id = ?", (o["accountUuid"], sid))
        elif t == "cost-state":
            total = as_real(o.get("totalCostUSD"))
            if total is None or total < 0:
                return "incomplete cost-state"
            extra = {k: v for k, v in o.items() if k not in ("type", "sessionId", "totalCostUSD", "totalAPIDuration",
                     "totalToolDuration", "totalDuration", "totalLinesAdded", "totalLinesRemoved", "startTime", "modelUsage")}
            snap = c.execute("""INSERT INTO cost_snapshot (file_id, seq, session_id, total_cost_usd, api_duration_ms,
                                tool_duration_ms, wall_duration_ms, lines_added, lines_removed, process_started_at, extra_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING snapshot_id""",
                             (fid, seq, sid, total, as_int(o.get("totalAPIDuration")), as_int(o.get("totalToolDuration")),
                              as_int(o.get("totalDuration")), as_int(o.get("totalLinesAdded")),
                              as_int(o.get("totalLinesRemoved")), ms_to_iso(o.get("startTime")),
                              jdump(extra) if extra else None)).fetchone()[0]
            mu = o.get("modelUsage")
            if isinstance(mu, dict):
                for name, u in mu.items():
                    u = u if isinstance(u, dict) else {}
                    c.execute("""INSERT INTO cost_snapshot_model (snapshot_id, model_id, input_tokens, output_tokens,
                                 reasoning_tokens, cache_read_tokens, cache_write_tokens, cost_usd)
                                 VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                              (snap, self.model(name), as_int(u.get("inputTokens")), as_int(u.get("outputTokens")),
                               as_int(u.get("thinkingTokens")), as_int(u.get("cacheReadInputTokens")),
                               as_int(u.get("cacheCreationInputTokens")), as_real(u.get("costUSD"))))
        elif t == "pr-link":
            num = as_int(o.get("prNumber"))
            if not isinstance(o.get("prRepository"), str) or num is None or not isinstance(o.get("prUrl"), str):
                return "incomplete pr-link"
            c.execute("""INSERT INTO pr_link (file_id, seq, session_id, repository, pr_number, url, linked_at)
                         VALUES (?, ?, ?, ?, ?, ?, ?)""", (fid, seq, sid, o["prRepository"], num, o["prUrl"], as_text(o.get("timestamp"))))
        elif t == "frame-link":
            c.execute("""INSERT INTO cc_artifact_link (file_id, seq, session_id, local_path, url, title, artifact_count, linked_at)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                      (fid, seq, sid, as_text(o.get("path")), as_text(o.get("frameUrl") or o.get("url")),
                       as_text(o.get("title")), as_int(o.get("artifactCount")), as_text(o.get("timestamp"))))
        return None

    def entry(self, fid, seq, o, t, sid, said, tk):
        c = self.conn
        if c.execute("SELECT 1 FROM entry WHERE session_id = ? AND thread_key = ? AND native_id = ?", (sid, tk, o["uuid"])).fetchone():
            self._count("duplicate_id")
            return "duplicate id"
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            blocks = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = content
        else:
            blocks = []
        resp = None
        if t == "assistant":
            resp = self.response(fid, seq, o, msg, sid, said)
        role = classify(o, blocks, tk)
        omitted = any(k in o for k in self.omit["entry_key"])
        payload = None
        if t == "attachment":
            att = o.get("attachment")
            if isinstance(att, dict) and att.get("type") in self.omit["attachment_type"]:
                omitted = True
            else:
                payload = att
        elif "compactMetadata" in o:
            payload = o.get("compactMetadata")
        elif "hookInfos" in o:
            payload = {"hookInfos": o["hookInfos"]}
        elif "commandRun" in o:
            payload = o.get("commandRun")
        if any(isinstance(b, dict) and any(k in b for k in self.omit["block_key"]) for b in blocks):
            omitted = True
        extra = {k: v for k, v in o.items() if k not in CORE_KEYS and k not in CC_ENTRY_KEYS and k not in self.omit["entry_key"]}
        subtype = o.get("subtype") if isinstance(o.get("subtype"), str) else None
        if subtype is None and t == "attachment" and isinstance(o.get("attachment"), dict):
            subtype = as_text(o["attachment"].get("type"))
        eid = c.execute("""INSERT INTO entry (file_id, seq, session_id, subagent_id, thread_key, native_id, parent_native_id,
                           logical_parent_native_id, native_type, native_subtype, role, timestamp, directory_id, git_branch,
                           turn_id, response_id, payload_json, extra_json, omitted)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING entry_id""",
                        (fid, seq, sid, said, tk, o["uuid"], as_text(o.get("parentUuid")), as_text(o.get("logicalParentUuid")),
                         t or "?", subtype, role, o["timestamp"], self.directory(o.get("cwd")), as_text(o.get("gitBranch")),
                         as_text(o.get("promptId")), resp, jdump(payload) if payload is not None else None,
                         jdump(extra) if extra else None, int(omitted))).fetchone()[0]
        cc = {col: o.get(k) for k, col in CC_ENTRY_KEYS.items()}
        for k in CC_ENTRY_BOOL:
            cc[k] = as_bool(cc[k])
        for k in CC_ENTRY_INT:
            cc[k] = as_int(cc[k])
        for k in cc:
            if k not in CC_ENTRY_BOOL and k not in CC_ENTRY_INT:
                cc[k] = as_text(cc[k])
        origin = o.get("origin")
        cc["origin_kind"] = as_text(origin.get("kind")) if isinstance(origin, dict) else None
        cc["system_content"] = o.get("content") if t == "system" and isinstance(o.get("content"), str) else None
        cols = list(cc)
        c.execute(f"INSERT INTO cc_entry (entry_id, {', '.join(cols)}) VALUES (?{', ?' * len(cols)})", [eid] + [cc[k] for k in cols])
        if t in ("user", "assistant"):
            self.blocks(eid, sid, tk, role, blocks)
        if subtype == "compact_boundary":
            cm = o.get("compactMetadata") if isinstance(o.get("compactMetadata"), dict) else {}
            ps = cm.get("preservedSegment") if isinstance(cm.get("preservedSegment"), dict) else {}
            c.execute("""INSERT INTO compaction (entry_id, trigger, pre_tokens, post_tokens, duration_ms,
                         preserved_head_native_id, preserved_tail_native_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                      (eid, as_text(cm.get("trigger")), as_int(cm.get("preTokens")), as_int(cm.get("postTokens")),
                       as_int(cm.get("durationMs")), as_text(ps.get("headUuid")), as_text(ps.get("tailUuid"))))
        tur = o.get("toolUseResult")
        if role == "tool_result" and (isinstance(tur, dict) or "permissionDecision" in o or "toolDenialKind" in o):
            r = tur if isinstance(tur, dict) else {}
            pd = o.get("permissionDecision") if isinstance(o.get("permissionDecision"), dict) else {}
            appr = {"accept": "accepted", "allow": "accepted", "reject": "rejected", "deny": "rejected"}.get(pd.get("decision"))
            if o.get("toolDenialKind"):
                appr = "rejected"
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                    c.execute("""UPDATE tool_call SET interrupted = ?, output_path = ?, approval = ?, approval_reason = ?,
                                 approval_json = ? WHERE session_id = ? AND thread_key = ? AND call_id = ?""",
                              (as_bool(r["interrupted"]) if "interrupted" in r else None,
                               as_text(r.get("persistedOutputPath") or r.get("outputPath")), appr,
                               as_text(o.get("toolDenialKind") or pd.get("reasonType")), jdump(pd) if pd else None,
                               sid, tk, b["tool_use_id"]))
        return None

    def response(self, fid, seq, o, msg, sid, said):
        c = self.conn
        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        cw = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        stu = u.get("server_tool_use") if isinstance(u.get("server_tool_use"), dict) else {}
        otd = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
        native = msg.get("id") if isinstance(msg.get("id"), str) else o["uuid"]
        resp = c.execute("""INSERT INTO model_response (file_id, session_id, subagent_id, native_message_id, request_id, model_id,
                    requested_model, stop_reason, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,
                    reasoning_tokens, usage_json, is_error, error_kind, error_status, error_message, first_seq, last_seq,
                    first_timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (file_id, native_message_id) DO UPDATE SET
                      stop_reason = excluded.stop_reason, input_tokens = excluded.input_tokens,
                      output_tokens = excluded.output_tokens, cache_write_tokens = excluded.cache_write_tokens,
                      cache_read_tokens = excluded.cache_read_tokens, reasoning_tokens = excluded.reasoning_tokens,
                      usage_json = excluded.usage_json, is_error = excluded.is_error, error_kind = excluded.error_kind,
                      error_status = excluded.error_status, error_message = excluded.error_message,
                      last_seq = excluded.last_seq, part_count = part_count + 1
                    RETURNING response_id""",
                         (fid, sid, said, native, as_text(o.get("requestId")), self.model(msg.get("model")),
                          as_text(o.get("requestedModel")), as_text(msg.get("stop_reason")), as_nonneg(u.get("input_tokens")),
                          as_nonneg(u.get("output_tokens")), as_nonneg(u.get("cache_creation_input_tokens")),
                          as_nonneg(u.get("cache_read_input_tokens")), as_int(otd.get("thinking_tokens")),
                          jdump(u) if u else None, as_bool(o.get("isApiErrorMessage")), as_text(o.get("error")),
                          as_int(o.get("apiErrorStatus")), as_text(o.get("errorDetails")), seq, seq, o["timestamp"])).fetchone()[0]
        c.execute("""INSERT INTO cc_response (response_id, effort, service_tier, speed, inference_geo, stop_sequence,
                     cache_write_5m_tokens, cache_write_1h_tokens, web_search_requests, web_fetch_requests, api_error)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (response_id) DO UPDATE SET
                       service_tier = excluded.service_tier, speed = excluded.speed, inference_geo = excluded.inference_geo,
                       stop_sequence = excluded.stop_sequence, cache_write_5m_tokens = excluded.cache_write_5m_tokens,
                       cache_write_1h_tokens = excluded.cache_write_1h_tokens,
                       web_search_requests = excluded.web_search_requests, web_fetch_requests = excluded.web_fetch_requests,
                       api_error = excluded.api_error""",
                  (resp, as_text(o.get("effort")), as_text(u.get("service_tier")), as_text(u.get("speed")),
                   as_text(u.get("inference_geo")), as_text(msg.get("stop_sequence")), as_int(cw.get("ephemeral_5m_input_tokens")),
                   as_int(cw.get("ephemeral_1h_input_tokens")), as_int(stu.get("web_search_requests")),
                   as_int(stu.get("web_fetch_requests")), as_text(o.get("apiError"))))
        return resp

    def blocks(self, eid, sid, tk, role, content, parent=None):
        c = self.conn
        for pos, b in enumerate(content):
            if not isinstance(b, dict):
                b = {"type": "other", "value": b}
            bt = b.get("type")
            btype = BLOCK_TYPES.get(bt, "other")
            text = call_id = name = inp = att = raw = None
            is_error = None
            if bt == "text":
                text = b.get("text") if isinstance(b.get("text"), str) else None
            elif bt == "thinking":
                text = b.get("thinking") if isinstance(b.get("thinking"), str) else None
            elif bt in ("tool_use", "server_tool_use"):
                call_id, name = as_text(b.get("id")), as_text(b.get("name"))
                inp = jdump(b["input"]) if "input" in b else None
                if bt == "tool_use" and not call_id:
                    btype, raw = "other", jdump(b)
            elif bt == "tool_result":
                call_id = as_text(b.get("tool_use_id"))
                is_error = as_bool(b.get("is_error"))
                if isinstance(b.get("content"), str):
                    text = b["content"]
                if not call_id:
                    btype, raw = "other", jdump(b)
            elif bt in ("image", "document"):
                src = b.get("source") if isinstance(b.get("source"), dict) else {}
                if src.get("type") == "base64" and isinstance(src.get("data"), str):
                    try:
                        data = base64.b64decode(src["data"], validate=False)
                        att = self.attachment(data, as_text(src.get("media_type")) or ("image/png" if bt == "image" else "application/pdf"),
                                              "image" if bt == "image" else "document")
                    except (binascii.Error, ValueError):
                        att = None
                if att is None:
                    raw = jdump(b)
            if btype in ("other", "tool_reference", "redacted_thinking"):
                raw = jdump(b)
            bid = c.execute("""INSERT INTO content_block (entry_id, parent_block_id, position, block_type, text, call_id, tool_name,
                               input_json, is_error, attachment_id, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                               RETURNING block_id""",
                            (eid, parent, pos, btype, text, call_id, name, inp, is_error, att, raw)).fetchone()[0]
            kind = None
            if bt == "text" and parent is None:
                kind = {"human": "prompt", "subagent_prompt": "prompt", "assistant": "reply"}.get(role)
            elif bt == "thinking":
                kind = "thinking"
            if self.index_tool_output and text and (btype == "tool_result" or (bt == "text" and parent is not None)):
                kind = "tool_output"
            if bt == "text" and parent is None and role == "command":
                kind = "prompt"  # a slash command with its arguments is the session's prompt when nothing was typed
                body = command_prompt(clean_text(text))
            elif kind:
                body = clean_text(text)
            if kind:
                if body:
                    c.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, ?, ?)", (bid, kind, body))
            if btype == "tool_result" and isinstance(b.get("content"), list):
                self.blocks(eid, sid, tk, role, b["content"], parent=bid)
            if bt == "text" and text and role not in ("assistant",):
                for i, m in enumerate(MARKER_RE.finditer(text)):
                    p = m.group(2).strip()
                    origin = "scratch_image" if any(p.startswith(r + "/") for r in paths.scratch_roots()) else "user_file"
                    aid = self.attachment_from_file(p, origin) if os.path.isfile(p) else None
                    c.execute("""INSERT INTO cc_image_marker (block_id, ordinal, paste_no, path, attachment_id)
                                 VALUES (?, ?, ?, ?, ?)""", (bid, i, as_int(m.group(1)), p, aid))
            if btype in ("tool_call", "server_tool_call") and call_id:
                c.execute("""INSERT INTO tool_call (session_id, thread_key, call_id, tool_id, call_block_id)
                             VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""", (sid, tk, call_id, self.tool(name), bid))
            if btype == "tool_result" and parent is None:
                c.execute("""UPDATE tool_call SET result_block_id = ?, is_error = ? WHERE session_id = ? AND thread_key = ?
                             AND call_id = ? AND result_block_id IS NULL""", (bid, is_error, sid, tk, call_id))

    # -------------------------------------------------------------- other files
    def ingest_sessions_index(self, path, pid):
        self.seen.add(path)

        def on(fid, data):
            try:
                d = json.loads(data)
            except ValueError:
                return
            for e in d.get("entries") or []:
                if not isinstance(e, dict) or not isinstance(e.get("sessionId"), str):
                    continue
                self.conn.execute("""INSERT INTO cc_sessions_index_entry (file_id, native_session_id, full_path, project_path,
                                     first_prompt, summary, message_count, git_branch, is_sidechain, created_at, modified_at,
                                     file_mtime_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                     ON CONFLICT DO UPDATE SET summary = excluded.summary, message_count = excluded.message_count,
                                       modified_at = excluded.modified_at, file_mtime_ms = excluded.file_mtime_ms""",
                                  (fid, e["sessionId"], as_text(e.get("fullPath")), as_text(e.get("projectPath")),
                                   as_text(e.get("firstPrompt")), as_text(e.get("summary")), as_int(e.get("messageCount")),
                                   as_text(e.get("gitBranch")), as_bool(e.get("isSidechain")), as_text(e.get("created")),
                                   as_text(e.get("modified")), as_int(e.get("fileMtime"))))
            if isinstance(d.get("originalPath"), str) and d["originalPath"]:
                self.conn.execute("UPDATE cc_project SET directory_id = ?, resolution = 'sessions_index' WHERE cc_project_id = ?",
                                  (self.directory(d["originalPath"]), pid))
        self._reset_cache()
        r = files.ingest_whole(self.conn, self.mid, PROVIDER, "cc_sessions_index", path, on)
        self._count("sessions_index_" + r)

    def ingest_history(self):
        path = os.path.join(self.claude_dir, "history.jsonl")
        if not os.path.exists(path) and not self.one("SELECT 1 FROM source_file WHERE machine_id = ? AND path = ?", self.mid, path):
            return
        self.seen.add(path)
        c = self.conn
        paste_dir = os.path.join(self.claude_dir, "paste-cache")

        def on_line(fid, n, off, raw):
            err = None
            try:
                o = json.loads(raw)
                if not isinstance(o, dict):
                    raise ValueError("not a JSON object")
            except (ValueError, UnicodeDecodeError) as e:
                o, err = None, ("empty line" if not raw.strip() else f"invalid JSON: {e}")[:200]
            if o is not None:
                hid = c.execute("""INSERT INTO history_prompt (file_id, seq, provider, display, submitted_at, directory_id,
                                   native_session_id) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING history_id""",
                                (fid, n, PROVIDER, as_text(o.get("display")) or "", ms_to_iso(o.get("timestamp")) or db.now_iso(0),
                                 self.directory(o.get("project")), as_text(o.get("sessionId")))).fetchone()[0]
                pastes = o.get("pastedContents") if isinstance(o.get("pastedContents"), dict) else {}
                for i, (k, v) in enumerate(pastes.items()):
                    if not isinstance(v, dict):
                        continue
                    content, chash = as_text(v.get("content")), as_text(v.get("contentHash"))
                    if content is None and chash is None:
                        continue
                    aid = None
                    if chash:
                        pf = os.path.join(paste_dir, chash + ".txt")
                        if os.path.isfile(pf):
                            with open(pf, "rb") as f:
                                data = f.read()
                            aid = self.attachment(data, "text/plain", "text")
                            c.execute("""INSERT INTO attachment_location (attachment_id, path, origin, checked_at)
                                         VALUES (?, ?, 'paste_cache', ?) ON CONFLICT DO NOTHING""", (aid, pf, db.now_iso()))
                    pno = as_int(k)
                    c.execute("""INSERT INTO history_paste (history_id, paste_no, kind, content, content_hash, attachment_id)
                                 VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                              (hid, pno if pno is not None else i, as_text(v.get("type")) or "text", content, chash, aid))
            c.execute("""INSERT INTO transcript_line (file_id, line_no, byte_offset, byte_length, line_type, parse_error, raw)
                         VALUES (?, ?, ?, ?, NULL, ?, ?)""", (fid, n, off, len(raw), err, raw.decode("utf-8", "replace") if err else None))

        self._reset_cache()
        r = files.ingest_incremental(c, self.mid, PROVIDER, "cc_history", path, lambda fid: self._reset_cache(), on_line)
        self._count("history_" + r)

    def ingest_instruction(self, path, kind, directory_path):
        self.seen.add(path)

        def on(fid, data):
            text = data.decode("utf-8", "replace")
            fm, parser, body = parse_frontmatter(text)
            md = fm.get("metadata") if isinstance(fm, dict) and isinstance(fm.get("metadata"), dict) else {}
            fm = fm if isinstance(fm, dict) else None
            g = (fm or {}).get
            self.conn.execute("""INSERT INTO instruction_file (file_id, provider, kind, directory_id, name, description, memory_type,
                                 origin_native_session_id, frontmatter_json, frontmatter_parser, body)
                                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                              (fid, PROVIDER, kind, self.directory(directory_path), as_text(g("name")), as_text(g("description")),
                               as_text(g("type") or md.get("type")), as_text(g("originSessionId") or md.get("originSessionId")),
                               jdump(fm) if fm is not None else None, parser, body))
        self._reset_cache()
        r = files.ingest_whole(self.conn, self.mid, PROVIDER, "cc_instructions", path, on)
        self._count("instructions_" + r)

    def ingest_settings(self, path, scope, directory_path=None):
        self.seen.add(path)

        def on(fid, data):
            try:
                d = json.loads(data)
            except ValueError:
                d = None
            if not isinstance(d, dict):
                d = None
            perms = (d or {}).get("permissions") if isinstance((d or {}).get("permissions"), dict) else {}
            self.conn.execute("""INSERT INTO cc_settings_file (file_id, scope, directory_id, content_json, default_model,
                                 default_permission_mode, cleanup_period_days) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                              (fid, scope, self.directory(directory_path) if scope in ("project", "project_local") else None,
                               jdump(redact(d)) if d is not None else None, as_text((d or {}).get("model")),
                               as_text(perms.get("defaultMode")), as_int((d or {}).get("cleanupPeriodDays"))))
            for lst in ("allow", "deny", "ask"):
                for i, rule in enumerate(perms.get(lst) or []):
                    if not isinstance(rule, str) or not rule:
                        continue
                    m = re.match(r"^([^()]+)(?:\((.*)\))?$", rule.strip())
                    tool, spec = (m.group(1).strip(), m.group(2)) if m else (rule, None)
                    self.conn.execute("""INSERT INTO cc_permission_rule (file_id, list, position, rule, tool_name, specifier)
                                         VALUES (?, ?, ?, ?, ?, ?)""", (fid, lst, i, rule, tool, spec))
        self._reset_cache()
        r = files.ingest_whole(self.conn, self.mid, PROVIDER, "cc_settings", path, on)
        self._count("settings_" + r)

    def ingest_process_lock(self, path):
        self.seen.add(path)

        def on(fid, data):
            try:
                d = json.loads(data)
            except ValueError:
                return False
            pid = as_int(d.get("pid")) if isinstance(d, dict) else None
            if pid is None or not proc_start_matches(pid, d.get("procStart")):
                return False  # a stale lock of a process that is gone: not live state
            self.conn.execute("""INSERT INTO cc_process (file_id, pid, proc_start, pid_domain, session_id, directory_id, kind,
                                 entrypoint, name, name_source, status, version, started_at, status_updated_at, updated_at)
                                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                              (fid, pid, as_text(d.get("procStart")), as_text(d.get("pidDomain")), as_text(d.get("sessionId")),
                               self.directory(d.get("cwd")), as_text(d.get("kind")), as_text(d.get("entrypoint")),
                               as_text(d.get("name")), as_text(d.get("nameSource")), as_text(d.get("status")),
                               as_text(d.get("version")), ms_to_iso(d.get("startedAt")), ms_to_iso(d.get("statusUpdatedAt")),
                               ms_to_iso(d.get("updatedAt"))))
        self._reset_cache()
        r = files.ingest_whole(self.conn, self.mid, PROVIDER, "cc_process_lock", path, on, on_missing="delete")
        self._count("process_" + r)

    # -------------------------------------------------------------- scans
    def discover_projects(self):
        if not os.path.isdir(self.projects):
            return []
        return sorted(d for d in glob.glob(os.path.join(glob.escape(self.projects), "*")) if os.path.isdir(d))

    def scan_project(self, pdir):
        enc = os.path.basename(pdir)
        with db.write(self.conn):
            pid = self.project(enc)
        for path in sorted(glob.glob(os.path.join(glob.escape(pdir), "*.jsonl"))):
            self.ingest_transcript(path, enc=enc)
            sid = os.path.basename(path)[:-6]
            self.scan_subagents(pdir, sid, enc)
        idx = os.path.join(pdir, "sessions-index.json")
        if os.path.exists(idx):
            self.ingest_sessions_index(idx, pid)
        mem = os.path.join(pdir, "memory")
        if os.path.isdir(mem):
            dpath = self.one("""SELECT d.path FROM cc_project p JOIN directory d ON d.directory_id = p.directory_id
                                WHERE p.cc_project_id = ?""", pid)
            for mp in sorted(glob.glob(os.path.join(glob.escape(mem), "*.md"))):
                self.ingest_instruction(mp, "memory_index" if os.path.basename(mp) == "MEMORY.md" else "memory", dpath)

    def scan_subagents(self, pdir, sid, enc):
        sub = os.path.join(pdir, sid, "subagents")
        if not os.path.isdir(sub) or not paths.UUID_RE.match(sid):
            return
        names = set()
        for p in glob.glob(os.path.join(glob.escape(sub), "agent-*")):
            b = os.path.basename(p)
            if b.endswith(".meta.json"):
                names.add(b[:-len(".meta.json")])
            elif b.endswith(".jsonl"):
                names.add(b[:-len(".jsonl")])
        for n in sorted(names):
            meta, jl = os.path.join(sub, n + ".meta.json"), os.path.join(sub, n + ".jsonl")
            self.ingest_subagent(meta if os.path.exists(meta) else None, jl if os.path.exists(jl) else None, sid, enc)

    def scan_global_files(self):
        cd = self.claude_dir
        self.ingest_history()
        for name, scope in (("settings.json", "user"), ("settings.local.json", "user_local"), ("remote-settings.json", "remote")):
            p = os.path.join(cd, name)
            if os.path.exists(p):
                self.ingest_settings(p, scope)
        managed = "/Library/Application Support/ClaudeCode/managed-settings.json"
        if paths.config.claude_dir_is_default() and os.path.exists(managed):
            self.ingest_settings(managed, "managed")
        p = os.path.join(cd, "CLAUDE.md")
        if os.path.exists(p):
            self.ingest_instruction(p, "user_instructions", None)
        # Project-level files of every directory a session ran in, and its parents up to the home dir.
        home = os.path.expanduser("~")
        dirs = set()
        for (d,) in self.conn.execute("SELECT path FROM directory WHERE machine_id = ?", (self.mid,)):
            cur = d
            while cur and (cur == home or cur.startswith(home + os.sep)):
                dirs.add(cur)
                if cur == home:
                    break
                cur = os.path.dirname(cur)
        for d in sorted(dirs):
            if not os.path.isdir(d):
                continue
            for rel, kind in (("CLAUDE.md", "project_instructions"), (".claude/CLAUDE.md", "project_instructions"),
                              ("CLAUDE.local.md", "local_instructions")):
                p = os.path.join(d, rel)
                if os.path.isfile(p):
                    self.ingest_instruction(p, kind, d)
            if d != home:
                for rel, scope in ((".claude/settings.json", "project"), (".claude/settings.local.json", "project_local")):
                    p = os.path.join(d, rel)
                    if os.path.isfile(p):
                        self.ingest_settings(p, scope, d)
        sd = os.path.join(cd, "sessions")
        if os.path.isdir(sd):
            for p in sorted(glob.glob(os.path.join(glob.escape(sd), "*.json"))):
                self.ingest_process_lock(p)

    def mark_missing(self):
        n = files.mark_unseen_missing(self.conn, self.mid, PROVIDER,
                                      ["cc_transcript", "cc_subagent_transcript", "cc_subagent_meta", "cc_sessions_index",
                                       "cc_history", "cc_settings", "cc_instructions", "cc_process_lock"],
                                      self.seen, delete_kinds=("cc_process_lock",))
        self.stats["marked_missing"] = n

    def derived_pass(self):
        c = self.conn
        with db.write(c):
            # Pair results that were ingested before their calls.
            c.execute("""UPDATE tool_call SET result_block_id = (
                             SELECT b.block_id FROM content_block b JOIN entry e ON e.entry_id = b.entry_id
                             WHERE b.call_id = tool_call.call_id AND b.block_type = 'tool_result' AND b.parent_block_id IS NULL
                               AND e.session_id = tool_call.session_id AND e.thread_key = tool_call.thread_key
                               AND NOT EXISTS (SELECT 1 FROM tool_call t2 WHERE t2.result_block_id = b.block_id)
                             ORDER BY e.seq LIMIT 1)
                         WHERE result_block_id IS NULL AND EXISTS (
                             SELECT 1 FROM content_block b JOIN entry e ON e.entry_id = b.entry_id
                             WHERE b.call_id = tool_call.call_id AND b.block_type = 'tool_result' AND b.parent_block_id IS NULL
                               AND e.session_id = tool_call.session_id AND e.thread_key = tool_call.thread_key
                               AND NOT EXISTS (SELECT 1 FROM tool_call t2 WHERE t2.result_block_id = b.block_id))""")
        # Late image files (markers whose file appeared after the line was ingested).
        late = c.execute("SELECT block_id, ordinal, path FROM cc_image_marker WHERE attachment_id IS NULL").fetchall()
        for r in late:
            if os.path.isfile(r["path"]):
                with db.write(c):
                    self._reset_cache()
                    origin = "scratch_image" if any(r["path"].startswith(x + "/") for x in paths.scratch_roots()) else "user_file"
                    aid = self.attachment_from_file(r["path"], origin)
                    c.execute("UPDATE cc_image_marker SET attachment_id = ? WHERE block_id = ? AND ordinal = ?",
                              (aid, r["block_id"], r["ordinal"]))
        # git rev-parse for directories never checked.
        for r in c.execute("SELECT directory_id, path FROM directory WHERE machine_id = ? AND checked_at IS NULL", (self.mid,)).fetchall():
            check_directory(c, self.mid, r["directory_id"], r["path"])

    def maintain_search_docs(self):
        """Bring rows ingested by older code in line with the current indexing rules.

        - texts indexed before unclosed <system-reminder> tags were stripped are re-cleaned;
        - slash-command prompts ingested before commands were indexed get their search_doc;
        - tool output follows app_setting.index_tool_output: enabling it indexes the tool
          output already ingested (backfill), disabling it removes those rows.
        """
        c = self.conn
        stats = {"recleaned": 0, "commands": 0, "tool_output_added": 0, "tool_output_removed": 0}
        with db.write(c):
            for r in c.execute("SELECT block_id, body FROM search_doc WHERE body LIKE '%<system-reminder>%'").fetchall():
                body = clean_text(r["body"])
                if body:
                    c.execute("UPDATE search_doc SET body = ? WHERE block_id = ?", (body, r["block_id"]))
                else:
                    c.execute("DELETE FROM search_doc WHERE block_id = ?", (r["block_id"],))
                stats["recleaned"] += 1
            for r in c.execute("""SELECT b.block_id, b.text FROM content_block b JOIN entry e ON e.entry_id = b.entry_id
                                  WHERE e.role = 'command' AND b.block_type = 'text' AND b.parent_block_id IS NULL
                                    AND b.text LIKE '%<command-name>%'
                                    AND NOT EXISTS (SELECT 1 FROM search_doc d WHERE d.block_id = b.block_id)""").fetchall():
                body = command_prompt(clean_text(r["text"]))
                if body:
                    c.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, 'prompt', ?)", (r["block_id"], body))
                    stats["commands"] += 1
            if db.get_setting(c, "index_tool_output", False):
                for r in c.execute("""SELECT b.block_id, b.text FROM content_block b
                                      LEFT JOIN content_block p ON p.block_id = b.parent_block_id
                                      WHERE b.text IS NOT NULL AND b.text <> ''
                                        AND (b.block_type = 'tool_result'
                                             OR (b.block_type = 'text' AND p.block_type = 'tool_result'))
                                        AND NOT EXISTS (SELECT 1 FROM search_doc d WHERE d.block_id = b.block_id)""").fetchall():
                    body = clean_text(r["text"])
                    if body:
                        c.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, 'tool_output', ?)", (r["block_id"], body))
                        stats["tool_output_added"] += 1
            else:
                stats["tool_output_removed"] = c.execute("DELETE FROM search_doc WHERE kind = 'tool_output'").rowcount
        return stats

    def full_scan(self):
        t0 = time.time()
        for pdir in self.discover_projects():
            self.scan_project(pdir)
        self.scan_global_files()
        self.mark_missing()
        self.derived_pass()
        self.stats["search_maintenance"] = self.maintain_search_docs()
        self.stats["commit_link"] = commit_link_after_ingest(self.conn)
        self.stats["seconds"] = round(time.time() - t0, 2)
        return self.stats


# ------------------------------------------------------------------ entry points
def full_scan(conn):
    return Ingester(conn).full_scan()


def ingest_session_file(conn, path):
    """Ingest one main transcript (and its subagents) now; used for live tails and before forking."""
    ing = Ingester(conn)
    r = ing.ingest_transcript(path)
    if not conn.in_transaction:
        pdir = os.path.dirname(path)
        ing.scan_subagents(pdir, os.path.basename(path)[:-6], os.path.basename(pdir))
        commit_link_after_ingest(conn)
    return r


def commit_link_after_ingest(conn):
    """Commit link (docs/features/commit-link.md): method 1 over new Bash calls, attribution for new Edit / Write
    calls. Never raises into ingest."""
    try:
        from ... import commits
        return commits.after_ingest(conn)
    except Exception:  # noqa: BLE001 - logged by commits; ingest goes on
        return None


def session_file_path(conn, session_id):
    """Where a session's main transcript is (or will be)."""
    p = db.one(conn, "SELECT f.path FROM session s JOIN source_file f ON f.file_id = s.file_id WHERE s.session_id = ?", session_id)
    if p:
        return p
    p = paths.find_transcript(session_id)
    if p:
        return p
    row = conn.execute("""SELECT p.dir_path FROM cc_session cs JOIN cc_project p ON p.cc_project_id = cs.cc_project_id
                          WHERE cs.session_id = ?""", (session_id,)).fetchone()
    return os.path.join(row[0], session_id + ".jsonl") if row else None


def tail_sessions(conn, session_ids):
    out = {}
    for sid in session_ids:
        p = session_file_path(conn, sid)
        if p and (os.path.exists(p) or db.one(conn, "SELECT 1 FROM source_file WHERE path = ?", p)):
            out[sid] = ingest_session_file(conn, p)
    return out

