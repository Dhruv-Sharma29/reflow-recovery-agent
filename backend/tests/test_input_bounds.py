"""Everything a caller can send has a size and a shape."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.bodylimit import MAX_BODY_BYTES
from app.main import app
from app.models.payment_event import (
    MAX_AMOUNT_PAISE,
    FailedTransactionEvent,
    RazorpayContext,
)
from tests import authed_client


def _event(**overrides) -> dict:
    event = {
        "event_id": "evt_bounds_1",
        "razorpay_payment_id": "pay_bounds_1",
        "merchant_id": "merch_01",
        "customer_id": "cust_01",
        "type": "one_time",
        "amount": 149900,
        "currency": "INR",
        "payment_method": "upi",
        "error_code": "INSUFFICIENT_FUNDS",
        "error_description": "Payment failed due to insufficient funds",
        "failure_category": "unknown",
        "attempt_number": 1,
        "mandate_status": None,
        "timestamp": "2026-09-01T10:00:00Z",
    }
    event.update(overrides)
    return event


def test_a_valid_event_is_accepted():
    FailedTransactionEvent(**_event())


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": "e" * 129},
        {"event_id": ""},
        {"error_code": "X" * 65},
        {"error_description": "d" * 1025},
        {"amount": MAX_AMOUNT_PAISE + 1},
        {"attempt_number": 101},
        {"surprise": "field"},
    ],
    ids=["long-id", "empty-id", "long-code", "long-description",
         "huge-amount", "huge-attempt", "unknown-field"],
)
def test_out_of_bounds_events_are_refused(overrides):
    with pytest.raises(ValidationError):
        FailedTransactionEvent(**_event(**overrides))


@pytest.mark.parametrize("email", ["customer@example.com", "a.b+c@mail.co.in"])
def test_ordinary_emails_pass(email):
    RazorpayContext(email=email)


@pytest.mark.parametrize("email", ["not-an-email", "a@b", "a b@example.com", "x" * 250 + "@ex.com"])
def test_malformed_emails_are_refused(email):
    with pytest.raises(ValidationError):
        RazorpayContext(email=email)


@pytest.mark.parametrize("contact", ["+919999999999", "919999999999"])
def test_e164_numbers_pass(contact):
    RazorpayContext(contact=contact)


@pytest.mark.parametrize("contact", ["+91 99999 99999", "12345", "+0919999999999", "call me"])
def test_other_phone_text_is_refused(contact):
    with pytest.raises(ValidationError):
        RazorpayContext(contact=contact)


def test_the_gateway_context_refuses_unknown_fields():
    with pytest.raises(ValidationError):
        RazorpayContext(card_number="4111111111111111")


def test_the_api_answers_422_for_an_oversized_field():
    response = authed_client(app).post(
        "/api/dashboard/process", json=_event(error_description="d" * 5000)
    )
    assert response.status_code == 422


def test_a_declared_oversized_body_is_refused():
    response = authed_client(app).post(
        "/api/dashboard/process",
        content=b"x" * (MAX_BODY_BYTES + 1),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413


def test_a_streamed_oversized_body_is_refused():
    def chunks():
        for _ in range(MAX_BODY_BYTES // 1024 + 2):
            yield b"x" * 1024

    response = authed_client(app).post(
        "/api/dashboard/process",
        content=chunks(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413


def test_the_webhook_is_limited_too():
    response = TestClient(app).post(
        "/webhooks/razorpay", content=b"x" * (MAX_BODY_BYTES + 1)
    )
    assert response.status_code == 413
