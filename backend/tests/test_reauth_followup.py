"""No response to a re-authorisation request in 72 hours → a person.

Implementation plan, policy table: "Expired/paused mandate | Trigger
re-authorization request | 1 attempt, no auto-retry after | no response in
72h → escalate".
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.audit.result import AuditOutcome
from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.executor.mock import MockExecutor
from app.models.payment_event import FailedTransactionEvent
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import REAUTH_RESPONSE_WINDOW_SECONDS, RecoveryPolicyEngine
from app.reasoning.engine import RecoveryReasoner
from app.scheduler import run_due_jobs

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _event() -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id="evt_reauth", razorpay_payment_id="pay_reauth", merchant_id="m",
        customer_id="cust_r", type="subscription", amount=49_900, currency="INR",
        payment_method="card", error_code="INSUFFICIENT_FUNDS",
        error_description="x", failure_category="unknown", attempt_number=1,
        mandate_status="expired", timestamp=NOW,
    )


def test_a_reauth_request_is_checked_after_72h_and_escalated(tmp_path):
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/s.db")
    audit = AuditLogger(database_url=f"sqlite:///{tmp_path}/a.db")

    def build(with_store):
        return RecoveryPipeline(
            classifier=FailureClassifier(), policy_engine=RecoveryPolicyEngine(),
            reasoner=RecoveryReasoner(nim_api_key=""),
            executor=MockExecutor(state_store=store),
            escalation_handler=EscalationHandler(), audit_logger=audit,
            state_store=store if with_store else None,
        )

    first = build(True).process(_event())
    assert first.execution.executed is True

    (job,) = store.list_jobs(status="pending")
    eligible = datetime.fromisoformat(job["next_eligible_at"])
    assert eligible - NOW >= timedelta(seconds=REAUTH_RESPONSE_WINDOW_SECONDS - 5)

    assert run_due_jobs(store, build(False), now=NOW + timedelta(hours=71)).ran == 0
    report = run_due_jobs(store, build(False), now=NOW + timedelta(hours=73))
    assert report.escalated == 1
    assert store.list_jobs()[0]["status"] == "escalated"
    (record,) = [r for r in audit.list_records(limit=None) if r.event_id == "evt_reauth_r2"]
    assert record.final_outcome is AuditOutcome.ESCALATED
