"""Logs carry a request id; counters are served to operators only."""

from __future__ import annotations

import json
import logging

from fastapi.testclient import TestClient

from app.main import app
from app.observability import JsonFormatter, metrics, request_id
from tests import TEST_API_KEY, TEST_OPERATOR_KEY
from tests.test_dashboard import _make_event_payload


def test_every_response_carries_a_request_id():
    response = TestClient(app).get("/health/live")
    assert len(response.headers["x-request-id"]) == 16


def test_a_callers_request_id_is_kept():
    response = TestClient(app).get("/health/live", headers={"X-Request-ID": "trace-abc"})
    assert response.headers["x-request-id"] == "trace-abc"


def test_log_lines_are_json_with_the_request_id():
    token = request_id.set("rid-123")
    try:
        record = logging.LogRecord("app.test", logging.INFO, __file__, 1, "hello %s", ("you",), None)
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id.reset(token)
    assert line["message"] == "hello you"
    assert line["request_id"] == "rid-123"
    assert line["level"] == "INFO"


def test_metrics_count_requests_and_outcomes_for_operators_only():
    client = TestClient(app)
    before = metrics.value("reflow_pipeline_outcomes_total", outcome="recovered") + \
        metrics.value("reflow_pipeline_outcomes_total", outcome="pending")
    client.post(
        "/api/dashboard/process",
        json=_make_event_payload(event_id="evt_obs_1", payment_id="pay_obs_1"),
        headers={"X-API-Key": TEST_OPERATOR_KEY},
    )
    after = metrics.value("reflow_pipeline_outcomes_total", outcome="recovered") + \
        metrics.value("reflow_pipeline_outcomes_total", outcome="pending")
    assert after == before + 1

    assert client.get("/api/dashboard/metrics", headers={"X-API-Key": TEST_API_KEY}).status_code == 403
    text = client.get("/api/dashboard/metrics", headers={"X-API-Key": TEST_OPERATOR_KEY}).text
    assert "# TYPE reflow_http_requests_total counter" in text
    assert 'route="/api/dashboard/process"' in text


def test_telemetry_is_aggregated_in_sql():
    """It used to load and re-parse every audit record on each request."""
    from app.services import get_services

    totals = get_services().audit_logger.telemetry_totals()
    body = TestClient(app).get(
        "/api/dashboard/telemetry", headers={"X-API-Key": TEST_API_KEY}
    ).json()
    assert body["total_processed"] == totals["total"]
    assert body["total_recovered"] == totals["recovered"]
