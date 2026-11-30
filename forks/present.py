"""Presentation logic that stays in Python (design §9): titles, tool summaries, truncation, image URLs."""
import json
import os
import re
from urllib.parse import quote as urlquote

from .providers.claude_code import paths

TAG_RE = re.compile(r"<[^>]*>|<[^>]*$")
# An unclosed tag (a model echoing one) is stripped to the end of the text.
REMINDER_RE = re.compile(r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.S)
IMAGE_MARKER_RE = re.compile(r"\[Image(?: #\d+)?: source: ([^\]]+?\.(?:png|jpe?g|gif|webp))\]", re.I)
TOOL_TEXT_MAX = 600
THINKING_MAX = 600


def clean_title(t):
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", t or "")).strip()


TITLE_MAX = 160


def short_title(t, limit=TITLE_MAX):
    """Clean and cap a title for the sidebar (first prompts can be pages long)."""
    t = clean_title(t)
    return t if len(t) <= limit else t[:limit - 1].rstrip() + "…"


def project_label(cwd, fallback=""):
    label = cwd or fallback or ""
    home = os.path.expanduser("~")
    if label.startswith(home):
        label = "~" + label[len(home):]
    return label


def summarize_tool_input(name, input_json):
    try:
        inp = json.loads(input_json) if isinstance(input_json, str) else input_json
    except ValueError:
        inp = input_json
    if not isinstance(inp, dict):
        return str(inp)[:300]
    for key in ("command", "file_path", "pattern", "query", "prompt", "description", "url"):
        if key in inp:
            return f"{key}: {str(inp[key])[:300]}"
    return json.dumps(inp)[:300]


def attachment_url(sha256):
    return "/api/attachment/" + sha256


def text_blocks_with_images(text, marker_shas=None):
    """Split a user text into text blocks and image blocks for stored image markers.

    A marker whose file was copied into the database is served from /api/attachment/<sha256>
    (works after /private/tmp is cleared); otherwise by path while the file exists.
    """
    marker_shas = marker_shas or {}
    out, pos = [], 0
    for m in IMAGE_MARKER_RE.finditer(text):
        before = text[pos:m.start()].strip()
        if before:
            out.append({"type": "text", "text": before})
        path = m.group(1).strip()
        if marker_shas.get(path):
            out.append({"type": "image", "src": attachment_url(marker_shas[path])})
        elif paths.is_servable_image(path):
            out.append({"type": "image", "src": "/api/file?path=" + urlquote(path)})
        else:
            out.append({"type": "text", "text": m.group(0)})
        pos = m.end()
    rest = text[pos:].strip()
    if rest:
        out.append({"type": "text", "text": rest})
    return out


def clean_text(text):
    return REMINDER_RE.sub("", text or "").strip()
