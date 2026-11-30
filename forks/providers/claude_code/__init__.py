"""The Claude Code adapter (design §4, §12): ingester (ingest.py), runner (runner.py), fork (fork.py)."""
from . import fork, ingest, paths, runner  # noqa: F401

PROVIDER = "claude_code"
