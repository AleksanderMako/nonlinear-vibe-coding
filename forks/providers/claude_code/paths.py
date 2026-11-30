"""Where Claude Code keeps its files (design §2)."""
import glob
import os
import re

from ... import config

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def encode_cwd(path):
    """Claude Code keys projects/ by the realpath with every non-alphanumeric character as '-' (lossy)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def projects_dir():
    return os.path.join(config.claude_dir(), "projects")


def project_dir_for(cwd):
    return os.path.join(projects_dir(), encode_cwd(os.path.realpath(cwd)))


def transcript_path(cwd, session_id):
    return os.path.join(project_dir_for(cwd), session_id + ".jsonl")


def find_transcript(session_id):
    hits = glob.glob(os.path.join(glob.escape(projects_dir()), "*", session_id + ".jsonl"))
    return hits[0] if hits else None


def is_transcript_path(path):
    """A main transcript under the configured projects/ directory."""
    real = os.path.realpath(path)
    root = os.path.realpath(projects_dir()) + os.sep
    return (real.startswith(root) and real.endswith(".jsonl")
            and UUID_RE.match(os.path.basename(real)[:-6]) is not None)


def scratch_roots():
    """Claude Code's per-session scratch area: /private/tmp/claude-<uid>/<enc>/<session>/."""
    uid = os.getuid()
    return [f"/private/tmp/claude-{uid}", f"/tmp/claude-{uid}"]


IMAGE_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def is_servable_image(path):
    """Images the UI may load by path: scratch images and files under the Claude dir."""
    real = os.path.realpath(path)
    ext = real.rsplit(".", 1)[-1].lower() if "." in real else ""
    if ext not in IMAGE_EXT or not os.path.isfile(real):
        return False
    roots = [os.path.realpath(r) for r in scratch_roots()] + [os.path.realpath(config.claude_dir())]
    return any(real.startswith(r + os.sep) for r in roots)
