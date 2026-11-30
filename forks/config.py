"""Locations of the app data directory, the database and the provider data (design §7.1).

Environment overrides:
  CLAUDE_FORKS_HOME        moves the whole app data directory
  CLAUDE_FORKS_DB          names the database file
  CLAUDE_FORKS_CLAUDE_DIR  points the Claude Code adapter at another ~/.claude (fixtures)
  CLAUDE_FORKS_LEGACY_DIR  where the legacy forks.json / prompts/ live (default: the repo);
                           an addition to the design, see "Deviations" in 03-design-final.md
All are read on every call, so tests can change them per test.
"""
import os

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_HOME = os.path.expanduser("~/Library/Application Support/claude-session-forks")


def app_home():
    return os.path.expanduser(os.environ.get("CLAUDE_FORKS_HOME") or DEFAULT_HOME)


def db_path():
    return os.path.expanduser(os.environ.get("CLAUDE_FORKS_DB") or os.path.join(app_home(), "forks.db"))


def claude_dir():
    return os.path.expanduser(os.environ.get("CLAUDE_FORKS_CLAUDE_DIR") or "~/.claude")


def claude_dir_is_default():
    return os.path.realpath(claude_dir()) == os.path.realpath(os.path.expanduser("~/.claude"))


def legacy_dir():
    return os.path.expanduser(os.environ.get("CLAUDE_FORKS_LEGACY_DIR") or REPO_DIR)


def backups_dir():
    return os.path.join(app_home(), "backups")


def runs_dir():
    return os.path.join(app_home(), "runs")


def export_dir():
    return os.path.join(app_home(), "export")


def ensure_dirs():
    for d in (app_home(), backups_dir(), runs_dir(), export_dir(), os.path.dirname(db_path())):
        os.makedirs(d, exist_ok=True)
