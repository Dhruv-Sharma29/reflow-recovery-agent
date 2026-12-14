"""Both stores open SQLite the same way, and two writers keep one audit chain."""

import sqlite3
import threading

from app.audit.store import AuditLogger
from app.db import BUSY_TIMEOUT_MS, connect
from app.persistence.store import RecoveryStateStore
from tests.test_audit_chain import _event


def test_file_databases_use_wal_and_a_busy_timeout(tmp_path):
    connection = connect(f"sqlite:///{tmp_path}/x.db")
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS


def test_both_stores_use_it(tmp_path):
    url = f"sqlite:///{tmp_path}/shared.db"
    for store in (AuditLogger(database_url=url), RecoveryStateStore(database_url=url)):
        mode = store._connection.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal"


def test_two_writers_on_one_file_keep_a_single_chain(tmp_path):
    """Two loggers stand in for two processes sharing the database file.

    Without one write transaction around "read the chain head" and "insert",
    both can link to the same previous hash and the chain forks.
    """
    url = f"sqlite:///{tmp_path}/audit.db"
    loggers = [AuditLogger(database_url=url), AuditLogger(database_url=url)]

    def write(logger, prefix):
        for i in range(40):
            assert logger.record(_event(event_id=f"evt_{prefix}_{i}")).recorded

    threads = [
        threading.Thread(target=write, args=(lg, n)) for n, lg in enumerate(loggers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    report = loggers[0].verify_chain()
    assert report["records_checked"] == 80
    assert report["valid"], report


def test_memory_databases_still_work():
    assert connect("sqlite:///:memory:").execute("SELECT 1").fetchone() == (1,)
    assert isinstance(connect(""), sqlite3.Connection)
