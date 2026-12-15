"""Classification from Razorpay's own error fields, on real-shaped payloads.

Razorpay's error code is one of BAD_REQUEST_ERROR, GATEWAY_ERROR or
SERVER_ERROR; the granular signal is ``error_reason``. These fixtures follow
the payment.failed samples in Razorpay's webhook docs: one of the three codes
plus a reason, source and step, and sometimes empty fields.
"""

from __future__ import annotations

import json

import pytest

from app.classifier.engine import _REASON_CATEGORIES, FailureClassifier
from app.models.payment_event import FailureCategory
from app.policy.engine import RecoveryPolicyEngine
from app.policy.result import CHARGE_ACTIONS, PolicyAction
from app.razorpay.webhook import parse_failed_payment


def _payload(**entity) -> bytes:
    base = {
        "id": "pay_rzp_1",
        "entity": "payment",
        "amount": 149900,
        "currency": "INR",
        "status": "failed",
        "method": "upi",
        "error_code": "BAD_REQUEST_ERROR",
        "error_description": "Payment failed",
        "error_source": "customer",
        "error_step": "payment_authorization",
        "error_reason": "payment_failed",
        "created_at": 1_788_000_000,
    }
    base.update(entity)
    return json.dumps(
        {"event": "payment.failed", "payload": {"payment": {"entity": base}}}
    ).encode()


def _decide(raw: bytes):
    event = parse_failed_payment(raw)
    classification = FailureClassifier().classify(event)
    return event, classification, RecoveryPolicyEngine().evaluate(event, classification)


def test_the_webhook_keeps_razorpays_fields_apart():
    event = parse_failed_payment(
        _payload(error_reason="insufficient_funds", error_source="issuer")
    )
    assert event.error_code == "BAD_REQUEST_ERROR"
    assert event.error_reason == "insufficient_funds"
    assert event.error_source == "issuer"
    assert event.error_step == "payment_authorization"


def test_empty_and_null_fields_are_absent_not_invented():
    """Razorpay's card sample has empty code and description and null reason."""
    event, classification, decision = _decide(
        _payload(error_code="", error_description="", error_reason=None,
                 error_source=None, error_step=None)
    )
    assert event.error_code == "UNKNOWN"
    assert event.error_reason is None
    assert classification.category is FailureCategory.UNKNOWN
    assert decision.automatic_recovery_allowed is False


def test_the_reason_decides_not_the_code():
    """GATEWAY_ERROR used to mean 'retry immediately' whatever the reason."""
    _, classification, decision = _decide(
        _payload(error_code="GATEWAY_ERROR", error_reason="card_declined")
    )
    assert classification.category is FailureCategory.HARD_DECLINE
    assert classification.source_field == "error_reason"
    assert decision.action not in CHARGE_ACTIONS


def test_an_unknown_reason_is_not_guessed_from_the_description():
    _, classification, decision = _decide(
        _payload(error_reason="some_new_reason",
                 error_description="insufficient balance in account")
    )
    assert classification.category is FailureCategory.UNKNOWN
    assert classification.rule_id == "reason.unmapped"
    assert decision.automatic_recovery_allowed is False


@pytest.mark.parametrize(
    "reason, category",
    [
        ("insufficient_funds", FailureCategory.INSUFFICIENT_FUNDS),
        ("card_expired", FailureCategory.EXPIRED_CARD),
        ("payment_timed_out", FailureCategory.NETWORK_ERROR),
        ("incorrect_otp", FailureCategory.AUTHENTICATION_FAILURE),
        ("payment_risk_check_failed", FailureCategory.HARD_DECLINE),
        ("transaction_frequency_limit_exceeded", FailureCategory.LIMIT_EXCEEDED),
    ],
)
def test_documented_reasons_land_in_their_category(reason, category):
    _, classification, _ = _decide(_payload(error_reason=reason))
    assert classification.category is category


def test_reason_matching_ignores_case_and_spaces():
    _, classification, _ = _decide(_payload(error_reason="  Card_Declined "))
    assert classification.category is FailureCategory.HARD_DECLINE


class TestHardDecline:
    """Never re-present an instrument the issuer or a risk check refused."""

    HARD = [r for r, c in _REASON_CATEGORIES.items() if c is FailureCategory.HARD_DECLINE]

    @pytest.mark.parametrize("reason", HARD)
    def test_no_charge_is_ever_on_the_menu(self, reason):
        _, _, decision = _decide(_payload(error_reason=reason))
        assert decision.action is PolicyAction.SWITCH_PAYMENT_METHOD
        assert set(decision.permitted_actions) == {
            PolicyAction.SWITCH_PAYMENT_METHOD,
            PolicyAction.TRIGGER_REAUTHORIZATION,
        }

    def test_bank_decline_no_longer_offers_a_retry(self):
        _, _, decision = _decide(_payload(error_reason="payment_failed"))
        assert not set(decision.permitted_actions) & CHARGE_ACTIONS


class TestLimitExceeded:
    def test_waits_for_the_window_to_reset(self):
        _, _, decision = _decide(
            _payload(error_reason="transaction_daily_limit_exceeded")
        )
        assert decision.action is PolicyAction.SCHEDULED_RETRY
        assert decision.cooldown_seconds >= 86_400

    def test_retries_once_at_most(self):
        _, _, decision = _decide(
            _payload(error_reason="transaction_daily_limit_exceeded")
        )
        assert decision.max_retries_for_category == 1


def test_only_transient_reasons_allow_an_immediate_retry():
    """Everything that may be retried at once is a technical failure."""
    immediate = {
        reason
        for reason in _REASON_CATEGORIES
        if PolicyAction.IMMEDIATE_RETRY
        in _decide(_payload(error_reason=reason))[2].permitted_actions
    }
    assert immediate == {
        "server_error", "gateway_technical_error", "bank_technical_error",
        "issuer_technical_error", "payment_timed_out", "psp_not_available",
    }


class TestRecurringCardReasons:
    """From Razorpay's recurring-payments card error codes page."""

    @pytest.mark.parametrize(
        "reason, category",
        [
            ("token_expired", FailureCategory.EXPIRED_CARD),
            ("token_deleted", FailureCategory.EXPIRED_CARD),
            ("card_mandate_cancelled", FailureCategory.EXPIRED_CARD),
            ("mandate_current_cycle_allowed_debit_exceeds", FailureCategory.LIMIT_EXCEEDED),
            ("card_mandate_notification_limit_exceeded", FailureCategory.LIMIT_EXCEEDED),
        ],
    )
    def test_mapped(self, reason, category):
        _, classification, _ = _decide(_payload(error_reason=reason))
        assert classification.category is category

    def test_an_opt_out_on_a_mandate_debit_is_a_refusal(self):
        """RBI E-mandate Framework 2026, clause 6(c): the customer may opt out."""
        _, _, decision = _decide(_payload(error_reason="payment_declined", token_id="token_1"))
        assert decision.action is PolicyAction.NO_ACTION
        assert decision.escalation_required is False
        assert decision.rule_id == "policy.mandate.customer_opted_out"

    def test_a_one_time_payment_declined_is_still_a_hard_decline(self):
        _, classification, decision = _decide(_payload(error_reason="payment_declined"))
        assert classification.category is FailureCategory.HARD_DECLINE
        assert decision.action is PolicyAction.SWITCH_PAYMENT_METHOD
