"""One-time import of the legacy forks.json and prompts/ (design §8.5).

Guarded by app_setting.legacy_import_done, checked inside BEGIN IMMEDIATE so exactly one
process imports. Afterwards forks.json is renamed forks.json.migrated and prompts/ is kept:
both stay as the last recovery source (design §7.3) and the app never reads them again
unless the database has to be rebuilt without a backup or export.
"""
import json
import os

from . import config, db
from .providers.claude_code import ingest as cc_ingest, paths, runner


def legacy_files():
    d = config.legacy_dir()
    for name in ("forks.json", "forks.json.migrated"):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p, os.path.join(d, "prompts")
    return None, os.path.join(d, "prompts")


def _load(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _session_placeholder(conn, ing, sid, path_hint):
    conn.execute("INSERT INTO session (session_id, provider, native_session_id) VALUES (?, 'claude_code', ?) ON CONFLICT DO NOTHING",
                 (sid, sid))
    if path_hint and not db.one(conn, "SELECT 1 FROM cc_session WHERE session_id = ?", sid):
        pid = ing.project(os.path.basename(os.path.dirname(path_hint)))
        conn.execute("INSERT INTO cc_session (session_id, cc_project_id) VALUES (?, ?) ON CONFLICT DO NOTHING", (sid, pid))


def import_legacy(conn):
    """Returns a summary dict; does nothing when already done."""
    if db.get_setting(conn, "legacy_import_done") is not None:
        return {"state": "already_done"}
    src, prompts_dir = legacy_files()
    forks = _load(src) if src else {}
    # Make sure the transcripts the import resolves against are ingested (outside the guard lock).
    for fid, f in forks.items():
        if not isinstance(f, dict):
            continue
        for sid in (fid, f.get("source")):
            if isinstance(sid, str) and paths.UUID_RE.match(sid):
                p = paths.find_transcript(sid)
                if p:
                    cc_ingest.ingest_session_file(conn, p)
    ing = cc_ingest.Ingester(conn)
    imported = []
    with db.write(conn):
        if db.get_setting(conn, "legacy_import_done") is not None:  # another process won the race
            return {"state": "already_done"}
        for sid, f in forks.items():
            if not isinstance(f, dict) or not paths.UUID_RE.match(sid):
                continue
            hint = paths.find_transcript(sid) or f.get("path")
            _session_placeholder(conn, ing, sid, hint)
            created = db.now_iso(float(f["created"])) if isinstance(f.get("created"), (int, float)) else db.now_iso()
            question = (f.get("question") or "").strip() or "(no question recorded)"
            pfile = os.path.join(prompts_dir, sid + ".txt")
            composed = None
            if os.path.isfile(pfile):
                with open(pfile, encoding="utf-8", errors="replace") as fh:
                    composed = fh.read()
            perm = f.get("perm") or "settings"
            if not db.one(conn, "SELECT 1 FROM permission_preset WHERE preset_key = ?", perm):
                perm = "settings"
            source = f.get("source")
            if f.get("root") or not source:
                conn.execute("""INSERT INTO app_prompt (session_id, kind, template, question, composed_text, prompt_file_path,
                                is_reconstructed, created_at) VALUES (?, 'new_session', 'verbatim', ?, ?, ?, ?, ?)
                                ON CONFLICT DO NOTHING""",
                             (sid, question, composed if composed is not None else question,
                              pfile if composed is not None else None, int(composed is None), created))
            else:
                _session_placeholder(conn, ing, source, paths.find_transcript(source))
                line = int(f.get("line") or 0)
                pfile_id = db.one(conn, "SELECT file_id FROM session WHERE session_id = ?", source)
                cut = conn.execute("SELECT native_id, native_type FROM entry WHERE file_id = ? AND seq = ? AND thread_key = ''",
                                   (pfile_id, line)).fetchone() if pfile_id else None
                cut_native = cut["native_id"] if cut else None
                role = f.get("role") if f.get("role") in ("user", "assistant") else None
                if role is None and cut and cut["native_type"] in ("user", "assistant"):
                    role = cut["native_type"]
                inherited = None
                if pfile_id:
                    inherited = db.one(conn, """SELECT count(*) FROM transcript_line WHERE file_id = ? AND line_no <= ?
                                                AND byte_length > 0""", pfile_id, line)
                inherited = inherited or line + 1
                selection = (f.get("selection") or "")[:2000] or "-"
                offset = f.get("offset") if isinstance(f.get("offset"), int) and f.get("offset") >= 0 else None
                anchor_id = conn.execute("""INSERT INTO anchor (session_id, entry_native_id, seq, selection_text, char_offset, created_at)
                                            VALUES (?, ?, ?, ?, ?, ?) RETURNING anchor_id""",
                                         (source, cut_native or "", line, selection, offset, created)).fetchone()[0]
                conn.execute("DELETE FROM fork WHERE session_id = ? AND created_by <> 'app'", (sid,))
                conn.execute("""INSERT INTO fork (session_id, parent_session_id, cut_native_id, cut_seq, cut_role, inherited_until_seq,
                                anchor_id, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'app', ?)
                                ON CONFLICT DO NOTHING""",
                             (sid, source, cut_native, line, role, inherited, anchor_id, created))
                if composed is None:
                    composed = runner.build_prompt(selection, question, role or "assistant")
                    reconstructed = 1
                else:
                    reconstructed = 0
                conn.execute("""INSERT INTO app_prompt (session_id, kind, template, anchor_id, question, composed_text, prompt_file_path,
                                is_reconstructed, created_at) VALUES (?, 'fork_opening', 'fork_quote_v1', ?, ?, ?, ?, ?, ?)
                                ON CONFLICT DO NOTHING""",
                             (sid, anchor_id, question, composed, pfile if not reconstructed else None, reconstructed, created))
            conn.execute("""INSERT INTO session_pref (session_id, model, permission_preset, updated_at) VALUES (?, ?, ?, ?)
                            ON CONFLICT DO NOTHING""", (sid, f.get("model") or None, perm, created))
            imported.append(sid)
        conn.execute("INSERT INTO app_setting (key, value_json) VALUES ('legacy_import_done', ?)",
                     (json.dumps({"at": db.now_iso(), "source": src, "sessions": len(imported)}),))
    renamed = None
    if src and src.endswith("forks.json") and not os.path.exists(src + ".migrated"):
        os.replace(src, src + ".migrated")
        renamed = src + ".migrated"
    return {"state": "imported", "source": src, "sessions": len(imported), "renamed_to": renamed}
