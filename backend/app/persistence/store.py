"""Durable recovery-state store (stdlib sqlite3).

Persists two things the pipeline previously kept only in memory:

* an **execution ledger** — idempotency keys and their outcome, so a retry is
  never executed twice even across a process restart; and
* a **recovery-attempts history** — one row per attempt for a payment, so the
  server can derive the true attempt count from its own records instead of
  trusting a client-supplied number.

Like the audit store this uses ``settings.database_url`` and never calls
Razorpay, NIM, or mutates the payment event. It is append-and-upsert only.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import settings
from app.db import connect, resolve_sqlite_path

logger = logging.getLogger(__name__)


_CREATE_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS execution_ledger (
    idempotency_key TEXT PRIMARY KEY,
    payment_id      TEXT NOT NULL,
    event_id        TEXT NOT NULL,
    action          TEXT NOT NULL,
    status          TEXT NOT NULL,
    execution_id    TEXT,
    executed        INTEGER NOT NULL,
    recorded_at     TEXT NOT NULL,
    customer_id     TEXT,
    instrument_id   TEXT,
    contact         INTEGER NOT NULL DEFAULT 0
)
"""

# Columns added after the first release, for databases created before them.
_LEDGER_ADDED_COLUMNS = (
    ("customer_id", "TEXT"),
    ("instrument_id", "TEXT"),
    ("contact", "INTEGER NOT NULL DEFAULT 0"),
)

_CREATE_ATTEMPTS_SQL = """
CREATE TABLE IF NOT EXISTS recovery_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id  TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    action      TEXT,
    status      TEXT,
    created_at  TEXT NOT NULL
)
"""

_CREATE_SCHEDULED_JOBS_SQL = """
CREATE TABLE IF NOT EXISTS scheduled_jobs (
    job_id           TEXT PRIMARY KEY,
    payment_id       TEXT NOT NULL,
    event_id         TEXT NOT NULL,
    action           TEXT NOT NULL,
    next_eligible_at TEXT NOT NULL,
    status           TEXT NOT NULL,
    event_json       TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
)
"""

_CREATE_DELIVERIES_SQL = """
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
)
"""

_CREATE_SCHEDULED_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_scheduled_due "
    "ON scheduled_jobs (status, next_eligible_at)"
)

_CREATE_ATTEMPTS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_attempts_payment "
    "ON recovery_attempts (payment_id)"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RecoveryStateStore:
    """Durable idempotency + attempt-history store.

    Args:
        database_url: SQLite URL. Defaults to ``settings.database_url``.
    """

    def __init__(self, database_url: str | None = None) -> None:
        self._database_url = (
            database_url if database_url is not None else settings.database_url
        )
        self._path = resolve_sqlite_path(self._database_url)
        self._connection = connect(self._database_url)
        # The application shares one SQLite connection across the bounded
        # batch worker pool. SQLite connections are not safe to use
        # concurrently, even when ``check_same_thread`` is disabled.
        self._lock = threading.RLock()
        self._connection.execute(_CREATE_LEDGER_SQL)
        existing = {
            row[1]
            for row in self._connection.execute("PRAGMA table_info(execution_ledger)")
        }
        for name, kind in _LEDGER_ADDED_COLUMNS:
            if name not in existing:
                self._connection.execute(
                    f"ALTER TABLE execution_ledger ADD COLUMN {name} {kind}"
                )
        self._connection.execute(_CREATE_ATTEMPTS_SQL)
        self._connection.execute(_CREATE_ATTEMPTS_INDEX_SQL)
        self._connection.execute(_CREATE_SCHEDULED_JOBS_SQL)
        self._connection.execute(_CREATE_SCHEDULED_INDEX_SQL)
        self._connection.execute(_CREATE_DELIVERIES_SQL)
        self._connection.commit()

    def ping(self) -> bool:
        """The connection answers a trivial query (readiness check)."""
        with self._lock:
            return self._connection.execute("SELECT 1").fetchone() == (1,)

    @property
    def database_url(self) -> str:
        return self._database_url

    # --- Execution ledger (idempotency) ---------------------------------

    def get_execution(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return the recorded execution for a key, or None if never seen."""
        with self._lock:
            row = self._connection.execute(
                "SELECT idempotency_key, payment_id, event_id, action, status, "
                "execution_id, executed, recorded_at FROM execution_ledger "
                "WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "idempotency_key": row[0],
            "payment_id": row[1],
            "event_id": row[2],
            "action": row[3],
            "status": row[4],
            "execution_id": row[5],
            "executed": bool(row[6]),
            "recorded_at": row[7],
        }

    def record_execution(
        self,
        *,
        idempotency_key: str,
        payment_id: str,
        event_id: str,
        action: str,
        status: str,
        execution_id: str | None,
        executed: bool,
    ) -> None:
        """Persist an execution outcome for the idempotency key.

        Uses INSERT OR IGNORE so the FIRST outcome for a key wins and later
        duplicates never overwrite it.
        """
        with self._lock:
            try:
                self._connection.execute(
                    "INSERT OR IGNORE INTO execution_ledger "
                    "(idempotency_key, payment_id, event_id, action, status, "
                    "execution_id, executed, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        idempotency_key,
                        payment_id,
                        event_id,
                        action,
                        status,
                        execution_id,
                        1 if executed else 0,
                        _now_iso(),
                    ),
                )
                self._connection.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ledger write failed: %s", exc)
                try:
                    self._connection.rollback()
                except Exception:  # noqa: BLE001
                    pass

    def reserve_execution(
        self,
        *,
        idempotency_key: str,
        payment_id: str,
        event_id: str,
        action: str,
        max_executions: int | None,
        min_gap_seconds: int,
        now: datetime | None = None,
        customer_id: str | None = None,
        instrument_id: str | None = None,
        contact: bool = False,
        max_per_instrument: int | None = None,
        instrument_window_seconds: int = 0,
        max_messages: int | None = None,
        message_window_seconds: int = 0,
    ) -> str:
        """Claim the right to execute, before any money moves.

        One locked transaction checks the per-payment cap and cooldown and
        inserts an ``in_progress`` row under the idempotency key's PRIMARY
        KEY, so two callers can never both get ``"reserved"`` for the same
        key, and a payment can never pass ``max_executions`` reservations.

        Returns ``"reserved"``, ``"duplicate"`` (key already claimed),
        ``"cap"``, ``"cooldown"``, ``"instrument_cap"`` (too many charges on
        this card or token in the window) or ``"message_cap"`` (this customer
        was already messaged in the window). Raises on a store failure: the
        caller must treat that as "do not execute".
        """
        now = now or datetime.now(timezone.utc)
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                if self._connection.execute(
                    "SELECT 1 FROM execution_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone():
                    self._connection.rollback()
                    return "duplicate"
                # Reminders never count toward the per-payment cap: it limits
                # money movement, and a reminder only asks.
                (count,) = self._connection.execute(
                    "SELECT COUNT(*) FROM execution_ledger "
                    "WHERE payment_id = ? AND action != 'send_payment_reminder'",
                    (payment_id,),
                ).fetchone()
                (last,) = self._connection.execute(
                    "SELECT MAX(recorded_at) FROM execution_ledger WHERE payment_id = ?",
                    (payment_id,),
                ).fetchone()
                if max_executions is not None and count >= max_executions:
                    self._connection.rollback()
                    return "cap"
                if (
                    last is not None
                    and min_gap_seconds > 0
                    and (now - datetime.fromisoformat(last)).total_seconds()
                    < min_gap_seconds
                ):
                    self._connection.rollback()
                    return "cooldown"
                if instrument_id and max_per_instrument is not None:
                    since = (now - timedelta(seconds=instrument_window_seconds)).isoformat()
                    (charges,) = self._connection.execute(
                        "SELECT COUNT(*) FROM execution_ledger "
                        "WHERE instrument_id = ? AND recorded_at > ?",
                        (instrument_id, since),
                    ).fetchone()
                    if charges >= max_per_instrument:
                        self._connection.rollback()
                        return "instrument_cap"
                if contact and customer_id and max_messages is not None:
                    since = (now - timedelta(seconds=message_window_seconds)).isoformat()
                    (messages,) = self._connection.execute(
                        "SELECT COUNT(*) FROM execution_ledger "
                        "WHERE customer_id = ? AND contact = 1 AND recorded_at > ?",
                        (customer_id, since),
                    ).fetchone()
                    if messages >= max_messages:
                        self._connection.rollback()
                        return "message_cap"
                self._connection.execute(
                    "INSERT INTO execution_ledger "
                    "(idempotency_key, payment_id, event_id, action, status, "
                    "execution_id, executed, recorded_at, customer_id, "
                    "instrument_id, contact) "
                    "VALUES (?, ?, ?, ?, 'in_progress', NULL, 0, ?, ?, ?, ?)",
                    (idempotency_key, payment_id, event_id, action, now.isoformat(),
                     customer_id, instrument_id, int(contact)),
                )
                self._connection.commit()
                return "reserved"
            except sqlite3.IntegrityError:
                # Another process claimed the key between the check and insert.
                self._connection.rollback()
                return "duplicate"
            except Exception:
                try:
                    self._connection.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise

    def finish_execution(
        self,
        *,
        idempotency_key: str,
        status: str,
        execution_id: str | None,
        executed: bool,
    ) -> None:
        """Record the outcome on a reserved row. Best effort: the reservation
        already blocks a second execution, whatever happens here."""
        with self._lock:
            try:
                self._connection.execute(
                    "UPDATE execution_ledger SET status = ?, execution_id = ?, "
                    "executed = ? WHERE idempotency_key = ?",
                    (status, execution_id, 1 if executed else 0, idempotency_key),
                )
                self._connection.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ledger finish failed: %s", exc)
                try:
                    self._connection.rollback()
                except Exception:  # noqa: BLE001
                    pass

    # --- Attempt history -------------------------------------------------

    def record_attempt(
        self,
        *,
        payment_id: str,
        event_id: str,
        action: str | None,
        status: str | None,
    ) -> None:
        """Append one attempt row for a payment."""
        with self._lock:
            try:
                self._connection.execute(
                    "INSERT INTO recovery_attempts "
                    "(payment_id, event_id, action, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (payment_id, event_id, action, status, _now_iso()),
                )
                self._connection.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Attempt write failed: %s", exc)
                try:
                    self._connection.rollback()
                except Exception:  # noqa: BLE001
                    pass

    def count_attempts(self, payment_id: str, exclude_event_id: str | None = None) -> int:
        """Number of executions claimed for a payment (server-side truth).

        Counts ledger rows, so an execution still in flight already counts.
        ``exclude_event_id`` leaves out an event's own rows: replaying an
        event is a duplicate of its attempt, not a further attempt.
        """
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) FROM execution_ledger "
                "WHERE payment_id = ? AND event_id IS NOT ?",
                (payment_id, exclude_event_id),
            ).fetchone()
        return int(row[0]) if row else 0

    def next_attempt_number(
        self, payment_id: str, exclude_event_id: str | None = None
    ) -> int:
        """The attempt number a new attempt for this payment would take.

        Derived from history: one more than the count already recorded. This
        is the server-authoritative alternative to a client-supplied count.
        """
        return self.count_attempts(payment_id, exclude_event_id) + 1

    # --- Webhook deliveries ----------------------------------------------

    def claim_delivery(self, delivery_id: str) -> bool:
        """True the first time a webhook delivery id is seen, False after."""
        with self._lock:
            try:
                self._connection.execute(
                    "INSERT INTO webhook_deliveries (delivery_id, received_at) "
                    "VALUES (?, ?)",
                    (delivery_id, _now_iso()),
                )
                self._connection.commit()
                return True
            except sqlite3.IntegrityError:
                self._connection.rollback()
                return False

    def release_delivery(self, delivery_id: str) -> None:
        """Forget a delivery that failed, so the gateway's retry is processed."""
        with self._lock:
            self._connection.execute(
                "DELETE FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
            )
            self._connection.commit()

    # --- Scheduled jobs (deferred retries) ------------------------------

    def schedule_job(
        self,
        *,
        payment_id: str,
        event_id: str,
        action: str,
        next_eligible_at: datetime,
        event_json: str,
        job_id: str | None = None,
    ) -> str:
        """Persist a deferred recovery action. Returns the job id.

        Idempotent per (payment_id, event_id, action): re-scheduling the
        same work returns the existing pending job instead of duplicating it.
        """
        with self._lock:
            existing = self._connection.execute(
                "SELECT job_id FROM scheduled_jobs "
                "WHERE payment_id = ? AND event_id = ? AND action = ? "
                "AND status = 'pending'",
                (payment_id, event_id, action),
            ).fetchone()
            if existing is not None:
                return existing[0]

            now = _now_iso()
            new_id = job_id or str(uuid.uuid4())
            self._connection.execute(
                "INSERT INTO scheduled_jobs (job_id, payment_id, event_id, action, "
                "next_eligible_at, status, event_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    new_id,
                    payment_id,
                    event_id,
                    action,
                    next_eligible_at.isoformat(),
                    event_json,
                    now,
                    now,
                ),
            )
            self._connection.commit()
            return new_id

    def due_jobs(self, now: datetime) -> list[dict[str, Any]]:
        """Pending jobs whose cooldown has elapsed, oldest first."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT job_id, payment_id, event_id, action, next_eligible_at, "
                "status, event_json, created_at, updated_at FROM scheduled_jobs "
                "WHERE status = 'pending' AND next_eligible_at <= ? "
                "ORDER BY next_eligible_at ASC",
                (now.isoformat(),),
            ).fetchall()
        return [self._job_row(r) for r in rows]

    def claim_job(self, job_id: str) -> bool:
        """Move a job from pending to running. True only for the one caller that did.

        The ``WHERE status = 'pending'`` makes the claim atomic: two workers
        (or a manual run beside the background loop) can read the same due
        job, but only one of them gets a row back from this update.
        """
        with self._lock:
            cursor = self._connection.execute(
                "UPDATE scheduled_jobs SET status = 'running', updated_at = ? "
                "WHERE job_id = ? AND status = 'pending'",
                (_now_iso(), job_id),
            )
            self._connection.commit()
            return cursor.rowcount == 1

    def mark_stuck_jobs(self, older_than: datetime) -> list[str]:
        """Jobs still ``running`` since before ``older_than``: their worker died.

        They become ``stuck`` rather than ``pending``. Re-running one would
        only hit its ledger reservation and come back a duplicate, and whether
        the gateway acted before the crash is for a person to check.
        """
        with self._lock:
            rows = self._connection.execute(
                "SELECT job_id FROM scheduled_jobs "
                "WHERE status = 'running' AND updated_at < ?",
                (older_than.isoformat(),),
            ).fetchall()
            ids = [row[0] for row in rows]
            if ids:
                self._connection.executemany(
                    "UPDATE scheduled_jobs SET status = 'stuck', updated_at = ? "
                    "WHERE job_id = ? AND status = 'running'",
                    [(_now_iso(), job_id) for job_id in ids],
                )
                self._connection.commit()
        return ids

    def mark_job(self, job_id: str, status: str) -> None:
        """Move a job to its final status (done, awaiting_capture or failed)."""
        with self._lock:
            self._connection.execute(
                "UPDATE scheduled_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                (status, _now_iso(), job_id),
            )
            self._connection.commit()

    def list_jobs(self, status: str | None = None) -> list[dict[str, Any]]:
        """All jobs, optionally filtered by status."""
        with self._lock:
            if status is None:
                rows = self._connection.execute(
                    "SELECT job_id, payment_id, event_id, action, next_eligible_at, "
                    "status, event_json, created_at, updated_at FROM scheduled_jobs "
                    "ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT job_id, payment_id, event_id, action, next_eligible_at, "
                    "status, event_json, created_at, updated_at FROM scheduled_jobs "
                    "WHERE status = ? ORDER BY created_at ASC",
                    (status,),
                ).fetchall()
        return [self._job_row(r) for r in rows]

    @staticmethod
    def _job_row(row: Any) -> dict[str, Any]:
        return {
            "job_id": row[0],
            "payment_id": row[1],
            "event_id": row[2],
            "action": row[3],
            "next_eligible_at": row[4],
            "status": row[5],
            "event_json": row[6],
            "created_at": row[7],
            "updated_at": row[8],
        }

    def clear(self) -> None:
        """Drop all idempotency, attempt, and scheduled-job state.

        Test-mode only: this deliberately discards the guarantees that stop
        a payment being retried twice, so it must never run in production.
        """
        with self._lock:
            self._connection.execute("DELETE FROM execution_ledger")
            self._connection.execute("DELETE FROM recovery_attempts")
            self._connection.execute("DELETE FROM scheduled_jobs")
            self._connection.execute("DELETE FROM webhook_deliveries")
            self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()
