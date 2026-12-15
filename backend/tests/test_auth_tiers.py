"""The public demo key cannot reach operator routes, and busy routes are limited."""

import pytest
from fastapi.testclient import TestClient

from app import ratelimit
from app.config import settings
from app.main import app
from tests import TEST_API_KEY, authed_client, demo_client

OPERATOR_ROUTES = [
    ("post", "/api/dashboard/reset"),
    ("post", "/api/dashboard/run-scheduled"),
    ("get", "/api/dashboard/audit/export"),
]


@pytest.mark.parametrize("method,path", OPERATOR_ROUTES)
def test_the_public_key_cannot_reach_operator_routes(method, path):
    assert getattr(demo_client(app), method)(path).status_code == 403


@pytest.mark.parametrize("method,path", OPERATOR_ROUTES)
def test_the_operator_key_can(method, path):
    assert getattr(authed_client(app), method)(path).status_code == 200


def test_the_public_key_still_reads_the_dashboard():
    assert demo_client(app).get("/api/dashboard/telemetry").status_code == 200


def test_operator_routes_are_off_without_an_operator_key(monkeypatch):
    monkeypatch.setattr(settings, "operator_api_key", "")
    monkeypatch.setattr(settings, "environment", "test")
    assert demo_client(app).post("/api/dashboard/reset").status_code == 503


def test_development_lets_the_demo_key_stand_in(monkeypatch):
    monkeypatch.setattr(settings, "operator_api_key", "")
    monkeypatch.setattr(settings, "environment", "development")
    assert demo_client(app).get("/api/dashboard/audit/export").status_code == 200


def _event() -> dict:
    return {
        "event_id": "evt_tier_1",
        "razorpay_payment_id": "pay_tier_1",
        "merchant_id": "m",
        "customer_id": "c",
        "type": "one_time",
        "amount": 1000,
        "currency": "INR",
        "payment_method": "card",
        "error_code": "GATEWAY_ERROR",
        "error_description": "Network timeout",
        "failure_category": "unknown",
        "attempt_number": 1,
        "timestamp": "2026-09-01T10:00:00Z",
    }


def test_live_process_needs_the_operator(monkeypatch):
    """With a live gateway, one event may name any saved mandate."""
    monkeypatch.setattr(settings, "executor_mode", "razorpay_test")
    assert demo_client(app).post("/api/dashboard/process", json=_event()).status_code == 403


def test_mock_process_is_a_demo_route():
    assert demo_client(app).post("/api/dashboard/process", json=_event()).status_code == 200


@pytest.fixture
def limits_on(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    ratelimit.single_event_limit.reset()
    ratelimit.batch_limit.reset()
    yield
    ratelimit.single_event_limit.reset()
    ratelimit.batch_limit.reset()


def test_batches_are_rate_limited(limits_on):
    client = demo_client(app)
    codes = [
        client.post("/api/dashboard/run-batch?count=1&run_scheduler=false").status_code
        for _ in range(ratelimit.batch_limit.limit + 1)
    ]
    assert codes[:-1] == [200] * ratelimit.batch_limit.limit
    assert codes[-1] == 429


def test_unauthenticated_calls_do_not_spend_the_budget(limits_on):
    for _ in range(ratelimit.batch_limit.limit + 1):
        assert TestClient(app).post("/api/dashboard/run-batch").status_code == 401
    assert demo_client(app).post(
        "/api/dashboard/run-batch?count=1&run_scheduler=false"
    ).status_code == 200


def test_a_full_house_of_batches_is_refused():
    for _ in range(ratelimit.MAX_CONCURRENT_BATCHES):
        ratelimit.acquire_batch_slot()
    try:
        response = demo_client(app).post("/api/dashboard/run-batch?count=1")
        assert response.status_code == 429
    finally:
        for _ in range(ratelimit.MAX_CONCURRENT_BATCHES):
            ratelimit.release_batch_slot()
    assert demo_client(app).post(
        "/api/dashboard/run-batch?count=1&run_scheduler=false"
    ).status_code == 200


def test_the_demo_key_is_not_the_operator_key():
    assert TEST_API_KEY != settings.operator_api_key.get_secret_value()
