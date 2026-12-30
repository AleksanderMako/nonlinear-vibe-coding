"""The provider interface (docs/features/provider-interface.md): everything the app needs from one coding tool.

A provider subclasses Provider (or duck-types it) and is registered through forks.providers. The core only
ever talks to a Provider; it never imports a provider package. Abstract members raise NotImplementedError;
the optional ones have defaults a simple provider can live with.
"""

CAPABILITIES = frozenset({"headless", "interactive", "images", "prefix_fork", "lean_fork"})
PRESETS = ("settings", "auto", "edits", "tools", "bypass")
RUN_FIELDS = ("reported_native_session_id", "reported_cli_version", "reported_model", "result_status",
              "result_is_error", "result_cost_usd", "result_duration_ms", "result_duration_api_ms",
              "result_num_turns", "result_text")


class ProviderError(ValueError):
    """A provider refused a request (unknown model, bad image, unsupported capability)."""


class Provider:
    # ---------------------------------------------------------------- identity
    key = ""                    # [a-z][a-z0-9_]*, the provider.provider_key
    label = ""
    vendor = None
    data_location = None
    storage_format = "other"    # jsonl | json | sqlite | markdown | other
    output_format = None        # stored in run.output_format for headless runs
    capabilities = frozenset()  # subset of CAPABILITIES
    summarizer_key = None       # forks.summarize registry key this provider registers, or None

    def can(self, capability):
        return capability in self.capabilities

    def install(self, conn):
        """Rule 4: the provider row, its file kinds and its permission_preset_args, idempotently."""
        raise NotImplementedError

    def executable(self):
        """Path of the tool's CLI; FileNotFoundError when it is not installed."""
        raise NotImplementedError

    # ---------------------------------------------------------------- sessions and files
    def register_session(self, conn, session_id, cwd):
        raise NotImplementedError

    def transcript_path(self, cwd, session_id):
        raise NotImplementedError

    def find_transcript(self, session_id):
        raise NotImplementedError

    def session_file_path(self, conn, session_id):
        from .. import db
        p = db.one(conn, "SELECT f.path FROM session s JOIN source_file f ON f.file_id = s.file_id WHERE s.session_id = ?",
                   session_id)
        return p or self.find_transcript(session_id)

    def is_transcript_path(self, path):
        raise NotImplementedError

    def servable_image(self, path):
        return None

    def live_session_ids(self, conn):
        """Sessions open in one of the tool's own processes right now (tailed like running ones); optional."""
        return []

    # ---------------------------------------------------------------- ingest
    def full_scan(self, conn):
        raise NotImplementedError

    def ingest_session_file(self, conn, path):
        raise NotImplementedError

    def tail_sessions(self, conn, session_ids):
        out = {}
        for sid in session_ids:
            p = self.session_file_path(conn, sid)
            if p:
                out[sid] = self.ingest_session_file(conn, p)
        return out

    def maintain_search_docs(self, conn):
        return {}

    # ---------------------------------------------------------------- runs
    def default_model(self, conn, cwd):
        """The model the tool's own settings select for a directory, or None; optional."""
        return None

    def check_model(self, model):
        return model or None

    def clean_images(self, images):
        if images:
            if not self.can("images"):
                raise ProviderError(f"provider {self.key} cannot images")
            raise NotImplementedError
        return []

    def build_argv(self, mode, session_id, prompt, model, preset_argv, image_blocks, add_dirs=()):
        raise NotImplementedError

    def permission_argv(self, session_id, adapter_env):
        """argv, added after the preset's, that makes a headless run ask the app before a tool call its preset does not
        cover, through an adapter process (environment: adapter_env) calling permissions.decide(); [] = cannot ask."""
        return []

    def child_env(self, executable):
        import os
        env = dict(os.environ)
        env["PATH"] = os.path.dirname(executable) + os.pathsep + env.get("PATH", "")
        return env

    def parse_output(self, path, max_bytes=None):
        raise NotImplementedError

    def interactive_command(self, cwd, mode, session_id, model, preset_argv, add_dirs=(), prompt_file=None):
        raise NotImplementedError

    def resume_command(self, cwd, session_id):
        return self.interactive_command(cwd, "resume", session_id, None, [])

    # ---------------------------------------------------------------- forks
    def copy_prefix(self, parent_path, cut_line, new_id):
        raise NotImplementedError

    def write_lean(self, parent_path, cut_line, new_id, summary_text, pre_tokens):
        raise NotImplementedError

    # ---------------------------------------------------------------- models
    def model_table(self, conn):
        return {}

    def context_window(self, model, table):
        e = (table or {}).get(model) if isinstance(table, dict) else None
        w = e.get("context_window") if isinstance(e, dict) else None
        return w if isinstance(w, int) and w > 0 else None

    def __repr__(self):
        return f"<Provider {self.key}>"
