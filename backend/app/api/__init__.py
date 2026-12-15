"""HTTP routes, split by concern. Each module gets its services by injection.

    recovery  /process, /golden-path
    admin     /run-scheduled, /reset, /audit/export (operator key)
    demo      /run-batch, /run-batch/stream, /run-ab
    reports   /audit, /audit/verify, /telemetry, /risk, /learned, /provider,
              /razorpay-check, /scheduled
    webhooks  /webhooks/razorpay (signature, never the dashboard key)
"""

from fastapi import APIRouter, Depends

from app.api import admin, demo, recovery, reports, webhooks
from app.auth import get_api_key

dashboard_router = APIRouter(
    prefix="/api/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(get_api_key)],
)
for module in (recovery, admin, demo, reports):
    dashboard_router.include_router(module.router)

# Razorpay cannot send X-API-Key: the HMAC signature is this router's only
# authentication, so it must never carry the dashboard dependency.
webhook_router = webhooks.router

__all__ = ["dashboard_router", "webhook_router"]
