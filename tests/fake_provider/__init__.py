"""A second provider ("fake") written from docs/features/provider-interface.md alone.

It knows nothing of the app beyond the public interface the spec names: it subclasses
`forks.providers.base.Provider`, stores messages through `forks.providers.writer.TranscriptWriter`,
and runs `tests/fake_provider/fakecli.py` headlessly. Its data directory is `$FAKE_PROVIDER_DIR`;
its transcripts are one JSON object per line:

    {"id": "m1", "parent": null, "role": "user"|"assistant", "text": "...", "ts": "<ISO UTC>", "cwd": "..."}

Capabilities: headless, prefix_fork, lean_fork (deliberately no `images` and no `interactive`).
`tests.fake_provider.nofork` exposes a sibling provider without the fork capabilities.
"""
import json
import os
import re
import sys

from forks.providers.base import Provider
from forks.providers.writer import TranscriptWriter

HERE = os.path.dirname(os.path.abspath(__file__))
FAKECLI = os.path.join(HERE, "fakecli.py")
PRESETS = ("auto", "bypass", "edits", "settings", "tools")
MODEL_RE = re.compile(r"^[A-Za-z0-9.-]{1,32}$")
ROLE_TO_WRITER = {"user": "human", "assistant": "assistant"}


def _read_lines(path):
    with open(path, encoding="utf-8") as f:
        raw = f.read().split("\n")
    if raw and raw[-1] == "":
        raw.pop()
    return [json.loads(line) for line in raw]


class FakeProvider(Provider):
    # ---- Identity ------------------------------------------------------------------
    key = "fake"
    label = "Fake CLI"
    vendor = "test"
    storage_format = "jsonl"
    output_format = "fake-json"
    capabilities = frozenset({"headless", "prefix_fork", "lean_fork"})
    summarizer_key = None
    adapter_module = "tests.fake_provider"
    subdir = None          # None: the data directory is $FAKE_PROVIDER_DIR itself

    IDENTITY = ("key", "label", "vendor", "storage_format", "output_format", "capabilities", "summarizer_key")

    def __init__(self):
        try:
            super().__init__()
        except TypeError:
            pass
        for name in self.IDENTITY:          # whatever the base __init__ set, this class's values win
            setattr(self, name, getattr(type(self), name))

    def data_dir(self):
        base = os.environ.get("FAKE_PROVIDER_DIR") or os.path.join(os.path.expanduser("~"), ".fake-provider")
        return os.path.join(base, self.subdir) if self.subdir else base

    @property
    def data_location(self):
        return self.data_dir()

    @data_location.setter
    def data_location(self, value):
        pass                                # always derived from the environment

    def install(self, conn):
        conn.execute(
            "INSERT INTO provider (provider_key, label, vendor, data_location, storage_format, has_ingester, "
            "has_runner, adapter_module) VALUES (?, ?, ?, ?, ?, 1, 1, ?) ON CONFLICT DO NOTHING",
            (self.key, self.label, self.vendor, self.data_dir(), self.storage_format, self.adapter_module))
        conn.execute(
            "INSERT INTO file_kind (kind, provider, incremental, description) VALUES (?, ?, 1, ?) "
            "ON CONFLICT DO NOTHING",
            (self.key + "_transcript", self.key, "main transcript of the fake CLI"))
        for preset in PRESETS:
            conn.execute(
                "INSERT INTO permission_preset_args (preset_key, provider, argv_json) VALUES (?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (preset, self.key, json.dumps(["--perm", preset])))

    def executable(self):
        if not os.path.exists(sys.executable):
            raise FileNotFoundError(sys.executable)
        return sys.executable

    # ---- Sessions and files ------------------------------------------------------------
    def register_session(self, conn, session_id, cwd):
        conn.execute("INSERT OR IGNORE INTO session (session_id, provider, native_session_id) VALUES (?, ?, ?)",
                     (session_id, self.key, session_id))

    def transcript_path(self, cwd, session_id):
        return os.path.join(self.data_dir(), session_id + ".jsonl")

    def find_transcript(self, session_id):
        p = self.transcript_path(None, session_id)
        return p if os.path.isfile(p) else None

    def session_file_path(self, conn, session_id):
        row = conn.execute(
            "SELECT sf.path FROM session s JOIN source_file sf ON sf.file_id = s.file_id "
            "WHERE s.session_id = ? AND s.provider = ?", (session_id, self.key)).fetchone()
        if row is not None and row[0]:
            return row[0]
        return self.find_transcript(session_id)

    def is_transcript_path(self, path):
        if not isinstance(path, str) or not path.endswith(".jsonl"):
            return False
        real = os.path.realpath(path)
        return os.path.dirname(real) == os.path.realpath(self.data_dir())

    def servable_image(self, path):
        return None

    # ---- Ingest -----------------------------------------------------------------------
    def _already_ingested(self, conn, path):
        row = conn.execute("SELECT size_bytes, status FROM source_file WHERE path = ? AND provider = ?",
                           (path, self.key)).fetchone()
        return row is not None and row[1] == "ok" and row[0] == os.path.getsize(path)

    def full_scan(self, conn):
        d = self.data_dir()
        stats = {"files": 0, "ingested": 0, "skipped": 0, "status": {}}
        if not os.path.isdir(d):
            return stats
        for name in sorted(os.listdir(d)):
            path = os.path.join(d, name)
            if not name.endswith(".jsonl") or not os.path.isfile(path):
                continue
            stats["files"] += 1
            if self._already_ingested(conn, path):
                stats["skipped"] += 1
                continue
            status = self.ingest_session_file(conn, path)
            stats["ingested"] += 1
            stats["status"][status] = stats["status"].get(status, 0) + 1
        return stats

    def ingest_session_file(self, conn, path):
        if not os.path.isfile(path):
            return "missing"
        session_id = os.path.basename(path)[:-len(".jsonl")]
        lines = _read_lines(path)
        cwd = next((o.get("cwd") for o in lines if o.get("cwd")), None) or self.data_dir()
        w = TranscriptWriter(conn, self.key, path, session_id, cwd)
        for o in lines:
            role = ROLE_TO_WRITER[o["role"]]
            extra = {}
            if role == "assistant" and o.get("model"):
                extra["model"] = o["model"]
                extra["usage"] = o.get("usage") or {"input_tokens": 0, "output_tokens": 0}
            w.message(o["id"], o.get("parent"), role, o.get("text", ""), o["ts"], **extra)
        return w.finish(size_bytes=os.path.getsize(path), lines=len(lines))

    def tail_sessions(self, conn, session_ids):
        for sid in session_ids:
            p = self.find_transcript(sid)
            if p:
                self.ingest_session_file(conn, p)

    def maintain_search_docs(self, conn):
        return {"provider": self.key, "changed": 0}

    # ---- Runs -------------------------------------------------------------------------
    def check_model(self, model):
        if model is None or model == "":
            return None
        if not isinstance(model, str) or not MODEL_RE.match(model):
            raise ValueError("provider %s does not accept model %r" % (self.key, model))
        return model

    def clean_images(self, images):
        if not images:
            return []
        raise ValueError("provider %s cannot images" % self.key)

    def build_argv(self, mode, session_id, prompt, model, preset_argv, image_blocks, add_dirs=()):
        if mode not in ("new", "resume"):
            raise ValueError("bad mode " + repr(mode))
        argv = [sys.executable, FAKECLI, "--mode", mode, "--session", session_id, "--dir", self.data_dir(),
                "--model", model or "fake-1", *list(preset_argv or [])]
        for d in add_dirs or ():
            argv += ["--add-dir", d]
        argv += ["--", prompt]
        return argv, None, None

    def child_env(self, executable):
        env = dict(os.environ)
        env["FAKE_PROVIDER_DIR"] = os.environ.get("FAKE_PROVIDER_DIR", self.data_dir())
        return env

    def parse_output(self, path, max_bytes=None):
        out = {}
        try:
            with open(path, "rb") as f:
                data = f.read() if max_bytes is None else f.read(max_bytes)
        except OSError:
            return out
        text = ""
        for raw in data.decode("utf-8", "replace").split("\n"):
            raw = raw.strip()
            if not raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            if o.get("event") == "init":
                out["reported_native_session_id"] = o.get("session")
                out["reported_cli_version"] = o.get("version")
                out["reported_model"] = o.get("model")
            elif o.get("event") == "done":
                out["result_status"] = o.get("status")
                out["result_is_error"] = 0 if o.get("status") == "success" else 1
                out["result_cost_usd"] = o.get("cost")
                out["result_duration_ms"] = o.get("ms")
                out["result_duration_api_ms"] = o.get("api_ms", o.get("ms"))
                out["result_num_turns"] = o.get("turns")
                text = o.get("text") or ""
        if text:
            out["result_text"] = text
        return out

    def interactive_command(self, cwd, mode, session_id, model, preset_argv, add_dirs=(), prompt_file=None):
        return "cd %s && %s %s --mode %s --session %s" % (cwd, sys.executable, FAKECLI, mode, session_id)

    def resume_command(self, cwd, session_id):
        return "%s %s --mode resume --session %s" % (sys.executable, FAKECLI, session_id)

    # ---- Forks ------------------------------------------------------------------------
    def _cut(self, parent_path, cut_line):
        lines = _read_lines(parent_path)
        if not isinstance(cut_line, int) or cut_line < 0 or cut_line >= len(lines):
            raise ValueError("cut_line %r out of range (%d lines)" % (cut_line, len(lines)))
        cwd = next((o.get("cwd") for o in lines if o.get("cwd")), None) or self.data_dir()
        return lines, cwd, lines[cut_line]["role"]

    def copy_prefix(self, parent_path, cut_line, new_id):
        lines, cwd, cut_type = self._cut(parent_path, cut_line)
        path = self.transcript_path(cwd, new_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(parent_path, encoding="utf-8") as f:
            head = [next(f) for _ in range(cut_line + 1)]
        with open(path, "w", encoding="utf-8") as f:
            for line in head:
                f.write(line if line.endswith("\n") else line + "\n")
        return {"path": path, "inherited_until_seq": cut_line + 1, "dropped_call_ids": [], "cwd": cwd,
                "cut_type": cut_type}

    def write_lean(self, parent_path, cut_line, new_id, summary_text, pre_tokens):
        lines, cwd, cut_type = self._cut(parent_path, cut_line)
        path = self.transcript_path(cwd, new_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"id": "lean-" + new_id[:8], "parent": None, "role": "assistant", "text": summary_text,
                                "ts": lines[cut_line]["ts"], "cwd": cwd}) + "\n")
        return {"path": path, "inherited_until_seq": 1, "dropped_call_ids": [], "cwd": cwd, "cut_type": cut_type}

    # ---- Models -----------------------------------------------------------------------
    def model_table(self, conn):
        return {"fake-1": {"context_window": 1000}}

    def context_window(self, model, table):
        entry = (table or {}).get(model)
        return entry.get("context_window") if isinstance(entry, dict) else None


PROVIDER = FakeProvider()
