"""Claude Code's model table: the context window per model (docs/features/context-usage.md).

Claude Code decides when to compact from its own table of models, compiled into the binary as
entries like
    {id:"claude-opus-4-6",family:"opus",display_name:"Opus 4.6",…,context:{window:200000,
     maximum_window:1e6,supports_1m_beta:!0,supports_1m_suffix:!0},max_output_tokens:{…},…}
It is not written anywhere else (the transcripts carry the usage, never the ceiling; the stats
cache has zeros), so the app reads it from the installed binary, keyed by the binary's identity
(path, size, mtime) and cached in app_setting 'cc_model_table'; the parse takes ~0.3 s on a
350 MB binary and runs again only when the binary changes. SNAPSHOT is the table of the version
named in SNAPSHOT_VERSION, used when no binary can be read (tests, a machine without the CLI).

A model name may carry the "[1m]" suffix (`claude --model claude-opus-4-6[1m]`): the window is
then maximum_window when the entry supports the suffix. Snapshot names ("claude-opus-4-5-20251101")
match their entry after the date is stripped.
"""
import os
import re
import time

from forks import db

from . import runner

SNAPSHOT_VERSION = "2.1.326"
SNAPSHOT = {
    "claude-haiku-4-5": {"window": 200000, "supports_1m_suffix": True},
    "claude-haiku-5-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-sonnet-4-0": {"window": 200000, "maximum_window": 1000000, "supports_1m_beta": True, "supports_1m_suffix": True,
                          "clamp_long_context_without_beta": True},
    "claude-sonnet-4-5": {"window": 200000, "maximum_window": 1000000, "supports_1m_beta": True, "supports_1m_suffix": True,
                          "clamp_long_context_without_beta": True},
    "claude-sonnet-4-6": {"window": 200000, "maximum_window": 1000000, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-sonnet-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-sonnet-5-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-opus-4-0": {"window": 200000, "supports_1m_suffix": True},
    "claude-opus-4-1": {"window": 200000, "supports_1m_suffix": True},
    "claude-opus-4-5": {"window": 200000, "supports_1m_suffix": True},
    "claude-opus-4-6": {"window": 200000, "maximum_window": 1000000, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-opus-4-7": {"window": 1000000, "native_1m": True, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-opus-4-8": {"window": 1000000, "native_1m": True, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-opus-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-opus-5-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True, "supports_1m_suffix": True},
    "claude-fable-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-fable-5-1": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-fable-5-2": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-mythos-5": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-mythos-5-1": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
    "claude-mythos-5-2": {"window": 1000000, "native_1m": True, "supports_1m_beta": True},
}

SETTING_KEY = "cc_model_table"
RECHECK_SECONDS = 60          # how often the binary is stat()ed again
MIN_MODELS = 5                # fewer entries than this means the parse did not find the table
LONG_CONTEXT = 1_000_000      # the window the "[1m]" suffix asks for

# One entry; between id and context there is never another entry start.
ENTRY_RE = re.compile(rb'\{id:"(claude-[A-Za-z0-9.\-]+)",family:"[a-z0-9]+",display_name:"[^"]*"'
                      rb'(?:(?!\{id:").){0,4000}?context:\{([^{}]*)\}', re.S)
FIELD_RE = re.compile(rb'([a-z_0-9]+):(\d+(?:\.\d+)?(?:e\d+)?|!0|!1)')
VERSION_RE = re.compile(rb'VERSION:"(\d+\.\d+\.\d+)"')
SUFFIX_1M_RE = re.compile(r"\[1m\]$", re.I)
DATE_RE = re.compile(r"-\d{8}$")

_cache = {"key": None, "table": None, "checked_at": 0.0}


def reset():
    """Forget the in-process cache (tests; after the binary was replaced)."""
    _cache.update(key=None, table=None, checked_at=0.0)


def parse(data):
    """(version, {model id: context fields}) from the bytes of a Claude Code binary; ({}, None) if none."""
    models = {}
    for m in ENTRY_RE.finditer(data):
        fields = {}
        for k, v in FIELD_RE.findall(m.group(2)):
            fields[k.decode()] = True if v == b"!0" else False if v == b"!1" else int(float(v))
        if isinstance(fields.get("window"), int) and fields["window"] > 0:
            models[m.group(1).decode()] = fields
    v = VERSION_RE.search(data)
    return (v.group(1).decode() if v else None), models


def binary_key(executable):
    """(real path, size, mtime_ns) of the installed binary, or None."""
    try:
        real = os.path.realpath(executable)
        st = os.stat(real)
    except OSError:
        return None
    return [real, st.st_size, st.st_mtime_ns]


def read_installed(executable):
    """Parse the installed binary: {"path","size","mtime_ns","version","models","read_at"}; None if unusable."""
    key = binary_key(executable)
    if key is None:
        return None
    try:
        with open(key[0], "rb") as f:
            data = f.read()
    except OSError:
        return None
    version, models = parse(data)
    if len(models) < MIN_MODELS:
        return None
    return {"path": key[0], "size": key[1], "mtime_ns": key[2], "version": version, "models": models,
            "read_at": db.now_iso()}


def table(conn, executable=None):
    """The current model table: {"version", "models", "source": "claude"|"snapshot", ...}.
    Reads the installed binary when it is new or changed (stat at most every RECHECK_SECONDS),
    keeps the result in app_setting, and falls back to SNAPSHOT."""
    now = time.monotonic()
    if _cache["table"] is not None and now - _cache["checked_at"] < RECHECK_SECONDS:
        return _cache["table"]
    key = binary_key(executable or runner.find_claude())
    if _cache["table"] is not None and _cache["key"] == key:
        _cache["checked_at"] = now
        return _cache["table"]
    stored = db.get_setting(conn, SETTING_KEY)
    t = None
    if key is not None:
        if isinstance(stored, dict) and [stored.get("path"), stored.get("size"), stored.get("mtime_ns")] == key \
                and isinstance(stored.get("models"), dict) and len(stored["models"]) >= MIN_MODELS:
            t = {**stored, "source": "claude"}
        else:
            read = read_installed(key[0])
            if read is not None:
                db.set_setting(conn, SETTING_KEY, read)
                t = {**read, "source": "claude"}
    if t is None:
        t = {"version": SNAPSHOT_VERSION, "models": SNAPSHOT, "source": "snapshot", "path": key[0] if key else None}
    _cache.update(key=key, table=t, checked_at=now)
    return t


def entry_for(name, models):
    """The table entry of a model name ("claude-opus-4-5-20251101", "claude-opus-4-6[1m]"), or None."""
    base = DATE_RE.sub("", SUFFIX_1M_RE.sub("", name or ""))
    if base in models:
        return base, models[base]
    hits = [k for k in models if base.startswith(k + "-")]
    if hits:
        k = max(hits, key=len)
        return k, models[k]
    return None


def window_for(name, models):
    """Tokens the model accepts as Claude Code sees it, or None when the model is not in the table."""
    hit = entry_for(name, models)
    if hit is None:
        return None
    _, e = hit
    if SUFFIX_1M_RE.search(name or "") and (e.get("supports_1m_suffix") or e.get("supports_1m_beta")):
        return max(e["window"], e.get("maximum_window") or 0, LONG_CONTEXT)   # Claude Code: max(believed, maximum_window, 1e6)
    return e["window"]
