"""TranscriptWriter (docs/features/provider-interface.md): a core helper that stores a provider's messages as
core rows, so an ingester maps its records to calls instead of learning the schema.

One writer per transcript file. message() appends one entry (text block, optional thinking block, search docs,
model_response for an assistant message with a model) and is a no-op for a native_id already stored for the
session, so re-reading a grown file appends only the new messages. finish() marks the source_file 'ok'.
Every call runs in its own BEGIN IMMEDIATE transaction unless the caller already holds one.
"""
import os

from .. import db, present
from ..ingest import files

ROLES = {"human": "human", "user": "human", "assistant": "assistant"}
SEARCH_KIND = {"human": "prompt", "assistant": "reply"}


def maintain_tool_output(conn, provider, clean_text):
    """Apply the shared index_tool_output setting to one provider's stored blocks."""
    added = removed = 0
    with db.write(conn):
        if db.get_setting(conn, "index_tool_output", False):
            rows = conn.execute("""SELECT b.block_id, b.text FROM session s JOIN entry e USING(session_id)
                                   JOIN content_block b USING(entry_id)
                                   LEFT JOIN content_block p ON p.block_id = b.parent_block_id
                                   WHERE s.provider = ? AND b.text IS NOT NULL AND b.text <> ''
                                     AND (b.block_type = 'tool_result' OR (b.block_type = 'text' AND p.block_type = 'tool_result'))
                                     AND NOT EXISTS (SELECT 1 FROM search_doc d WHERE d.block_id = b.block_id)""", (provider,))
            for block_id, text in rows.fetchall():
                body = clean_text(text)
                if body:
                    conn.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, 'tool_output', ?)", (block_id, body))
                    added += 1
        else:
            removed = conn.execute("""DELETE FROM search_doc WHERE kind = 'tool_output' AND block_id IN (
                                      SELECT b.block_id FROM search_doc d JOIN content_block b USING(block_id)
                                      JOIN entry e USING(entry_id) JOIN session s USING(session_id)
                                      WHERE d.kind = 'tool_output' AND s.provider = ?)""", (provider,)).rowcount
    return {"tool_output_added": added, "tool_output_removed": removed}


class TranscriptWriter:
    def __init__(self, conn, provider_key, path, session_id, cwd, native_session_id=None):
        self.conn = conn
        self.provider = provider_key
        self.path = path
        self.session_id = session_id
        self.cwd = cwd
        self.native_session_id = native_session_id or session_id
        self.kind = f"{provider_key}_transcript"
        self.mid = files.machine_id(conn)
        with db.write(conn):
            self._directory_id = self._directory(cwd)
            conn.execute("INSERT INTO session (session_id, provider, native_session_id) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                         (session_id, provider_key, self.native_session_id))
            row = conn.execute("SELECT file_id FROM source_file WHERE machine_id = ? AND path = ?", (self.mid, path)).fetchone()
            if row is None:
                row = conn.execute("""INSERT INTO source_file (machine_id, provider, kind, path, status) VALUES (?, ?, ?, ?, 'pending')
                                      RETURNING file_id""", (self.mid, provider_key, self.kind, path)).fetchone()
            self.file_id = row[0]
            conn.execute("UPDATE session SET file_id = ? WHERE session_id = ? AND file_id IS NOT ?",
                         (self.file_id, session_id, self.file_id))
            if self._directory_id is not None:
                conn.execute("UPDATE session SET launch_directory_id = ? WHERE session_id = ? AND launch_directory_id IS NULL",
                             (self._directory_id, session_id))
            self._seq = (db.one(conn, "SELECT max(seq) FROM entry WHERE file_id = ?", self.file_id) or -1) + 1
            self.stored = 0
            self.skipped = 0

    def _directory(self, path):
        if not path:
            return None
        self.conn.execute("INSERT INTO directory (machine_id, path, exists_on_disk) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                          (self.mid, path, int(os.path.isdir(path))))
        return db.one(self.conn, "SELECT directory_id FROM directory WHERE machine_id = ? AND path = ?", self.mid, path)

    def _model_id(self, name):
        vendor = db.one(self.conn, "SELECT vendor FROM provider WHERE provider_key = ?", self.provider)
        self.conn.execute("INSERT INTO model (name, vendor, family, first_seen_at) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                          (name, vendor, name.split("-")[0] if name else None, db.now_iso()))
        return db.one(self.conn, "SELECT model_id FROM model WHERE name = ?", name)

    def message(self, native_id, parent_native_id, role, text, timestamp, *, native_type=None, model=None, usage=None,
                thinking=None):
        """Append one message; returns the entry id, or None when native_id is already stored (no-op)."""
        role_key = ROLES.get(role)
        if role_key is None:
            raise ValueError(f"role must be human or assistant, not {role!r}")
        if not isinstance(native_id, str) or not native_id:
            raise ValueError("native_id is required")
        c = self.conn
        with db.write(c):
            if c.execute("SELECT 1 FROM entry WHERE session_id = ? AND thread_key = '' AND native_id = ?",
                         (self.session_id, native_id)).fetchone():
                self.skipped += 1
                return None
            seq = self._seq
            self._seq += 1
            response_id = None
            if role_key == "assistant" and model:
                u = usage if isinstance(usage, dict) else {}
                response_id = c.execute("""INSERT INTO model_response (file_id, session_id, native_message_id, model_id, requested_model,
                                           input_tokens, output_tokens, first_seq, last_seq, first_timestamp)
                                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING response_id""",
                                        (self.file_id, self.session_id, native_id, self._model_id(model), model,
                                         int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), seq, seq,
                                         timestamp)).fetchone()[0]
            eid = c.execute("""INSERT INTO entry (file_id, seq, session_id, thread_key, native_id, parent_native_id, native_type, role,
                               timestamp, directory_id, response_id) VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?) RETURNING entry_id""",
                            (self.file_id, seq, self.session_id, native_id, parent_native_id or None,
                             native_type or ("user" if role_key == "human" else "assistant"), role_key, timestamp,
                             self._directory_id, response_id)).fetchone()[0]
            pos = 0
            if thinking:
                bid = c.execute("""INSERT INTO content_block (entry_id, position, block_type, text) VALUES (?, ?, 'thinking', ?)
                                   RETURNING block_id""", (eid, pos, thinking)).fetchone()[0]
                body = present.clean_text(thinking)
                if body:
                    c.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, 'thinking', ?)", (bid, body))
                pos += 1
            bid = c.execute("""INSERT INTO content_block (entry_id, position, block_type, text) VALUES (?, ?, 'text', ?)
                               RETURNING block_id""", (eid, pos, text if isinstance(text, str) else "")).fetchone()[0]
            body = present.clean_text(text if isinstance(text, str) else "")
            if body:
                c.execute("INSERT INTO search_doc (block_id, kind, body) VALUES (?, ?, ?)", (bid, SEARCH_KIND[role_key], body))
            self.stored += 1
            return eid

    def finish(self, size_bytes=None, lines=None):
        """Mark the file ingested; returns 'ok'."""
        c = self.conn
        try:
            st = os.stat(self.path)
            size, mtime, ino, dev = st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev
        except OSError:
            size, mtime, ino, dev = size_bytes, None, None, None
        if size_bytes is not None:
            size = size_bytes
        now = db.now_iso()
        with db.write(c):
            c.execute("""UPDATE source_file SET size_bytes = ?, mtime_ns = ?, inode = ?, device = ?, ingested_offset = ?,
                         ingested_lines = ?, status = 'ok', error = NULL, missing_since = NULL, last_scanned_at = ?,
                         last_ingested_at = ? WHERE file_id = ?""",
                      (size, mtime, ino, dev, size or 0, lines if lines is not None else self._seq, now, now, self.file_id))
        return "ok"
