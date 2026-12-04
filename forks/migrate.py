"""Schema migrations with yoyo-migrations (design §11.1). Run before any app connection."""
import contextlib
import io
import os
import sqlite3
import warnings

from . import config

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")


def migrate(path=None, upto=None):
    """Apply pending migrations (only those with id <= upto when given); returns the ids applied.
    Pages a data migration freed go back to the OS afterwards (auto_vacuum is INCREMENTAL)."""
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
            if upto:
                migrations = migrations.filter(lambda m: m.id <= upto)
            # yoyo prints the rows of any statement that returns some (ALTER TABLE on a STRICT table does: its
            # internal check query, migration 0009); keep stdout clean for the JSON the CLI prints.
            with backend.lock(), contextlib.redirect_stdout(io.StringIO()):
                pending = backend.to_apply(migrations)
                backend.apply_migrations(pending)
            applied = [m.id for m in pending]
        finally:
            backend.connection.close()  # yoyo has its own connection: close it before the app connects
    if applied:
        c = sqlite3.connect(path)
        try:
            c.execute("PRAGMA incremental_vacuum").fetchall()  # steps once per freed page: must be drained
        finally:
            c.close()
    return applied
