"""The provider registry (docs/features/provider-interface.md). The core gets a provider from here and only here.

Loading (rule 3): the built-in Claude Code and Codex providers; then every `provider` row whose adapter_module names an
importable module (other than the built-in's); then every module in CLAUDE_FORKS_PROVIDERS (comma-separated).
A module provides PROVIDER, an instance of forks.providers.base.Provider. A module that fails to import, has no
PROVIDER or whose key is already taken is reported (errors()) and skipped; the app starts anyway. After loading,
each provider's install(conn) makes its rows (rule 4).
"""
import importlib
import os
import sys
import traceback

from .. import db
from .base import Provider  # noqa: F401

BUILTIN_KEY = "claude_code"
BUILTIN_MODULE = "forks.providers.claude_code"
ENV = "CLAUDE_FORKS_PROVIDERS"
SETTING_DEFAULT = "default_provider"

_registry = {}
_order = []
_errors = []
_builtin_done = False


class UnknownProvider(KeyError):
    pass


def register(provider):
    key = getattr(provider, "key", None)
    if not isinstance(key, str) or not key or not key[0].isalpha() or not all(c.isalnum() or c == "_" for c in key) \
            or key != key.lower():
        raise ValueError(f"bad provider key: {key!r}")
    if key in _registry:
        if _registry[key] is provider:
            return provider
        raise ValueError(f"provider key already registered: {key}")
    _registry[key] = provider
    _order.append(key)
    return provider


def _ensure_builtin():
    global _builtin_done
    if _builtin_done:
        return
    _builtin_done = True
    for module in (BUILTIN_MODULE, "forks.providers.codex"):
        register(importlib.import_module(module).PROVIDER)


def builtin():
    """Make sure the built-in provider is registered (and its summariser with forks.summarize)."""
    _ensure_builtin()
    return _registry[BUILTIN_KEY]


def get(key):
    _ensure_builtin()
    try:
        return _registry[key]
    except KeyError:
        raise UnknownProvider(f"unknown provider: {key}") from None


def keys():
    _ensure_builtin()
    return list(_order)


def providers():
    """Every registered provider, in registry order."""
    _ensure_builtin()
    return [_registry[k] for k in _order]


def default():
    """The provider named by app_setting default_provider, else the built-in."""
    _ensure_builtin()
    key = None
    try:
        with db.connection() as conn:
            key = db.get_setting(conn, SETTING_DEFAULT)
    except Exception:  # noqa: BLE001 - no database yet: the built-in
        key = None
    if isinstance(key, str) and key in _registry:
        return _registry[key]
    return _registry[BUILTIN_KEY]


def default_for(conn):
    """default() over an open connection (no second connection)."""
    _ensure_builtin()
    key = db.get_setting(conn, SETTING_DEFAULT)
    if isinstance(key, str) and key in _registry:
        return _registry[key]
    return _registry[BUILTIN_KEY]


def for_session(conn, session_id):
    _ensure_builtin()
    key = db.one(conn, "SELECT provider FROM session WHERE session_id = ?", session_id)
    if key is None:
        raise LookupError(f"unknown session: {session_id}")
    return get(key)


def errors():
    return list(_errors)


def by_session(conn, session_ids):
    """{provider: [session ids]} for known sessions, in registry order."""
    _ensure_builtin()
    ids = [s for s in session_ids if s]
    if not ids:
        return {}
    out = {}
    for row in conn.execute(f"SELECT session_id, provider FROM session WHERE session_id IN ({','.join('?' * len(ids))})", ids):
        if row[1] in _registry:
            out.setdefault(_registry[row[1]], []).append(row[0])
    return out


def tail(conn, session_ids):
    """Every session's provider picks up new lines of its transcript (live tail)."""
    out = {}
    for p, ids in by_session(conn, session_ids).items():
        out.update(p.tail_sessions(conn, ids) or {})
    return out


def find_transcript(session_id):
    """(provider, path) of a session not in the database yet, by asking every provider; (None, None) if none."""
    for p in providers():
        try:
            path = p.find_transcript(session_id)
        except Exception:  # noqa: BLE001
            path = None
        if path:
            return p, path
    return None, None


def servable_image(path):
    """The media type of an image a provider lets the app serve by path, or None."""
    for p in providers():
        try:
            mt = p.servable_image(path)
        except Exception:  # noqa: BLE001
            mt = None
        if mt:
            return mt
    return None


def _load_module(name, seen):
    name = (name or "").strip()
    if not name or name in seen:
        return
    seen.add(name)
    if name == BUILTIN_MODULE or name.startswith(BUILTIN_MODULE + "."):
        return
    try:
        mod = importlib.import_module(name)
        provider = getattr(mod, "PROVIDER", None)
        if provider is None:
            raise AttributeError(f"module {name} has no PROVIDER")
        register(provider)
    except Exception as e:  # noqa: BLE001 - never fatal
        err = f"{type(e).__name__}: {e}"
        _errors.append({"module": name, "error": err})
        print(f"provider {name} not loaded: {err}", file=sys.stderr)
        if os.environ.get("CLAUDE_FORKS_DEBUG"):
            traceback.print_exc()


def load(conn):
    """Rule 3 then rule 4; safe to call twice (a second call only installs again)."""
    _errors.clear()
    _ensure_builtin()
    seen = set()
    for (name,) in conn.execute("SELECT adapter_module FROM provider WHERE adapter_module IS NOT NULL ORDER BY provider_key"):
        _load_module(name, seen)
    for name in os.environ.get(ENV, "").split(","):
        _load_module(name, seen)
    for key in list(_order):
        try:
            _registry[key].install(conn)
        except Exception as e:  # noqa: BLE001
            _errors.append({"module": key, "error": f"install failed: {type(e).__name__}: {e}"})
            print(f"provider {key} install failed: {type(e).__name__}: {e}", file=sys.stderr)
    return {"loaded": list(_order), "errors": list(_errors)}


def describe(conn=None):
    """GET /api/providers: one dict per provider in registry order."""
    _ensure_builtin()
    d = default_for(conn) if conn is not None else default()
    out = []
    for p in providers():
        try:
            installed = bool(p.executable())
        except Exception:  # noqa: BLE001
            installed = False
        out.append({"key": p.key, "label": p.label, "vendor": p.vendor, "capabilities": sorted(p.capabilities),
                    "default": p is d, "installed": installed})
    return out
