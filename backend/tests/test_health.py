"""Liveness says the process answers; readiness says it can do its job."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

client = TestClient(app)


def test_liveness_is_unconditional():
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health").status_code == 200


def test_ready_when_databases_answer():
    body = client.get("/health/ready").json()
    assert body["status"] == "ready"
    assert all(body["checks"].values())


def test_not_ready_when_a_database_is_broken(monkeypatch):
    from app.services import get_services

    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(get_services().state_store, "ping", broken)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["state_db"] is False


def test_not_ready_in_production_without_secrets(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "razorpay_webhook_secret", "")
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["config"] is False


def test_cors_allows_only_what_the_frontend_sends():
    response = client.options(
        "/api/dashboard/telemetry",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "DELETE",
        },
    )
    assert "DELETE" not in response.headers.get("access-control-allow-methods", "")
    assert response.headers.get("access-control-allow-credentials") != "true"


def test_pytest_does_not_ship_in_the_image():
    from pathlib import Path

    runtime = (Path(__file__).parents[1] / "requirements.txt").read_text()
    assert "pytest" not in runtime
    assert all("==" in line for line in runtime.splitlines() if line and not line.startswith("#"))
