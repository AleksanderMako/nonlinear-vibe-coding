"""Claude Code adapter, runner side (design §11.5): argv, stream-json in/out, terminal launches.

Headless runs:
  claude -p --{session-id|resume} <id> --output-format stream-json --verbose [--model M] <preset argv>
    [--mcp-config <json> --permission-prompt-tool <tool>] [--add-dir D...] -- "<prompt>"
The permission flags (docs/features/permission-approval.md) make the CLI ask the app instead of denying.
--add-dir: directories the session already worked in (actions.session_dirs), so a headless resume may
read and run there without asking.
With images the prompt goes on stdin as a stream-json user message (--input-format stream-json).
Verified event fields (claude 2.1.326): system/init {session_id, model, claude_code_version};
result {subtype, is_error, total_cost_usd, duration_ms, duration_api_ms, num_turns, result}.
"""
import glob
import json
import os
import re
import shutil
import sys

from ...prompts import build_prompt  # noqa: F401 - the fork_quote_v1 template lives in the core now
from ...terminal import launch_terminal, launch_warp, sh_quote  # noqa: F401 - terminal launching is core

MODEL_RE = re.compile(r"^[A-Za-z0-9.\-_\[\]]{1,64}$")
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
IMAGE_MAX_B64 = 8 * 1024 * 1024
PERMISSION_SERVER, PERMISSION_TOOL = "forks_permissions", "approve"


def find_claude():
    """The app may be launched without the shell's PATH (e.g. from Finder)."""
    found = shutil.which("claude")
    if found:
        return found
    candidates = glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/claude"))
    candidates += [os.path.expanduser("~/.claude/local/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    for c in sorted(candidates, reverse=True):
        if os.access(c, os.X_OK):
            return c
    return "claude"


def check_model(model):
    if model and not MODEL_RE.match(model):
        raise ValueError("invalid model name")
    return model or None


def clean_images(images):
    """Validate pasted images [{media_type, data(base64)}] into API image blocks."""
    out = []
    for im in images or []:
        mt, data = im.get("media_type"), im.get("data", "")
        if mt not in IMAGE_TYPES:
            raise ValueError(f"unsupported image type: {mt}")
        if not data or len(data) > IMAGE_MAX_B64:
            raise ValueError("image too large (8 MB base64 limit)")
        out.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": data}})
    return out


def build_argv(mode, session_id, prompt, model, preset_argv, image_blocks, executable=None, add_dirs=()):
    """Returns (argv, stdin_format, stdin_payload)."""
    argv = [executable or find_claude(), "-p", "--session-id" if mode == "new" else "--resume", session_id,
            "--output-format", "stream-json", "--verbose"]
    if model:
        argv += ["--model", check_model(model)]
    argv += list(preset_argv)
    if add_dirs:
        argv += ["--add-dir", *add_dirs]  # variadic: one flag, every directory; '--' or the next flag ends it
    if image_blocks:
        argv += ["--input-format", "stream-json"]
        payload = json.dumps({"type": "user", "message": {"role": "user",
                              "content": [{"type": "text", "text": prompt}] + image_blocks}}) + "\n"
        return argv, "stream-json", payload
    argv += ["--", prompt]  # '--' keeps the prompt from being read as a value of a list-valued flag
    return argv, None, None


def permission_argv(session_id, env):
    """--mcp-config is variadic, so it never comes last. --permission-prompt-tool is not in `claude --help`."""
    shim = {"command": sys.executable, "env": env,   # -P: never import from the run's cwd
            "args": ["-P", "-m", "forks.providers.claude_code.permission_shim", "--session", session_id]}
    return ["--mcp-config", json.dumps({"mcpServers": {PERMISSION_SERVER: shim}}),
            "--permission-prompt-tool", f"mcp__{PERMISSION_SERVER}__{PERMISSION_TOOL}"]


def interactive_argv(mode, session_id, model, add_dirs=()):
    argv = ["claude", "--session-id" if mode == "new" else "--resume", session_id]
    if model:
        argv += ["--model", check_model(model)]
    if add_dirs:
        argv += ["--add-dir", *add_dirs]
    return argv


def interactive_command(cwd, argv, prompt_file=None):
    cmd = f"cd {sh_quote(cwd)} && " + " ".join(argv)
    if prompt_file:
        cmd += f" \"$(cat {sh_quote(prompt_file)})\""
    return cmd


def child_env(executable, claude_config_dir=None):
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(executable) + os.pathsep + env.get("PATH", "")
    if claude_config_dir:
        env["CLAUDE_CONFIG_DIR"] = claude_config_dir
    return env


def parse_output(path, max_bytes=None):
    """Read a stream-json stdout file: {reported_*, result_*, result_text} (missing keys absent)."""
    out = {}
    try:
        with open(path, "rb") as f:
            data = f.read() if max_bytes is None else f.read(max_bytes)
    except OSError:
        return out
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if o.get("type") == "system" and o.get("subtype") == "init":
            out["reported_native_session_id"] = o.get("session_id")
            out["reported_model"] = o.get("model")
            out["reported_cli_version"] = o.get("claude_code_version")
        elif o.get("type") == "result":
            out["result_status"] = o.get("subtype")
            out["result_is_error"] = 1 if o.get("is_error") else 0
            cost = o.get("total_cost_usd")
            out["result_cost_usd"] = float(cost) if isinstance(cost, (int, float)) else None
            for k_out, k_in in (("result_duration_ms", "duration_ms"), ("result_duration_api_ms", "duration_api_ms"),
                                ("result_num_turns", "num_turns")):
                v = o.get(k_in)
                out[k_out] = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            out["result_text"] = o.get("result") if isinstance(o.get("result"), str) else None
    return out
