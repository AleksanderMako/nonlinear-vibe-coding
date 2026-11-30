"""Claude Code adapter, runner side (design §11.5): argv, stream-json in/out, terminal launches.

Headless runs:
  claude -p --{session-id|resume} <id> --output-format stream-json --verbose [--model M] <preset argv> [--add-dir D...] -- "<prompt>"
--add-dir: directories the session already worked in (actions.session_dirs), so a headless resume may
read and run there; it cannot show the approval prompt an interactive session would.
With images the prompt goes on stdin as a stream-json user message (--input-format stream-json).
Verified event fields (claude 2.1.326): system/init {session_id, model, claude_code_version};
result {subtype, is_error, total_cost_usd, duration_ms, duration_api_ms, num_turns, result}.
"""
import glob
import json
import os
import re
import shutil
import subprocess

MODEL_RE = re.compile(r"^[A-Za-z0-9.\-_\[\]]{1,64}$")
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
IMAGE_MAX_B64 = 8 * 1024 * 1024
WARP_LAUNCH_DIR = os.path.expanduser("~/.warp/launch_configurations")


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


def interactive_argv(mode, session_id, model, add_dirs=()):
    argv = ["claude", "--session-id" if mode == "new" else "--resume", session_id]
    if model:
        argv += ["--model", check_model(model)]
    if add_dirs:
        argv += ["--add-dir", *add_dirs]
    return argv


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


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


def launch_warp(session_id, cwd, command):
    """Open a Warp tab running the command, via a launch configuration; falls back to Terminal."""
    name = "claude-fork-" + session_id[:8]
    os.makedirs(WARP_LAUNCH_DIR, exist_ok=True)
    yaml = ("---\n"
            f"name: {name}\n"
            "windows:\n"
            "  - tabs:\n"
            f"      - title: fork {session_id[:8]}\n"
            "        layout:\n"
            f"          cwd: {json.dumps(cwd)}\n"
            "          commands:\n"
            f"            - exec: {json.dumps(command)}\n")
    with open(os.path.join(WARP_LAUNCH_DIR, name + ".yaml"), "w") as f:
        f.write(yaml)
    try:
        subprocess.run(["open", f"warp://launch/{name}"], check=True, timeout=10)
        return "warp"
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired):
        return launch_terminal(command)


def launch_terminal(command):
    script = command.replace("\\", "\\\\").replace('"', '\\"')
    osa = f'tell application "Terminal"\nactivate\ndo script "{script}"\nend tell'
    try:
        subprocess.run(["osascript", "-e", osa], check=True, timeout=10)
        return "terminal"
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired):
        return None


def build_prompt(selection, question, role):
    """The fork_quote_v1 template."""
    who = "your earlier reply" if role == "assistant" else "my earlier message"
    quoted = "\n".join("> " + line for line in selection.strip().splitlines())
    return ("I'm picking this conversation up from a specific point. "
            f"Regarding this passage from {who}:\n\n{quoted}\n\n{question.strip()}\n")
