"""Schema migrations with yoyo-migrations (design §11.1). Run before any app connection."""
import os
import sqlite3
import warnings

from . import config

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")


def migrate(path=None):
    """Apply pending migrations; returns the ids applied."""
    path = path or config.db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # auto_vacuum only takes effect on an empty file, before the first table; WAL is persistent.
    c = sqlite3.connect(path)
    try:
        if c.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0:
            c.execute("PRAGMA auto_vacuum = INCREMENTAL")
        c.execute("PRAGMA journal_mode = WAL")
    finally:
        c.close()
    with warnings.catch_warnings():
        # yoyo 9 registers sqlite3's default datetime adapter (deprecated since Python 3.12); harmless.
        warnings.simplefilter("ignore", DeprecationWarning)
        from yoyo import get_backend, read_migrations
        backend = get_backend("sqlite:///" + path)
        try:
            migrations = read_migrations(MIGRATIONS_DIR)
            with backend.lock():
                pending = backend.to_apply(migrations)
                backend.apply_migrations(pending)
            return [m.id for m in pending]
        finally:
            backend.connection.close()  # yoyo has its own connection: close it before the app connects
