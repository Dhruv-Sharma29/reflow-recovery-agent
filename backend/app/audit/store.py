"""Append-only audit log for recovery-agent decisions.

Uses SQLite via ``Settings.database_url`` (stdlib ``sqlite3`` only).
The public API inserts rows; it does not update or delete them.

This component NEVER:
- authorizes recovery
- executes payments
- calls Razorpay
- calls NIM / Nemotron / external LLMs
- mutates the payment event or policy decision
- stores credentials or API keys
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from app.audit.result import AuditOutcome, AuditRecord, AuditWriteResult
from app.classifier.result import ClassificationResult
from app.config import settings
from app.errors import reference
from app.db import connect, resolve_sqlite_path
from app.escalation.result import EscalationResult, EscalationStatus
from app.executor.result import ExecutionResult, ExecutionStatus
from app.models.payment_event import FailedTransactionEvent
from app.policy.result import PolicyAction, PolicyDecision
from app.recommendation.result import ApprovedPaymentHistory, RecoveryRecommendation
from app.reasoning.result import ReasoningResult

logger = logging.getLogger(__name__)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS audit_log (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id TEXT NOT NULL UNIQUE,
    recorded_at TEXT NOT NULL,
    event_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    previous_hash TEXT,
    record_hash TEXT NOT NULL
)
"""

# Defence against the application's own bugs and casual edits: the database
# itself refuses to change a written record. Anyone holding the file can drop
# these, which is what the keyed hash chain is for.
_APPEND_ONLY_TRIGGERS_SQL = (
    "CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log "
    "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log "
    "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END",
)


def chain_hash(previous_hash: str | None, payload: str) -> str:
    """Hash one record onto the chain.

    With ``AUDIT_HMAC_KEY`` set this is HMAC-SHA256, so someone who can write
    the database file still cannot recompute a valid chain after editing it.
    Without a key it is plain SHA-256: it catches edits, but not a rewrite
    that recomputes every hash.
    """
    message = (previous_hash or "").encode("utf-8") + payload.encode("utf-8")
    key = settings.audit_hmac_key.get_secret_value()
    if key:
        return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hashlib.sha256(message).hexdigest()


_INSERT_SQL = """
INSERT INTO audit_log (audit_id, recorded_at, event_id, payment_id, payload, previous_hash, record_hash)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""

_SECRET_KEY_FRAGMENTS = (
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "authorization",
    "private_key",
    "razorpay_key",
    "key_id",
    "key_secret",
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r"rzp_(live|test)_[A-Za-z0-9]+", re.IGNORECASE),
    re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*\S+"),
)

_REDACTED = "[REDACTED]"


def _looks_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SECRET_KEY_FRAGMENTS)


def redact_secrets(value: Any, key: str | None = None) -> Any:
    """Recursively strip credentials from structures before persistence."""
    if key is not None and _looks_secret_key(key):
        return _REDACTED
    if isinstance(value, str):
        redacted = value
        for pattern in _SECRET_VALUE_PATTERNS:
            redacted = pattern.sub(_REDACTED, redacted)
        return redacted
    if isinstance(value, dict):
        return {k: redact_secrets(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


# Domain separator. This makes the reference stable across restarts so
# repeat failures can be grouped, while keeping the raw id out of storage.
_CUSTOMER_REF_SALT = "reflow.audit.customer_ref.v1"


def _pseudonymise(customer_id: str | None) -> str | None:
    """Stable reference for a customer that cannot be reversed without the key.

    Keyed with ``AUDIT_HMAC_KEY`` (domain-separated from the chain hash). An
    unkeyed hash of a small id space is reversible by trying every id, so
    without the key (local development only) this is a pseudonym in name only.
    """
    if not customer_id:
        return None
    message = f"{_CUSTOMER_REF_SALT}:{customer_id}".encode("utf-8")
    key = settings.audit_hmac_key.get_secret_value()
    if key:
        digest = hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()
    else:
        digest = hashlib.sha256(message).hexdigest()
    return f"cref_{digest[:16]}"


def _wilson(successes: int, n: int, z: float = 1.96) -> dict[str, float]:
    """95% Wilson score interval for a success rate."""
    if n == 0:
        return {"ci_low": 0.0, "ci_high": 1.0}
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return {"ci_low": round(max(0.0, centre - half), 3), "ci_high": round(min(1.0, centre + half), 3)}


def _scheduled_for(execution: ExecutionResult) -> str | None:
    """ISO timestamp a deferred retry becomes eligible, if it was scheduled.

    The pipeline encodes it in the reason string when it defers; anything
    else has no scheduled time.
    """
    if execution.status != ExecutionStatus.SCHEDULED:
        return None
    reason = execution.reason or ""
    marker = "Scheduled for "
    if marker not in reason:
        return None
    return reason.split(marker, 1)[1].split(" ", 1)[0] or None


def derive_outcome(
    *,
    policy_decision: PolicyDecision | None,
    execution: ExecutionResult | None,
    escalation: EscalationResult | None,
) -> AuditOutcome:
    """Derive a final outcome without granting recovery authority."""
    if escalation is not None and escalation.status in (
        EscalationStatus.OPEN,
        EscalationStatus.FAILED_CLOSED,
    ):
        return AuditOutcome.ESCALATED
    if execution is not None and execution.status == ExecutionStatus.SCHEDULED:
        # Authorized but not yet run: pending, never "recovered".
        return AuditOutcome.PENDING
    if execution is not None and execution.status == ExecutionStatus.FAILED:
        return AuditOutcome.EXECUTION_FAILED
    if execution is not None and execution.status == ExecutionStatus.SUCCESS and execution.executed:
        return AuditOutcome.RECOVERED
    if (
        policy_decision is not None
        and policy_decision.action == PolicyAction.NO_ACTION
        and not policy_decision.escalation_required
    ):
        # Left to Razorpay's own retries: nothing was denied.
        return AuditOutcome.RECORDED
    if policy_decision is not None and not policy_decision.automatic_recovery_allowed:
        return AuditOutcome.DENIED
    return AuditOutcome.RECORDED


class AuditLogger:
    """Append-only SQLite audit logger.

    Args:
        database_url: SQLite URL. Defaults to ``settings.database_url``.
    """

    def __init__(self, database_url: str | None = None) -> None:
        import threading
        self._database_url = (
            database_url if database_url is not None else settings.database_url
        )
        self._path = resolve_sqlite_path(self._database_url)
        self._connection = connect(self._database_url)
        self._lock = threading.Lock()
        self._connection.execute(_CREATE_TABLE_SQL)
        for statement in _APPEND_ONLY_TRIGGERS_SQL:
            self._connection.execute(statement)
        self._connection.commit()

    def ping(self) -> bool:
        """The connection answers a trivial query (readiness check)."""
        with self._lock:
            return self._connection.execute("SELECT 1").fetchone() == (1,)

    @property
    def database_url(self) -> str:
        return self._database_url

    def record(
        self,
        payment_event: FailedTransactionEvent | None,
        *,
        classification: ClassificationResult | None = None,
        recommendation: RecoveryRecommendation | None = None,
        policy_decision: PolicyDecision | None = None,
        reasoning: ReasoningResult | None = None,
        execution: ExecutionResult | None = None,
        escalation: EscalationResult | None = None,
        timestamp: datetime | None = None,
        extra: dict[str, Any] | None = None,
    ) -> AuditWriteResult:
        """Append one audit event.

        Failures return ``recorded=False`` and never authorize recovery.
        The original payment event and policy decision are not mutated.
        """
        now = timestamp if timestamp is not None else datetime.now(timezone.utc)
        audit_id = str(uuid.uuid4())

        try:
            record = self._build_record(
                audit_id=audit_id,
                now=now,
                payment_event=payment_event,
                classification=classification,
                recommendation=recommendation,
                policy_decision=policy_decision,
                reasoning=reasoning,
                execution=execution,
                escalation=escalation,
                extra=extra,
            )
            payload = redact_secrets(record.model_dump(mode="json"))
            payload_str = json.dumps(payload, sort_keys=True)

            with self._lock:
                # The chain head and the new row in one write transaction, so a
                # second process cannot link to the same previous hash.
                self._connection.execute("BEGIN IMMEDIATE")
                cursor = self._connection.execute(
                    "SELECT record_hash FROM audit_log ORDER BY rowid DESC LIMIT 1"
                )
                row = cursor.fetchone()
                previous_hash = row[0] if row else None

                record_hash = chain_hash(previous_hash, payload_str)

                self._connection.execute(
                    _INSERT_SQL,
                    (
                        record.audit_id,
                        record.timestamp.isoformat(),
                        record.event_id,
                        record.payment_id,
                        payload_str,
                        previous_hash,
                        record_hash,
                    ),
                )
                self._connection.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Audit append failed: %s", exc)
            try:
                self._connection.rollback()
            except Exception:  # noqa: BLE001
                pass
            return AuditWriteResult(
                recorded=False,
                audit_id=None,
                error=reference("Audit write", exc),
                authorizes_recovery=False,
                record=None,
            )

        return AuditWriteResult(
            recorded=True,
            audit_id=record.audit_id,
            error=None,
            authorizes_recovery=False,
            record=record,
        )

    def verify_chain(self) -> dict[str, Any]:
        """Recompute every hash and confirm the chain still holds.

        Storing a chain is not the same as being able to prove it. This walks
        the log in insertion order, recomputes each record's hash from the
        previous hash plus the stored payload, and reports the first record
        that does not match.

        Detects an edited payload, a deleted row, and a reordered one — the
        three ways a log gets quietly rewritten. Read-only.
        """
        sql = (
            "SELECT rowid, audit_id, payload, previous_hash, record_hash "
            "FROM audit_log ORDER BY rowid"
        )
        try:
            rows = self._read(sql)
        except sqlite3.Error as exc:  # noqa: BLE001
            logger.warning("Audit chain verification failed: %s", exc)
            return {
                "valid": False,
                "records_checked": 0,
                "broken_at": None,
                "reason": reference("Reading the audit log", exc),
            }

        keyed = bool(settings.audit_hmac_key.get_secret_value())
        expected_previous: str | None = None
        for index, (_rowid, audit_id, payload, previous_hash, record_hash) in enumerate(
            rows
        ):
            # A record must name the hash that actually precedes it. This is
            # what a deletion or a reordering breaks.
            if previous_hash != expected_previous:
                return {
                    "valid": False,
                    "keyed": keyed,
                    "records_checked": index,
                    "broken_at": audit_id,
                    "reason": (
                        "Record does not follow the one before it — a row has "
                        "been deleted, inserted, or reordered."
                    ),
                }

            if chain_hash(previous_hash, payload) != record_hash:
                return {
                    "valid": False,
                    "keyed": keyed,
                    "records_checked": index,
                    "broken_at": audit_id,
                    "reason": (
                        "Stored hash does not match the payload — this "
                        "record has been edited since it was written, or was "
                        "written under a different AUDIT_HMAC_KEY."
                    ),
                }
            expected_previous = record_hash

        return {
            "valid": True,
            "keyed": keyed,
            "records_checked": len(rows),
            "broken_at": None,
            "reason": (
                f"All {len(rows)} records hash to their stored values and "
                "link to the record before them."
            ),
        }

    def outcome_stats(self, min_observations: int = 1) -> list[dict[str, Any]]:
        """What has actually worked, per failure cause and action.

        Read-only aggregate over the append-only log — the record of what the
        system really did, not an assumption about what should work. This is
        what lets the advisor choose an action on evidence instead of guessing.

        Only terminal payment outcomes count. A duplicate or a policy-rejected
        execution says nothing about whether an action recovers money, so
        counting them would bias the rate.
        """
        sql = """
        SELECT
            json_extract(payload, '$.classification_category') AS category,
            json_extract(payload, '$.policy_action')           AS action,
            SUM(CASE WHEN json_extract(payload, '$.execution_status') = 'success'
                     THEN 1 ELSE 0 END)                        AS recovered,
            COUNT(*)                                           AS attempts
        FROM audit_log
        WHERE json_extract(payload, '$.execution_status') IN ('success', 'failed')
          AND category IS NOT NULL
          AND action IS NOT NULL
        GROUP BY category, action
        HAVING attempts >= ?
        ORDER BY attempts DESC
        """
        try:
            rows = self._read(sql, (min_observations,))
        except sqlite3.Error as exc:  # noqa: BLE001
            # Statistics are an optimisation. Losing them must never stop a
            # payment being recovered.
            logger.warning("Audit outcome_stats failed: %s", exc)
            return []
        return [
            {
                "category": row[0],
                "action": row[1],
                "recovered": row[2],
                "attempts": row[3],
                "success_rate": round(row[2] / row[3], 3) if row[3] else 0.0,
                # A rate from 3 observations means little; say how little.
                # Beta(1, 1) posterior mean and a 95% Wilson interval.
                "posterior_mean": round((row[2] + 1) / (row[3] + 2), 3),
                **_wilson(row[2], row[3]),
            }
            for row in rows
        ]

    def list_records(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
        outcome: str | None = None,
    ) -> list[AuditRecord]:
        """Return audit rows in append order (oldest first).

        Args:
            limit: Maximum rows to return. ``None`` returns all (default,
                preserving the original behavior).
            offset: Number of rows to skip, for pagination.
            outcome: Optional ``final_outcome`` filter (e.g. "recovered").
        """
        sql = "SELECT payload FROM audit_log"
        params: list[Any] = []
        if outcome is not None:
            sql += " WHERE json_extract(payload, '$.final_outcome') = ?"
            params.append(outcome)
        sql += " ORDER BY rowid ASC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        elif offset:
            # SQLite requires a LIMIT before OFFSET; -1 means "all remaining".
            sql += " LIMIT -1 OFFSET ?"
            params.append(int(offset))

        records: list[AuditRecord] = []
        for (payload,) in self._read(sql, params):
            data = json.loads(payload)
            records.append(AuditRecord.model_validate(data))
        return records

    def telemetry_totals(self) -> dict[str, float]:
        """Totals for /telemetry, aggregated in SQL rather than by loading and
        re-parsing every record on each request."""
        rows = self._read(
            """
            SELECT
                COUNT(*),
                SUM(json_extract(payload, '$.final_outcome') = 'recovered'),
                SUM(json_extract(payload, '$.reasoning_is_fallback') IS NOT NULL),
                SUM(json_extract(payload, '$.reasoning_is_fallback') = 1),
                AVG(json_extract(payload, '$.recommendation_latency_ms'))
            FROM audit_log
            """
        )
        total, recovered, reasoned, fallback, latency = rows[0] if rows else (0, 0, 0, 0, None)
        return {
            "total": int(total or 0),
            "recovered": int(recovered or 0),
            "reasoned": int(reasoned or 0),
            "fallback": int(fallback or 0),
            "average_latency_ms": float(latency or 0.0),
        }

    def count_records(self, *, outcome: str | None = None) -> int:
        """Return the total number of audit rows (optionally filtered)."""
        sql = "SELECT COUNT(*) FROM audit_log"
        params: list[Any] = []
        if outcome is not None:
            sql += " WHERE json_extract(payload, '$.final_outcome') = ?"
            params.append(outcome)
        rows = self._read(sql, params)
        return int(rows[0][0]) if rows else 0

    def get_approved_payment_history(
        self, customer_id: str, *, limit: int = 5
    ) -> ApprovedPaymentHistory:
        """Return a redacted aggregate history suitable for model context.

        The audit log stores only a stable pseudonymous customer reference.
        This method never returns the underlying rows or customer identifier;
        it exposes bounded counts and recent outcome/category values only.
        """
        customer_ref = _pseudonymise(customer_id)
        if not customer_ref:
            return ApprovedPaymentHistory()

        safe_limit = max(1, min(int(limit), 20))
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload FROM audit_log "
                "WHERE json_extract(payload, '$.customer_ref') = ? "
                "ORDER BY rowid DESC LIMIT ?",
                (customer_ref, safe_limit),
            ).fetchall()

        payloads = [json.loads(row[0]) for row in rows]
        recovered_amount = sum(
            int(payload.get("amount_recovered") or 0)
            for payload in payloads
            if isinstance(payload.get("amount_recovered"), (int, float))
        )
        outcomes = [
            str(payload.get("final_outcome"))
            for payload in payloads
            if payload.get("final_outcome")
        ]
        recovery_outcomes = {"recovered", "pending", "execution_failed"}
        return ApprovedPaymentHistory(
            prior_event_count=len(payloads),
            successful_payment_count=sum(
                1 for outcome in outcomes if outcome == "recovered"
            ),
            failed_payment_count=sum(
                1 for outcome in outcomes if outcome != "recovered"
            ),
            recovered_amount=max(0, recovered_amount),
            prior_recovery_attempts=sum(
                1 for outcome in outcomes if outcome in recovery_outcomes
            ),
            last_outcome=outcomes[0] if outcomes else None,
            last_failure_category=(
                payloads[0].get("classification_category")
                if payloads
                else None
            ),
            recent_outcomes=outcomes[:5],
        )

    def export_csv(self) -> str:
        """Export the full audit log as a CSV string."""
        import csv
        import io

        output = io.StringIO()
        writer = csv.writer(output)

        # Write header
        writer.writerow(["rowid", "audit_id", "recorded_at", "event_id", "payment_id", "previous_hash", "record_hash", "final_outcome"])

        for row in self._read(
            "SELECT rowid, audit_id, recorded_at, event_id, payment_id, previous_hash, record_hash, json_extract(payload, '$.final_outcome') "
            "FROM audit_log ORDER BY rowid ASC"
        ):
            writer.writerow(row)

        return output.getvalue()

    def _read(self, sql: str, params: Any = ()) -> list[Any]:
        # One connection is shared by every request thread, so reads take the
        # write lock too: two cursors at once on one sqlite3 connection return
        # each other's rows (seen as a 500 when the dashboard polls in parallel).
        with self._lock:
            return self._connection.execute(sql, params).fetchall()

    def close(self) -> None:
        self._connection.close()

    def _build_record(
        self,
        *,
        audit_id: str,
        now: datetime,
        payment_event: FailedTransactionEvent | None,
        classification: ClassificationResult | None,
        recommendation: RecoveryRecommendation | None,
        policy_decision: PolicyDecision | None,
        reasoning: ReasoningResult | None,
        execution: ExecutionResult | None,
        escalation: EscalationResult | None,
        extra: dict[str, Any] | None,
    ) -> AuditRecord:
        event_id = "unknown"
        payment_id = "unknown"
        attempt_number = None
        amount = None
        merchant_id = None
        customer_ref = None
        transaction_type = None
        mandate_status = None
        if payment_event is None and escalation is not None:
            # An escalation with no payment behind it, e.g. a halted
            # subscription: name it by the ids the escalation carries.
            event_id = escalation.event_id
            payment_id = escalation.payment_id
        if isinstance(payment_event, FailedTransactionEvent):
            event_id = payment_event.event_id
            payment_id = payment_event.razorpay_payment_id
            attempt_number = payment_event.attempt_number
            amount = payment_event.amount
            merchant_id = payment_event.merchant_id
            customer_ref = _pseudonymise(payment_event.customer_id)
            transaction_type = getattr(
                payment_event.type, "value", payment_event.type
            )
            mandate_status = getattr(
                payment_event.mandate_status, "value", payment_event.mandate_status
            )

        error_parts: list[str] = []
        if execution is not None and execution.error:
            error_parts.append(execution.error)
        if reasoning is not None and reasoning.error:
            error_parts.append(reasoning.error)
        if extra:
            extra_error = extra.get("error")
            if extra_error:
                error_parts.append(str(extra_error))

        error = redact_secrets("; ".join(error_parts)) if error_parts else None
        if isinstance(error, str) and not error:
            error = None

        return AuditRecord(
            audit_id=audit_id,
            event_id=event_id,
            payment_id=payment_id,
            timestamp=now,
            classification_category=(
                classification.category.value if classification is not None else None
            ),
            classification_reason=(
                classification.reason if classification is not None else None
            ),
            recommendation_success=(
                recommendation.success if recommendation is not None else None
            ),
            recommendation_model=(
                recommendation.model_id if recommendation is not None else None
            ),
            recommendation_latency_ms=(
                recommendation.latency_ms if recommendation is not None else None
            ),
            recommendation_prompt_version=(
                recommendation.prompt_version if recommendation is not None else None
            ),
            recommendation_revenue_at_risk=(
                recommendation.revenue_at_risk if recommendation is not None else None
            ),
            recommendation_risk_score=(
                recommendation.risk_score if recommendation is not None else None
            ),
            recommendation_suggested_cause=(
                recommendation.suggested_cause.value
                if recommendation is not None and recommendation.suggested_cause is not None
                else None
            ),
            recommendation_suggested_action=(
                recommendation.suggested_action.value
                if recommendation is not None and recommendation.suggested_action is not None
                else None
            ),
            recommendation_confidence=(
                recommendation.confidence if recommendation is not None else None
            ),
            recommendation_evidence=(
                recommendation.evidence if recommendation is not None else []
            ),
            recommendation_status=(
                policy_decision.recommendation_status
                if policy_decision is not None
                else None
            ),
            recommendation_is_fallback=(
                recommendation.is_fallback if recommendation is not None else None
            ),
            recommendation_fallback_reason=(
                recommendation.fallback_reason.value
                if recommendation is not None and recommendation.fallback_reason is not None
                else None
            ),
            policy_action=(
                policy_decision.action.value if policy_decision is not None else None
            ),
            policy_reason=(
                policy_decision.reason if policy_decision is not None else None
            ),
            automatic_recovery_allowed=(
                policy_decision.automatic_recovery_allowed
                if policy_decision is not None
                else None
            ),
            reasoning_success=(
                reasoning.success if reasoning is not None else None
            ),
            reasoning_reference=(
                reasoning.model_id if reasoning is not None else None
            ),
            execution_status=(
                execution.status.value if execution is not None else None
            ),
            execution_reference=(
                execution.execution_id if execution is not None else None
            ),
            escalation_status=(
                escalation.status.value if escalation is not None else None
            ),
            escalation_reference=(
                escalation.escalation_id if escalation is not None else None
            ),
            final_outcome=derive_outcome(
                policy_decision=policy_decision,
                execution=execution,
                escalation=escalation,
            ),
            error=error if isinstance(error, str) or error is None else str(error),
            attempt_number=attempt_number,
            amount=amount,
            merchant_id=merchant_id,
            customer_ref=customer_ref,
            transaction_type=transaction_type,
            mandate_status=mandate_status,
            # --- Decision chain ---
            classification_rule_id=(
                classification.rule_id if classification is not None else None
            ),
            policy_rule_id=(
                policy_decision.rule_id if policy_decision is not None else None
            ),
            amount_limit=(
                policy_decision.amount_limit if policy_decision is not None else None
            ),
            max_retries=(
                policy_decision.max_retries_for_category
                if policy_decision is not None
                else None
            ),
            cooldown_seconds=(
                getattr(policy_decision, "cooldown_seconds", None)
                if policy_decision is not None
                else None
            ),
            scheduled_for=(
                _scheduled_for(execution) if execution is not None else None
            ),
            payment_status=(
                execution.payment_status if execution is not None else None
            ),
            amount_recovered=(
                execution.amount_recovered if execution is not None else None
            ),
            escalation_trigger=(
                escalation.trigger.value
                if escalation is not None and escalation.trigger is not None
                else None
            ),
            reasoning_is_fallback=(
                reasoning.is_fallback if reasoning is not None else None
            ),
            action_source=(extra or {}).get("action_source"),
            delay_source=(extra or {}).get("delay_source"),
            policy_default_action=(extra or {}).get("policy_default_action"),
            action_propensity=(extra or {}).get("action_propensity"),
            outreach_delivered=(extra or {}).get("outreach_delivered"),
            outreach_reference=(extra or {}).get("outreach_reference"),
        )
