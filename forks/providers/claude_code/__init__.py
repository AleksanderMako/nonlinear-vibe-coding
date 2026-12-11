"""The Claude Code adapter (design §4, §12): ingester (ingest.py), runner (runner.py), fork (fork.py), models,
summariser, and the Provider object over them (provider.py, docs/features/provider-interface.md)."""
from . import fork, ingest, paths, runner  # noqa: F401
from .provider import PROVIDER  # noqa: F401
