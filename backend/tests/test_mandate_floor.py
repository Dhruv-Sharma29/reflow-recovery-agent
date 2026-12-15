"""No saved mandate is charged sooner than RBI's 24h pre-debit notice.

RBI, Digital Payments – E-mandate Framework, 2026, clause 6(a): the issuer
notifies the customer at least 24 hours before a card, PPI or UPI mandate
debit. "Immediate retry" cannot exist for such a charge.
"""

from __future__ import annotations

import random
from datetime import datetime, timezone

import pytest

from app.classifier.engine import FailureClassifier
from app.models.payment_event import FailedTransactionEvent, MandateStatus, RazorpayContext
from app.policy.engine import MANDATE_PRE_DEBIT_NOTICE_SECONDS, RecoveryPolicyEngine
from app.policy.result import CHARGE_ACTIONS, PolicyAction

DAY = MANDATE_PRE_DEBIT_NOTICE_SECONDS
T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _decide(code="GATEWAY_ERROR", kind="one_time", mandate=None, token=None):
    event = FailedTransactionEvent(
        event_id="evt_floor", razorpay_payment_id="pay_floor",
        merchant_id="m", customer_id="c", type=kind, amount=49_900,
        currency="INR", payment_method="card", error_code=code,
        error_description="x", failure_category="unknown", attempt_number=1,
        mandate_status=mandate, timestamp=T0,
        razorpay=RazorpayContext(token_id=token) if token else None,
    )
    return RecoveryPolicyEngine().evaluate(event, FailureClassifier().classify(event))


@pytest.mark.parametrize(
    "context",
    [
        {"kind": "subscription"},
        {"mandate": MandateStatus.ACTIVE},
        {"token": "token_abc"},
    ],
    ids=["subscription", "active-mandate", "saved-token"],
)
def test_a_network_error_on_a_mandate_waits_for_the_notice(context):
    decision = _decide(**context)
    assert decision.action is PolicyAction.SCHEDULED_RETRY
    assert PolicyAction.IMMEDIATE_RETRY not in decision.permitted_actions
    assert decision.cooldown_seconds >= DAY
    assert decision.cooldown_min_seconds >= DAY


def test_the_advisor_cannot_pick_a_delay_under_the_floor():
    """Insufficient funds used to let the advisor halve 24h to 12h."""
    decision = _decide(code="INSUFFICIENT_FUNDS", kind="subscription")
    assert decision.cooldown_min_seconds == DAY
    assert decision.cooldown_max_seconds >= decision.cooldown_min_seconds


def test_a_one_time_payment_without_a_mandate_is_unchanged():
    """No saved instrument, so no mandate debit and no floor."""
    decision = _decide()
    assert decision.action is PolicyAction.IMMEDIATE_RETRY


def test_customer_actions_are_not_delayed():
    """A link or a re-auth prompt is not a debit; the customer acts."""
    decision = _decide(code="AUTHENTICATION_FAILED", kind="subscription")
    assert decision.action is PolicyAction.RESEND_AUTH_PROMPT
    assert decision.cooldown_seconds == 0


def test_no_mandate_charge_is_ever_authorised_sooner_than_the_notice():
    rng = random.Random(20261215)
    codes = ["GATEWAY_ERROR", "GATEWAY_TIMEOUT", "INSUFFICIENT_FUNDS",
             "CARD_DECLINED", "AUTHENTICATION_FAILED", "CARD_EXPIRED"]
    for _ in range(300):
        kind = rng.choice(["one_time", "subscription"])
        mandate = rng.choice([None, MandateStatus.ACTIVE])
        token = rng.choice([None, "token_abc"])
        decision = _decide(code=rng.choice(codes), kind=kind, mandate=mandate, token=token)
        mandate_debit = kind == "subscription" or mandate or token
        if decision.automatic_recovery_allowed and mandate_debit:
            charges = set(decision.permitted_actions) & CHARGE_ACTIONS
            assert PolicyAction.IMMEDIATE_RETRY not in charges
            if charges:
                assert decision.cooldown_min_seconds >= DAY


class TestTheAmountCapStaysUnderTheAfaThreshold:
    """RBI E-mandate Framework 2026 clause 8(a); NPCI UPI circular clause 14.13."""

    def test_the_policy_refuses_a_limit_above_15000_rupees(self):
        with pytest.raises(ValueError, match="15,000"):
            RecoveryPolicyEngine(amount_limit=1_500_001)

    def test_exactly_15000_rupees_is_allowed(self):
        assert RecoveryPolicyEngine(amount_limit=1_500_000).amount_limit == 1_500_000

    def test_the_setting_cannot_be_configured_above_it(self):
        from pydantic import ValidationError

        from app.config import Settings

        with pytest.raises(ValidationError):
            Settings(_env_file=None, auto_recovery_amount_limit=2_000_000)

    def test_a_zero_or_negative_limit_is_refused(self):
        with pytest.raises(ValueError):
            RecoveryPolicyEngine(amount_limit=0)
