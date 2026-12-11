"""Opening a shell command in a terminal (provider-neutral, docs/features/provider-interface.md rule 7):
Warp through a launch configuration, Terminal.app through AppleScript."""
import json
import os
import subprocess

WARP_LAUNCH_DIR = os.path.expanduser("~/.warp/launch_configurations")


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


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
