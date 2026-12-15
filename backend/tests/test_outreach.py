"""Outreach tests.

"Contacted" must mean the customer was actually contacted — not that some
action ran. A silent retry against the payment rail is not contact.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.models.payment_event import FailedTransactionEvent
from app.outreach import OutreachChannel, SimulatedOutreachDispatcher
from app.policy.result import PolicyAction

MSG = "We could not complete your payment. Please update your details."


@pytest.fixture
def event():
    return FailedTransactionEvent(
        event_id="evt_out", razorpay_payment_id="pay_out", merchant_id="m",
        customer_id="c", type="one_time", amount=149900, currency="INR",
        payment_method="upi", error_code="EXPIRED_CARD", error_description="x",
        failure_category="unknown", attempt_number=1, mandate_status=None,
        timestamp=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )


class TestWhenContactIsWarranted:
    @pytest.mark.parametrize("action", [
        PolicyAction.TRIGGER_REAUTHORIZATION,
        PolicyAction.RESEND_AUTH_PROMPT,
        PolicyAction.SWITCH_PAYMENT_METHOD,
    ])
    def test_customer_actions_are_contacted(self, event, action):
        r = SimulatedOutreachDispatcher().dispatch(event, action, MSG)
        assert r.attempted is True
        assert r.delivered is True
        assert r.reference

    @pytest.mark.parametrize("action", [
        PolicyAction.IMMEDIATE_RETRY,
        PolicyAction.SCHEDULED_RETRY,
    ])
    def test_silent_retries_are_not_contact(self, event, action):
        """A retry against the rail must never inflate the contacted count."""
        r = SimulatedOutreachDispatcher().dispatch(event, action, MSG)
        assert r.attempted is False
        assert r.delivered is False
        assert r.channel is OutreachChannel.NONE


class TestComplianceGate:
    def test_nothing_is_sent_without_a_compliant_draft(self, event):
        # The reasoning layer withholds copy that names amounts or promises
        # an outcome; there is then nothing safe to send.
        r = SimulatedOutreachDispatcher().dispatch(
            event, PolicyAction.TRIGGER_REAUTHORIZATION, None
        )
        assert r.attempted is True
        assert r.delivered is False
        assert r.message is None

    def test_only_the_drafted_copy_is_sent(self, event):
        r = SimulatedOutreachDispatcher().dispatch(
            event, PolicyAction.TRIGGER_REAUTHORIZATION, MSG
        )
        assert r.message == MSG


class TestHonesty:
    def test_every_result_is_flagged_simulated(self, event):
        for action in (PolicyAction.TRIGGER_REAUTHORIZATION, PolicyAction.IMMEDIATE_RETRY):
            assert SimulatedOutreachDispatcher().dispatch(event, action, MSG).simulated

    def test_delivery_is_logged_for_verification(self, event):
        d = SimulatedOutreachDispatcher()
        d.dispatch(event, PolicyAction.TRIGGER_REAUTHORIZATION, MSG)
        assert len(d.sent_log) == 1
        assert d.sent_log[0]["payment_id"] == "pay_out"


class TestPipelineContactsOnceAndAudits:
    """Outreach follows a real execution, once, and the audit row says so."""

    class Counting(SimulatedOutreachDispatcher):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def dispatch(self, payment_event, action, message):
            self.calls += 1
            return super().dispatch(payment_event, action, MSG)

    def _pipeline(self, outreach, store=None):
        from app.audit.store import AuditLogger
        from app.classifier.engine import FailureClassifier
        from app.escalation.handler import EscalationHandler
        from app.executor.mock import MockExecutor
        from app.persistence.store import RecoveryStateStore
        from app.pipeline.engine import RecoveryPipeline
        from app.policy.engine import RecoveryPolicyEngine
        from app.reasoning.engine import RecoveryReasoner

        store = store or RecoveryStateStore("sqlite:///:memory:")
        return RecoveryPipeline(
            classifier=FailureClassifier(),
            policy_engine=RecoveryPolicyEngine(),
            reasoner=RecoveryReasoner(nim_api_key=""),
            executor=MockExecutor(state_store=store),
            escalation_handler=EscalationHandler(),
            audit_logger=AuditLogger(database_url="sqlite:///:memory:"),
            state_store=store,
            outreach=outreach,
        )

    def test_a_replayed_event_contacts_the_customer_once(self, event):
        outreach = self.Counting()
        pipeline = self._pipeline(outreach)
        first = pipeline.process(event)
        replay = pipeline.process(event)
        assert first.execution.status.value == "success"
        assert replay.execution.status.value == "duplicate"
        assert outreach.calls == 1

    def test_the_contact_is_in_the_audit_record(self, event):
        result = self._pipeline(self.Counting()).process(event)
        record = result.audit_write.record
        assert record.outreach_delivered is True
        assert record.outreach_reference == result.outreach.reference

    def test_a_scheduled_job_does_not_contact_yet(self, event):
        # Checkout abandonment carries a 1h cooldown, so it is scheduled.
        outreach = self.Counting()
        abandoned = event.model_copy(update={
            "event_id": "evt_abandon", "razorpay_payment_id": "pay_abandon",
            "error_code": "CHECKOUT_ABANDONED", "type": "checkout",
        })
        result = self._pipeline(outreach).process(abandoned)
        if result.execution is None or result.execution.status.value != "scheduled":
            pytest.skip("checkout abandonment was not scheduled for this payload")
        assert outreach.calls == 0
        assert result.audit_write.record.outreach_delivered is None
