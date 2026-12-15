"""Routes get their stores and pipelines by injection, so a test can swap
them without monkeypatching module globals."""

from __future__ import annotations

from app.main import app
from app.services import build_services, get_services
from tests import authed_client
from tests.test_dashboard import _make_event_payload


def test_routes_use_the_injected_services():
    mine = build_services("sqlite:///:memory:")
    app.dependency_overrides[get_services] = lambda: mine
    try:
        response = authed_client(app).post(
            "/api/dashboard/process",
            json=_make_event_payload(event_id="evt_di_1", payment_id="pay_di_1"),
        )
        assert response.status_code == 200
        assert [r.event_id for r in mine.audit_logger.list_records(limit=None)] == ["evt_di_1"]
    finally:
        app.dependency_overrides.clear()
    assert not [
        r for r in get_services().audit_logger.list_records(limit=None)
        if r.event_id == "evt_di_1"
    ]


def test_every_dashboard_route_is_still_served():
    paths = set(app.openapi()["paths"])
    for path in ("/api/dashboard/process", "/api/dashboard/run-scheduled",
                 "/api/dashboard/run-batch", "/api/dashboard/run-batch/stream",
                 "/api/dashboard/run-ab", "/api/dashboard/reset",
                 "/api/dashboard/audit", "/api/dashboard/audit/verify",
                 "/api/dashboard/audit/export", "/api/dashboard/telemetry",
                 "/api/dashboard/risk", "/api/dashboard/learned",
                 "/api/dashboard/provider", "/api/dashboard/razorpay-check",
                 "/api/dashboard/scheduled", "/api/dashboard/golden-path",
                 "/webhooks/razorpay"):
        assert path in paths, path
