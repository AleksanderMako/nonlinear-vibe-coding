"""Git hooks for commit link, method 2 (docs/features/commit-link.md).

`python -m forks hook install` writes <app data>/git-hooks/post-commit and post-rewrite and points
`git config --global core.hooksPath` at that directory (the previous value is kept in git-hooks/previous and
restored by `uninstall`). The hooks are POSIX sh with no Python dependency and never fail a commit: they run the
repository's own hook and the previously configured one first (same stdin and arguments), then POST every new
sha to the running app (port from <app data>/port, 2 s timeout) or append the same JSON line to
<app data>/commit-queue.jsonl, which the scheduler sweep drains.

`git config --global` honours GIT_CONFIG_GLOBAL, and CLAUDE_FORKS_HOME moves the hooks directory and the
queue, so tests never touch the real configuration.
"""
import os
import shutil
import subprocess

from . import config

HOOK_NAMES = ("post-commit", "post-rewrite")
MARKER = "claude-session-forks commit hook"


def hooks_dir():
    return os.path.join(config.app_home(), "git-hooks")


def port_path():
    return os.path.join(config.app_home(), "port")


def queue_path():
    return os.path.join(config.app_home(), "commit-queue.jsonl")


def _sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


SCRIPT = r'''#!/bin/sh
# @MARKER@ (written by `python -m forks hook install`; removed by `python -m forks hook uninstall`).
# Records the commit for the app, after running the repository's own hook and the previously configured one.
# It never fails the commit: every path ends in `exit 0`, network calls time out after 2 seconds.
HOOK_NAME=@HOOK@
APP_HOME=@APP_HOME@
HOOKS_DIR="$APP_HOME/git-hooks"
QUEUE="$APP_HOME/commit-queue.jsonl"
PORT_FILE="$APP_HOME/port"

stdin_file=
if [ "$HOOK_NAME" = post-rewrite ]; then
    stdin_file=$(mktemp "${TMPDIR:-/tmp}/forks-hook.XXXXXX" 2>/dev/null) || stdin_file=
    if [ -n "$stdin_file" ]; then cat > "$stdin_file" 2>/dev/null || :; fi
fi

chain() {
    h=$1
    shift
    [ -n "$h" ] && [ -f "$h" ] && [ -x "$h" ] || return 0
    case "$h" in "$HOOKS_DIR"/*) return 0 ;; esac
    if [ -n "$stdin_file" ]; then "$h" "$@" < "$stdin_file"; else "$h" "$@"; fi
    return 0
}

git_dir=$(git rev-parse --path-format=absolute --git-dir 2>/dev/null) || git_dir=
common_dir=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common_dir=
toplevel=$(git rev-parse --show-toplevel 2>/dev/null) || toplevel=

own=
if [ -n "$git_dir" ] && [ -f "$git_dir/hooks/$HOOK_NAME" ]; then own="$git_dir/hooks/$HOOK_NAME"
elif [ -n "$common_dir" ]; then own="$common_dir/hooks/$HOOK_NAME"; fi
chain "$own" "$@"

prev=$(cat "$HOOKS_DIR/previous" 2>/dev/null) || prev=
if [ -n "$prev" ]; then
    case "$prev" in
        "~/"*) prev="$HOME/${prev#\~/}" ;;
        /*) ;;
        *) prev="$toplevel/$prev" ;;
    esac
    [ "$prev/$HOOK_NAME" = "$own" ] || chain "$prev/$HOOK_NAME" "$@"
fi

esc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n\r\t'; }

if [ "$HOOK_NAME" = post-rewrite ]; then
    shas=
    [ -n "$stdin_file" ] && shas=$(awk '{print $2}' "$stdin_file" 2>/dev/null)
else
    shas=$(git rev-parse HEAD 2>/dev/null)
fi
branch=$(git symbolic-ref --short -q HEAD 2>/dev/null) || branch=
if [ -n "$branch" ]; then branch_json="\"$(esc "$branch")\""; else branch_json=null; fi
now=$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)
port=$(cat "$PORT_FILE" 2>/dev/null | tr -cd '0-9') || port=

for sha in $shas; do
    json="{\"sha\":\"$(esc "$sha")\",\"branch\":$branch_json,\"common_dir\":\"$(esc "$common_dir")\",\"toplevel\":\"$(esc "$toplevel")\",\"hook\":\"$HOOK_NAME\",\"time\":\"$now\"}"
    sent=
    if [ -n "$port" ] && command -v curl >/dev/null 2>&1; then
        curl -s -f -o /dev/null --connect-timeout 2 -m 2 -X POST -H 'Content-Type: application/json' \
            --data-binary "$json" "http://127.0.0.1:$port/api/commits" >/dev/null 2>&1 && sent=1
    fi
    if [ -z "$sent" ]; then
        mkdir -p "$APP_HOME" 2>/dev/null
        printf '%s\n' "$json" >> "$QUEUE" 2>/dev/null
    fi
done
[ -n "$stdin_file" ] && rm -f "$stdin_file" 2>/dev/null
exit 0
'''


def script(name):
    return (SCRIPT.replace("@MARKER@", MARKER).replace("@HOOK@", name)
            .replace("@APP_HOME@", _sh_quote(os.path.abspath(config.app_home()))))


def _git_config(*args):
    r = subprocess.run(["git", "config", "--global", *args], capture_output=True, text=True, timeout=10)
    return r


def current_hooks_path():
    r = _git_config("--get", "core.hooksPath")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _points_here(value):
    if not value:
        return False
    v = os.path.expanduser(value)
    return os.path.isabs(v) and os.path.realpath(v) == os.path.realpath(hooks_dir())


def status():
    d = hooks_dir()
    cur = current_hooks_path()
    installed = all(os.path.isfile(os.path.join(d, n)) and os.access(os.path.join(d, n), os.X_OK) for n in HOOK_NAMES)
    prev = None
    try:
        with open(os.path.join(d, "previous")) as f:
            prev = f.read().strip() or None
    except OSError:
        pass
    return {"installed": installed, "hooks_path_set": _points_here(cur), "core_hooks_path": cur, "hooks_dir": d,
            "previous": prev, "queue": queue_path(), "ok": installed and _points_here(cur)}


def install():
    d = hooks_dir()
    cur = current_hooks_path()
    os.makedirs(d, exist_ok=True)
    prev_file = os.path.join(d, "previous")
    if not _points_here(cur):     # a fresh install (or someone repointed it): remember what was there
        if cur:
            with open(prev_file, "w") as f:
                f.write(cur + "\n")
        elif os.path.exists(prev_file):
            os.remove(prev_file)
    for name in HOOK_NAMES:
        p = os.path.join(d, name)
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            f.write(script(name))
        os.chmod(tmp, 0o755)
        os.replace(tmp, p)
    r = _git_config("core.hooksPath", d)
    if r.returncode != 0:
        raise RuntimeError("git config --global core.hooksPath failed: " + r.stderr.strip())
    return status()


def uninstall():
    d = hooks_dir()
    st = status()
    if st["hooks_path_set"]:
        if st["previous"]:
            _git_config("core.hooksPath", st["previous"])
        else:
            _git_config("--unset", "core.hooksPath")
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
    out = status()
    out["restored"] = st["previous"] if st["hooks_path_set"] else None
    return out
