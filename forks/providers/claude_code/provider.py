"""The Claude Code provider (docs/features/provider-interface.md): the interface over the adapter modules
ingest.py, paths.py, runner.py, fork.py, models.py and summarizer.py. Nothing here changes what those do."""
import os
import shutil

from forks import config

from .. import base
from . import fork, ingest, models, paths, runner, summarizer  # noqa: F401 - summarizer registers itself

FILE_KINDS = (
    ("cc_transcript", 1, "projects/<enc>/<session>.jsonl"),
    ("cc_subagent_transcript", 1, "projects/<enc>/<session>/subagents/agent-<id>.jsonl"),
    ("cc_subagent_meta", 0, "projects/<enc>/<session>/subagents/agent-<id>.meta.json"),
    ("cc_sessions_index", 0, "projects/<enc>/sessions-index.json"),
    ("cc_history", 1, "~/.claude/history.jsonl"),
    ("cc_settings", 0, "settings.json / settings.local.json (user and project)"),
    ("cc_instructions", 0, "CLAUDE.md files and projects/<enc>/memory/*.md"),
    ("cc_process_lock", 0, "~/.claude/sessions/<pid>.json"),
    ("cc_paste", 0, "~/.claude/paste-cache/<hash>.txt"),
    ("cc_image", 0, "/private/tmp/claude-<uid>/<enc>/<session>/images/<n>.png"),
)
PRESET_ARGV = {
    "settings": [],
    "auto": ["--permission-mode", "auto"],
    "edits": ["--permission-mode", "acceptEdits"],
    "tools": ["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"],
    "bypass": ["--dangerously-skip-permissions"],
}


def _config_prefix():
    return "" if config.claude_dir_is_default() else f"CLAUDE_CONFIG_DIR={runner.sh_quote(config.claude_dir())} "


class ClaudeCode(base.Provider):
    key = "claude_code"
    label = "Claude Code"
    vendor = "anthropic"
    data_location = "~/.claude (projects/, history.jsonl, settings.json, sessions/), /private/tmp/claude-<uid>"
    storage_format = "jsonl"
    output_format = "stream-json"
    capabilities = frozenset({"headless", "interactive", "images", "prefix_fork", "lean_fork"})
    summarizer_key = summarizer.ClaudeCodeHeadless.key

    # ---------------------------------------------------------------- identity
    def install(self, conn):
        from forks import db
        with db.write(conn):
            conn.execute("""INSERT INTO provider (provider_key, label, vendor, data_location, storage_format, has_ingester,
                            has_runner, adapter_module) VALUES (?, ?, ?, ?, ?, 1, 1, 'forks.providers.claude_code')
                            ON CONFLICT DO NOTHING""", (self.key, self.label, self.vendor, self.data_location, self.storage_format))
            for kind, inc, desc in FILE_KINDS:
                conn.execute("INSERT INTO file_kind (kind, provider, incremental, description) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                             (kind, self.key, inc, desc))
            for preset, argv in PRESET_ARGV.items():
                if db.one(conn, "SELECT 1 FROM permission_preset WHERE preset_key = ?", preset):
                    import json
                    conn.execute("INSERT INTO permission_preset_args (preset_key, provider, argv_json) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                                 (preset, self.key, json.dumps(argv)))

    def executable(self):
        p = runner.find_claude()
        if os.sep not in p and not shutil.which(p):
            raise FileNotFoundError("claude is not installed")
        return p

    # ---------------------------------------------------------------- sessions and files
    def register_session(self, conn, session_id, cwd):
        ing = ingest.Ingester(conn)
        enc = os.path.basename(os.path.dirname(cwd)) if paths.is_transcript_path(cwd) else paths.encode_cwd(os.path.realpath(cwd))
        pid = ing.project(enc)
        conn.execute("INSERT INTO session (session_id, provider, native_session_id) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                     (session_id, self.key, session_id))
        conn.execute("INSERT INTO cc_session (session_id, cc_project_id) VALUES (?, ?) ON CONFLICT DO NOTHING", (session_id, pid))

    def transcript_path(self, cwd, session_id):
        return paths.transcript_path(cwd, session_id)

    def find_transcript(self, session_id):
        return paths.find_transcript(session_id)

    def session_file_path(self, conn, session_id):
        return ingest.session_file_path(conn, session_id)

    def is_transcript_path(self, path):
        return paths.is_transcript_path(path)

    def servable_image(self, path):
        if not paths.is_servable_image(path):
            return None
        return paths.IMAGE_EXT[os.path.realpath(path).rsplit(".", 1)[-1].lower()]

    def live_session_ids(self, conn):
        return [r[0] for r in conn.execute("SELECT p.session_id FROM cc_process p JOIN session s ON s.session_id = p.session_id")]

    # ---------------------------------------------------------------- ingest
    def full_scan(self, conn):
        return ingest.full_scan(conn)

    def ingest_session_file(self, conn, path):
        return ingest.ingest_session_file(conn, path)

    def tail_sessions(self, conn, session_ids):
        return ingest.tail_sessions(conn, session_ids)

    def maintain_search_docs(self, conn):
        return ingest.Ingester(conn).maintain_search_docs()

    # ---------------------------------------------------------------- runs
    SETTINGS_PRECEDENCE = ("managed", "project_local", "project", "user_local", "user")

    def default_model(self, conn, cwd):
        """The model Claude Code's settings select for a directory (ANTHROPIC_MODEL, then settings files
        by precedence: managed > project local > project > user local > user), or None."""
        env = os.environ.get("ANTHROPIC_MODEL")
        if env and runner.MODEL_RE.match(env):
            return env
        rows = conn.execute("""SELECT sf.scope, sf.default_model FROM cc_settings_file sf
                               JOIN source_file f ON f.file_id = sf.file_id AND f.status = 'ok'
                               LEFT JOIN directory d ON d.directory_id = sf.directory_id
                               WHERE sf.default_model IS NOT NULL AND (sf.directory_id IS NULL OR d.path = ?)""",
                            (cwd,)).fetchall()
        by_scope = {r["scope"]: r["default_model"] for r in rows}
        for scope in self.SETTINGS_PRECEDENCE:
            m = by_scope.get(scope)
            if m and runner.MODEL_RE.match(m):
                return m
        return None

    def check_model(self, model):
        return runner.check_model(model)

    def clean_images(self, images):
        return runner.clean_images(images)

    def build_argv(self, mode, session_id, prompt, model, preset_argv, image_blocks, add_dirs=()):
        return runner.build_argv(mode, session_id, prompt, model, preset_argv, image_blocks, add_dirs=add_dirs)

    def permission_argv(self, session_id, adapter_env):
        return runner.permission_argv(session_id, adapter_env)

    def child_env(self, executable):
        return runner.child_env(executable, None if config.claude_dir_is_default() else config.claude_dir())

    def parse_output(self, path, max_bytes=None):
        return runner.parse_output(path, max_bytes=max_bytes)

    def interactive_command(self, cwd, mode, session_id, model, preset_argv, add_dirs=(), prompt_file=None):
        iargv = runner.interactive_argv(mode, session_id, model, add_dirs) + list(preset_argv or [])
        return runner.interactive_command(cwd, [_config_prefix() + iargv[0]] + [runner.sh_quote(a) if " " in a else a for a in iargv[1:]],
                                          prompt_file)

    def interactive_argv(self, mode, session_id, model, preset_argv, add_dirs=()):
        """The bare argv behind interactive_command (recorded on the run row)."""
        return runner.interactive_argv(mode, session_id, model, add_dirs) + list(preset_argv or [])

    def resume_command(self, cwd, session_id):
        return f"cd {runner.sh_quote(cwd)} && {_config_prefix()}claude --resume {session_id}"

    # ---------------------------------------------------------------- forks
    def copy_prefix(self, parent_path, cut_line, new_id):
        return fork.copy_prefix(parent_path, cut_line, new_id)

    def write_lean(self, parent_path, cut_line, new_id, summary_text, pre_tokens):
        return fork.write_lean(parent_path, cut_line, new_id, summary_text, pre_tokens)

    # ---------------------------------------------------------------- models
    def model_table(self, conn):
        """Claude Code's own table: {"version", "models", "source", ...} (models.table), not the flat spec shape;
        context_window() reads it with models.window_for."""
        return models.table(conn)

    def context_window(self, model, table):
        if isinstance(table, dict) and isinstance(table.get("models"), dict):
            return models.window_for(model, table["models"])
        return super().context_window(model, table)


PROVIDER = ClaudeCode()
