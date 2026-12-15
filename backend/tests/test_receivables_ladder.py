"""The receivables ladder, end to end through the pipeline and the scheduler.

Product values (chosen 2026-12-15): reminders at T-3, T0, +7, +15 and +30
days from the due date, then a person. Reminders are exempt from the global
cap of 2 automated executions; charges are not.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.audit.result import AuditOutcome
from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.executor.mock import MockExecutor
from app.executor.result import ExecutionStatus
from app.models.payment_event import FailedTransactionEvent
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import RECEIVABLE_LADDER_DAYS, RecoveryPolicyEngine
from app.reasoning.engine import RecoveryReasoner
from app.scheduler import run_due_jobs

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
def _no_message_cap(monkeypatch):
    """The ladder spans weeks but the test runs in a second, and the 24h
    message cap reads the wall clock; it has its own tests."""
    monkeypatch.setattr("app.executor.base.MAX_MESSAGES_PER_CUSTOMER", 100)


def _invoice(due: datetime) -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id="evt_inv_ladder", razorpay_payment_id="pay_inv_ladder",
        merchant_id="m", customer_id="cust_inv", type="one_time", amount=400_000,
        currency="INR", payment_method="netbanking", error_code="INVOICE_OVERDUE",
        error_description="Invoice overdue", failure_category="unknown",
        attempt_number=1, mandate_status=None, timestamp=NOW, due_date=due,
    )


def _pipelines(tmp_path):
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/state.db")
    audit = AuditLogger(database_url=f"sqlite:///{tmp_path}/audit.db")

    def build(with_store: bool):
        return RecoveryPipeline(
            classifier=FailureClassifier(), policy_engine=RecoveryPolicyEngine(),
            reasoner=RecoveryReasoner(nim_api_key=""),
            executor=MockExecutor(state_store=store),
            escalation_handler=EscalationHandler(), audit_logger=audit,
            state_store=store if with_store else None,
        )

    return store, audit, build(True), build(False)


def _pending(store):
    return [
        (job["event_id"], datetime.fromisoformat(job["next_eligible_at"]))
        for job in store.list_jobs(status="pending")
    ]


def test_an_invoice_due_later_waits_for_its_first_rung(tmp_path):
    store, _, pipeline, _ = _pipelines(tmp_path)
    due = NOW + timedelta(days=10)
    result = pipeline.process(_invoice(due))
    assert result.execution.status is ExecutionStatus.SCHEDULED
    assert _pending(store) == [("evt_inv_ladder", due - timedelta(days=3))]


def test_every_rung_runs_once_then_a_person_takes_over(tmp_path):
    store, audit, pipeline, worker = _pipelines(tmp_path)
    due = NOW + timedelta(days=10)
    pipeline.process(_invoice(due))

    sent = 0
    for days in RECEIVABLE_LADDER_DAYS:
        report = run_due_jobs(store, worker, now=due + timedelta(days=days))
        sent += report.ran
    assert sent == len(RECEIVABLE_LADDER_DAYS)

    # The hand-off job sits at the last rung; the next pass escalates.
    run_due_jobs(store, worker, now=due + timedelta(days=31))
    escalated = [
        r for r in audit.list_records(limit=None)
        if r.event_id.endswith(f"_r{len(RECEIVABLE_LADDER_DAYS) + 1}")
    ]
    assert len(escalated) == 1
    assert escalated[0].final_outcome is AuditOutcome.ESCALATED
    assert _pending(store) == []


def test_a_late_invoice_gets_one_reminder_now_not_a_burst(tmp_path):
    """Due 20 days ago: four rungs are already past. One reminder goes out
    now, and the next is the +30 rung, not four catch-up messages."""
    store, _, pipeline, _ = _pipelines(tmp_path)
    due = NOW - timedelta(days=20)
    result = pipeline.process(_invoice(due))
    assert result.execution.executed is True
    assert _pending(store) == [("evt_inv_ladder_r5", due + timedelta(days=30))]


def test_charges_are_still_capped_at_two(tmp_path):
    """The exemption covers reminders only."""
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/c.db")
    args = dict(payment_id="p", action="scheduled_retry", max_executions=2,
                min_gap_seconds=0, now=NOW)
    assert store.reserve_execution(idempotency_key="a", event_id="e1", **args) == "reserved"
    assert store.reserve_execution(idempotency_key="b", event_id="e2", **args) == "reserved"
    assert store.reserve_execution(idempotency_key="c", event_id="e3", **args) == "cap"


def test_reminders_do_not_use_up_the_charge_cap(tmp_path):
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/r.db")
    for n in range(4):
        assert store.reserve_execution(
            idempotency_key=f"r{n}", payment_id="p", event_id=f"e{n}",
            action="send_payment_reminder", max_executions=None,
            min_gap_seconds=0, now=NOW,
        ) == "reserved"
    assert store.reserve_execution(
        idempotency_key="charge", payment_id="p", event_id="ec",
        action="scheduled_retry", max_executions=2, min_gap_seconds=0, now=NOW,
    ) == "reserved"
