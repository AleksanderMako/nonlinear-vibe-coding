"""Read-only ingestion of local Codex rollout JSONL transcripts."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from ... import db, present
from ...ingest import files
from ..base import Provider
from ..writer import maintain_tool_output


KIND = "codex_transcript"


def app_id(thread_id):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "codex:" + thread_id))


def roots():
    home = Path(os.environ.get("CLAUDE_FORKS_CODEX_DIR") or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return [home / "sessions", home / "archived_sessions"]


def metadata(path):
    with open(path, "rb") as stream:
        header = stream.readline()
    if not header.endswith(b"\n"):
        return None  # The writer hasn't finished its first record yet.
    record = json.loads(header)
    meta = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
    if not isinstance(meta, dict) or not isinstance(meta.get("id"), str) or not meta["id"]:
        raise ValueError("missing Codex thread metadata")
    return meta


def message_text(content):
    return "\n".join(b["text"] for b in content or [] if isinstance(b, dict)
                     and b.get("type") in ("text", "Text", "input_text", "output_text")
                     and isinstance(b.get("text"), str)).strip()


@dataclass
class RolloutBlock:
    role: str
    kind: str
    item_id: str | None
    text: str | None = None
    call_id: str | None = None
    name: str | None = None
    args: str | None = None


def projected_block(kind, payload, paginated):
    """Return one visible block per item. Paginated rollouts also carry model-input echoes."""
    item = payload
    if kind == "event_msg" and payload.get("type") == "item_completed" and paginated:
        item = payload.get("item") or {}
        role = {"UserMessage": "human", "AgentMessage": "assistant"}.get(item.get("type"))
    elif kind == "response_item" and payload.get("type") == "message" and not paginated:
        role = {"user": "human", "assistant": "assistant"}.get(payload.get("role"))
    elif kind == "response_item" and payload.get("call_id"):
        typ = payload.get("type")
        if typ in ("function_call", "custom_tool_call"):
            args = payload.get("arguments", payload.get("input", ""))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    pass  # Custom tools also accept plain text.
            return RolloutBlock("assistant", "tool_call", item.get("id"), call_id=payload["call_id"],
                                name=payload.get("name"), args=json.dumps(args, ensure_ascii=False))
        if typ in ("function_call_output", "custom_tool_call_output"):
            output = payload.get("output", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            return RolloutBlock("tool_result", "tool_result", item.get("id"), output, call_id=payload["call_id"])
        return None
    else:
        return None
    if role:
        text = message_text(item.get("content"))
        if text and not (role == "human" and not paginated and text.startswith(("<environment_context>", "# AGENTS.md instructions for "))):
            return RolloutBlock(role, "text", item.get("id"), text)
    return None


class CodexProvider(Provider):
    key = "codex"
    label = "Codex"
    vendor = "openai"
    storage_format = "jsonl"

    def executable(self):
        return shutil.which("codex")

    def install(self, conn):
        with db.write(conn):
            conn.execute("""INSERT OR IGNORE INTO provider
                            (provider_key, label, vendor, storage_format, has_ingester, has_runner, adapter_module)
                            VALUES ('codex', 'Codex', 'openai', 'jsonl', 1, 0, ?)""", (__name__,))
            conn.execute("""INSERT OR IGNORE INTO file_kind (kind, provider, incremental, description)
                            VALUES (?, 'codex', 1, 'Local Codex rollout')""", (KIND,))

    def is_transcript_path(self, path):
        p = Path(path).resolve()
        return p.match("rollout-*.jsonl") and any(root.resolve() in p.parents for root in roots())

    def _paths(self):
        for root in roots():
            for path in root.rglob("rollout-*.jsonl"):
                if path.is_file() and self.is_transcript_path(path):
                    yield str(path.resolve())

    def find_transcript(self, session_id):
        for path in self._paths():
            try:
                meta = metadata(path)
            except (OSError, ValueError):
                continue  # The next sweep records per-file errors.
            if meta and app_id(meta["id"]) == session_id:
                return path
        return None

    def maintain_search_docs(self, conn):
        return maintain_tool_output(conn, self.key, present.clean_text)

    def full_scan(self, conn):
        seen = set()
        stats = {}
        for path in self._paths():
            seen.add(path)
            status = self._ingest(conn, path)
            stats[status] = stats.get(status, 0) + 1
        stats["missing"] = files.mark_unseen_missing(conn, files.machine_id(conn), self.key, [KIND], seen)
        return stats

    def ingest_session_file(self, conn, path):
        if not self.is_transcript_path(path):
            raise ValueError("invalid Codex rollout path")
        status = self._ingest(conn, os.path.realpath(path))
        return status if status in ("error", "missing") else "ok"

    def _ingest(self, conn, path):
        mid = files.machine_id(conn)
        sid = directory = turn = parent = None
        paginated = False
        index_tools = db.get_setting(conn, "index_tool_output", False)

        def bind(fid):
            nonlocal sid, directory, turn, parent, paginated
            meta = metadata(path)
            if meta is None:
                return
            sid = app_id(meta["id"])
            paginated = meta.get("history_mode") == "paginated"
            if meta.get("cwd"):
                conn.execute("INSERT OR IGNORE INTO directory (machine_id, path) VALUES (?, ?)", (mid, meta["cwd"]))
                directory = db.one(conn, "SELECT directory_id FROM directory WHERE machine_id = ? AND path = ?", mid, meta["cwd"])
            old = conn.execute("""SELECT f.file_id, f.path FROM session s JOIN source_file f USING(file_id)
                                  WHERE s.session_id = ? AND f.file_id <> ?""", (sid, fid)).fetchone()
            if old:
                if os.path.isfile(old["path"]):
                    raise ValueError("multiple rollouts claim the same Codex thread")
                # Codex moves a rollout when archiving it. Replace the old projection atomically.
                conn.execute("DELETE FROM source_file WHERE file_id = ?", (old["file_id"],))
            conn.execute("""INSERT INTO session (session_id, provider, native_session_id, file_id, launch_directory_id)
                            VALUES (?, 'codex', ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET
                            file_id=excluded.file_id, launch_directory_id=excluded.launch_directory_id""",
                         (sid, meta["id"], fid, directory))
            last = conn.execute("SELECT native_id, turn_id FROM entry WHERE file_id = ? ORDER BY seq DESC LIMIT 1", (fid,)).fetchone()
            if last:
                parent, turn = last

        def line(fid, seq, offset, raw):
            nonlocal turn, parent
            if seq == 0 or not raw.strip():
                return
            record = json.loads(raw)
            kind, payload = record.get("type"), record.get("payload")
            if not isinstance(payload, dict):
                return
            context = kind == "turn_context"
            if context:
                turn = payload.get("turn_id")
            block = projected_block(kind, payload, paginated)
            if not context and block is None:
                return
            # Old rollouts can lack item ids. Anchor them to the record as well as its position.
            key = block.item_id if block else None
            if not key:
                key = f"{seq}-{hashlib.sha256(raw).hexdigest()[:16]}"
            native = f"{sid}:{block.kind if block else kind}:{key}"
            if db.one(conn, "SELECT 1 FROM entry WHERE file_id = ? AND native_id = ?", fid, native):
                return
            turn = payload.get("turn_id") or turn
            eid = conn.execute("""INSERT INTO entry (file_id, seq, session_id, native_id, parent_native_id, native_type,
                                  role, timestamp, directory_id, turn_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                               (fid, seq, sid, native, parent, payload.get("type", kind), block.role if block else "context",
                                record["timestamp"], directory, turn)).lastrowid
            parent = native
            if block is None:
                return
            bid = conn.execute("""INSERT INTO content_block (entry_id, position, block_type, text, call_id, tool_name, input_json)
                                  VALUES (?, 0, ?, ?, ?, ?, ?)""",
                               (eid, block.kind, block.text, block.call_id, block.name, block.args)).lastrowid
            search_kind = {"human": "prompt", "assistant": "reply", "tool_result": "tool_output"}[block.role]
            body = present.clean_text(block.text or "")
            if body and (index_tools or search_kind != "tool_output"):
                conn.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, ?, ?)", (bid, search_kind, body))

        return files.ingest_incremental(conn, mid, self.key, KIND, path, bind, line)


PROVIDER = CodexProvider()
