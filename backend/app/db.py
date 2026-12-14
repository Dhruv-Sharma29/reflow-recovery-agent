"""How every store opens SQLite, so the settings cannot drift between them."""

from __future__ import annotations

import sqlite3

BUSY_TIMEOUT_MS = 5000


def resolve_sqlite_path(database_url: str) -> str:
    """Map a SQLAlchemy-style sqlite URL to a sqlite3 path."""
    url = (database_url or "").strip()
    if not url or url in {":memory:", "sqlite://", "sqlite:///:memory:"}:
        return ":memory:"
    prefix = "sqlite:///"
    if url.startswith(prefix):
        path = url[len(prefix):]
        return ":memory:" if path == ":memory:" else path
    if url.startswith("sqlite://"):
        rest = url[len("sqlite://"):]
        if rest.startswith("/") and not rest.startswith("///"):
            return rest
        return rest or ":memory:"
    return url


def connect(database_url: str) -> sqlite3.Connection:
    """One connection, shared across threads behind the caller's lock.

    WAL lets readers (the dashboard's polls) run beside a writer instead of
    queueing behind it, and busy_timeout makes a second process wait for a
    write lock rather than fail at once. Writers still take ``BEGIN
    IMMEDIATE`` themselves wherever a read decides what gets written.
    """
    path = resolve_sqlite_path(database_url)
    connection = sqlite3.connect(
        path, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000
    )
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if path != ":memory:":
        connection.execute("PRAGMA journal_mode = WAL")
    return connection
