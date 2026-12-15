"""Subscriptions and mandates follow Razorpay's lifecycle, not Reflow's retries.

Razorpay Subscriptions retries a failed card or UPI charge on T+1, T+2 and
T+3 and emails the customer itself, then halts the subscription. Reflow stays
out of that loop and takes the case only on subscription.halted.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from app.audit.result import AuditOutcome
from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.escalation.result import EscalationStatus
from app.executor.mock import SimulatedPaymentExecutor
from app.models.payment_event import (
    FailedTransactionEvent,
    MandateStatus,
    RazorpayContext,
)
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import RecoveryPolicyEngine
from app.policy.result import CHARGE_ACTIONS, PolicyAction
from app.reasoning.engine import RecoveryReasoner
from tests.test_webhook import _body, _post, _sign
from tests.test_webhook import _secret  # noqa: F401  (autouse fixture)

T0 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)


def _event(*, invoice_id=None, mandate=None, code="INSUFFICIENT_FUNDS", attempt=1,
           kind="subscription") -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id=f"evt_sub_{uuid.uuid4().hex[:8]}",
        razorpay_payment_id=f"pay_sub_{uuid.uuid4().hex[:8]}",
        merchant_id="m", customer_id="c", type=kind,
        amount=49_900, currency="INR", payment_method="card",
        error_code=code, error_description="x", failure_category="unknown",
        attempt_number=attempt, mandate_status=mandate, timestamp=T0,
        razorpay=RazorpayContext(invoice_id=invoice_id) if invoice_id else None,
    )


def _decide(event):
    classification = FailureClassifier().classify(event)
    return RecoveryPolicyEngine().evaluate(event, classification)


def _pipeline(tmp_path):
    audit = AuditLogger(database_url=f"sqlite:///{tmp_path}/audit.db")
    return RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        reasoner=RecoveryReasoner(nim_api_key=""),
        executor=SimulatedPaymentExecutor(),
        escalation_handler=EscalationHandler(),
        audit_logger=audit,
    ), audit


class TestRazorpayOwnsSubscriptionRetries:
    def test_a_subscription_invoice_failure_is_left_to_razorpay(self):
        decision = _decide(_event(invoice_id="inv_123"))
        assert decision.action is PolicyAction.NO_ACTION
        assert decision.automatic_recovery_allowed is False
        assert decision.escalation_required is False
        assert decision.rule_id == "policy.subscription.razorpay_retrying"

    def test_nothing_runs_nobody_is_paged_and_it_is_not_called_a_denial(self, tmp_path):
        pipeline, audit = _pipeline(tmp_path)
        result = pipeline.process(_event(invoice_id="inv_123"))
        assert result.execution is None or result.execution.executed is False
        assert result.escalation.status is EscalationStatus.NOT_REQUIRED
        assert audit.list_records()[0].final_outcome is AuditOutcome.RECORDED

    def test_a_merchant_run_recurring_charge_still_follows_policy(self):
        """No invoice means Razorpay Subscriptions is not retrying it."""
        decision = _decide(_event(invoice_id=None))
        assert decision.action is PolicyAction.SCHEDULED_RETRY


class TestInactiveMandates:
    @pytest.mark.parametrize(
        "mandate", [MandateStatus.EXPIRED, MandateStatus.PAUSED, MandateStatus.CANCELLED]
    )
    def test_only_reauthorisation_never_a_charge(self, mandate):
        decision = _decide(_event(mandate=mandate))
        assert decision.action is PolicyAction.TRIGGER_REAUTHORIZATION
        assert decision.permitted_actions == [PolicyAction.TRIGGER_REAUTHORIZATION]
        assert not set(decision.permitted_actions) & CHARGE_ACTIONS

    def test_asks_once_then_escalates(self):
        decision = _decide(_event(mandate=MandateStatus.EXPIRED, attempt=2))
        assert decision.action is PolicyAction.ESCALATE

    def test_an_active_mandate_keeps_the_category_rule(self):
        decision = _decide(_event(mandate=MandateStatus.ACTIVE))
        assert decision.action is PolicyAction.SCHEDULED_RETRY

    def test_unknown_still_escalates(self):
        decision = _decide(_event(mandate=MandateStatus.EXPIRED, code="SOMETHING_NEW"))
        assert decision.action is PolicyAction.ESCALATE


def _subscription_body(event: str, **entity) -> bytes:
    return json.dumps({
        "entity": "event",
        "event": event,
        "contains": ["subscription"],
        "payload": {"subscription": {"entity": {
            "id": "sub_halt_1", "entity": "subscription", "status": "halted",
            "customer_id": "cust_1", "plan_id": "plan_1", **entity,
        }}},
    }).encode()


class TestSubscriptionWebhooks:
    def test_a_failed_invoice_payment_is_deferred_end_to_end(self):
        raw = _body(id=f"pay_{uuid.uuid4().hex[:8]}", invoice_id="inv_abc",
                    token_id="token_1")
        body = _post(raw, _sign(raw)).json()
        assert body["processed"] is True
        assert body["action"] == PolicyAction.NO_ACTION.value

    def test_pending_is_acknowledged_without_action(self):
        raw = _subscription_body("subscription.pending", status="pending")
        body = _post(raw, _sign(raw)).json()
        assert body == {"accepted": True, "processed": False,
                        "reason": "Razorpay is retrying the charge; no action"}

    def test_a_halt_is_escalated_once(self):
        from app.services import get_services

        sub_id = f"sub_{uuid.uuid4().hex[:8]}"
        raw = _subscription_body("subscription.halted", id=sub_id)
        delivery = f"evt_{uuid.uuid4().hex}"

        first = _post(raw, _sign(raw), event_id=delivery).json()
        again = _post(raw, _sign(raw), event_id=delivery).json()

        assert first["processed"] is True
        assert again["reason"] == "duplicate delivery"
        records = [
            r for r in get_services().audit_logger.list_records(limit=None)
            if r.event_id == f"evt_sub_halted_{sub_id}"
        ]
        assert len(records) == 1
        assert records[0].final_outcome is AuditOutcome.ESCALATED
        assert records[0].payment_id == sub_id

    def test_a_subscription_event_without_an_id_is_refused(self):
        raw = json.dumps({"event": "subscription.halted",
                          "payload": {"subscription": {"entity": {}}}}).encode()
        assert _post(raw, _sign(raw)).status_code == 400
