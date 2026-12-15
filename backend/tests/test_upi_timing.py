"""UPI AutoPay executes outside NPCI's peak hours.

NPCI UPI Consolidated Circular NPCI/UPI/CC/01 v1.0 (18 Sep 2026), clause 12.8
row 5 and the peak-hours definition: 10:00-13:00 and 17:00-21:30 IST.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.executor.mock import SimulatedPaymentExecutor
from app.models.payment_event import FailedTransactionEvent
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import IST, next_upi_autopay_slot, RecoveryPolicyEngine
from app.reasoning.engine import RecoveryReasoner


def _ist(hour, minute=0):
    return datetime(2026, 9, 2, hour, minute, tzinfo=IST)


@pytest.mark.parametrize(
    "at, expected",
    [
        (_ist(9, 59), _ist(9, 59)),
        (_ist(10, 0), _ist(13, 0)),
        (_ist(12, 59), _ist(13, 0)),
        (_ist(13, 0), _ist(13, 0)),
        (_ist(17, 0), _ist(21, 30)),
        (_ist(21, 29), _ist(21, 30)),
        (_ist(21, 30), _ist(21, 30)),
        (_ist(2, 0), _ist(2, 0)),
    ],
)
def test_peak_times_move_to_the_end_of_the_window(at, expected):
    assert next_upi_autopay_slot(at) == expected


def test_utc_inputs_are_judged_in_ist():
    at = datetime(2026, 9, 2, 5, 0, tzinfo=timezone.utc)  # 10:30 IST
    moved = next_upi_autopay_slot(at)
    assert moved.astimezone(IST) == _ist(13, 0)
    assert moved.tzinfo == timezone.utc


def _event(method: str) -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id=f"evt_upi_{method}", razorpay_payment_id=f"pay_upi_{method}",
        merchant_id="m", customer_id="c", type="subscription", amount=49_900,
        currency="INR", payment_method=method, error_code="INSUFFICIENT_FUNDS",
        error_description="x", failure_category="unknown", attempt_number=1,
        mandate_status="active", timestamp=_ist(9),
    )


def _schedule(tmp_path, method: str, now: datetime):
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/{method}.db")
    pipeline = RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        reasoner=RecoveryReasoner(nim_api_key=""),
        executor=SimulatedPaymentExecutor(state_store=store),
        escalation_handler=EscalationHandler(),
        audit_logger=AuditLogger(database_url=f"sqlite:///{tmp_path}/a_{method}.db"),
        state_store=store,
    )
    event = _event(method)
    decision = pipeline.policy_engine.evaluate(event, FailureClassifier().classify(event))
    pipeline._schedule(event, decision, decision.cooldown_seconds, now)
    return datetime.fromisoformat(store.list_jobs()[0]["next_eligible_at"])


def test_a_upi_mandate_retry_lands_after_the_peak(tmp_path):
    """24h after 11:00 IST is 11:00 IST, inside the morning peak."""
    eligible = _schedule(tmp_path, "upi", now=_ist(11))
    assert eligible.astimezone(IST) == _ist(13) + timedelta(days=1)


def test_a_card_mandate_retry_is_not_moved(tmp_path):
    eligible = _schedule(tmp_path, "card", now=_ist(11))
    assert eligible.astimezone(IST) == _ist(11) + timedelta(days=1)
