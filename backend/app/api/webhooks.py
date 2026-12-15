"""The Razorpay webhook, authenticated by signature only."""

from __future__ import annotations

import itertools
import json
import logging
import queue
import random
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from app.dashboard_models import DashboardResponse, AuditLogResponse, _pipeline_to_response

from app.config import settings
from app.errors import reference

from app.audit.result import AuditOutcome, AuditRecord
from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.escalation.result import (
    EscalationResult,
    EscalationSeverity,
    EscalationStatus,
    EscalationTrigger,
)
from app.executor.mock import MockExecutor
from app.models.payment_event import FailedTransactionEvent
from app.evaluation.harness import classify_funnel_stage
from app.ingestion.generator import generate_dataset
from app.outreach import SimulatedOutreachDispatcher
from app.persistence.store import RecoveryStateStore
from app.scheduler import run_due_jobs
from app.pipeline.engine import RecoveryPipeline
from app.razorpay.health import check_credentials
from app.razorpay.webhook import (
    NeedsPerson,
    WebhookRejected,
    parse_failed_payment,
    subscription_event,
    verify_signature,
)
from app.recommendation.engine import RecoveryRecommender
from app.pipeline.result import PipelineResult
from app.policy.engine import RecoveryPolicyEngine
from app.reasoning.engine import RecoveryReasoner

from app.auth import (
    get_api_key,
    require_operator,
    require_operator_for_live_execution,
)
from app.ratelimit import (
    acquire_batch_slot,
    batch_limit,
    release_batch_slot,
    single_event_limit,
)

from app.api.common import _internal_error
from app.services import Services, get_services

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])




# What each subscription event means for Reflow. Razorpay retries a failed
# subscription charge itself (T+1..T+3), so only a halt hands the case over.
_SUBSCRIPTION_REASONS = {
    "subscription.pending": "Razorpay is retrying the charge; no action",
    "subscription.activated": "subscription active again; nothing to recover",
    "subscription.charged": "subscription charged; nothing to recover",
}


async def _handle_subscription_event(
    services: Services,
    event_name: str,
    entity: dict[str, Any],
    delivery_id: str | None,
) -> dict[str, Any]:
    if event_name != "subscription.halted":
        reason = _SUBSCRIPTION_REASONS.get(event_name, "no action warranted")
        return {"accepted": True, "processed": False, "reason": reason}

    subscription_id = str(entity["id"])[:128]
    response = await _escalate_to_person(
        services,
        subscription_id,
        f"evt_sub_halted_{subscription_id}",
        "Razorpay exhausted its retries and halted the subscription; it will "
        "not charge again until the customer changes payment method",
        "Contact the customer about changing payment method. Razorpay has "
        "already emailed them a link; invoices raised meanwhile are not "
        "charged automatically.",
        delivery_id,
    )
    if response.get("processed"):
        response.update(
            subscription_id=subscription_id,
            reason="subscription halted; escalated for a person to recover",
        )
    return response


async def _escalate_to_person(
    services: Services,
    payment_id: str,
    event_id: str,
    reason: str,
    next_step: str,
    delivery_id: str | None,
) -> dict[str, Any]:
    """Acknowledge a notification and put it in the audit log for a person."""
    if delivery_id and not await run_in_threadpool(
        services.state_store.claim_delivery, delivery_id
    ):
        return {"accepted": True, "processed": False, "reason": "duplicate delivery"}
    escalation = EscalationResult(
        status=EscalationStatus.OPEN,
        reason=reason,
        payment_id=payment_id,
        event_id=event_id,
        severity=EscalationSeverity.MEDIUM,
        recommended_next_step=next_step,
        trigger=EscalationTrigger.MANUAL_REVIEW,
        escalation_id=f"esc_{event_id}"[:128],
    )
    written = await run_in_threadpool(services.audit_logger.record, None, escalation=escalation)
    if not written.recorded:
        if delivery_id:
            await run_in_threadpool(services.state_store.release_delivery, delivery_id)
        raise _internal_error("Recording an escalation", RuntimeError(written.error))
    return {"accepted": True, "processed": True, "reason": f"escalated: {reason}"}


@router.post("/razorpay")
async def razorpay_webhook(request: Request, services: Services = Depends(get_services)) -> dict[str, Any]:
    """Ingest a live ``payment.failed`` notification.

    The signature covers the raw bytes, so the body is verified before it is
    parsed. A payload this system should not act on — a different event, or a
    payment that has already settled — is acknowledged rather than rejected,
    because Razorpay retries anything that is not a 2xx and there is nothing
    to retry here.
    """
    raw = await request.body()
    try:
        verify_signature(raw, request.headers.get("X-Razorpay-Signature"))
        subscription = subscription_event(raw)
        event = None if subscription else parse_failed_payment(raw)
    except NeedsPerson as case:
        return await _escalate_to_person(
            services,
            case.payment_id,
            f"evt_manual_{case.payment_id}"[:128],
            case.reason,
            "Handle this payment by hand; Reflow does not act on it.",
            request.headers.get("X-Razorpay-Event-Id"),
        )
    except WebhookRejected as exc:
        # 400, never 500: the payload is the problem, and a 5xx would make
        # Razorpay redeliver a request that can never succeed.
        logger.warning("Webhook rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if subscription is not None:
        return await _handle_subscription_event(
            services,
            *subscription, request.headers.get("X-Razorpay-Event-Id")
        )

    if event is None:
        return {"accepted": True, "processed": False, "reason": "no action warranted"}

    # Razorpay redelivers until it sees a 2xx and names each event in this
    # header. A repeat is acknowledged without re-running the pipeline, so it
    # cannot re-audit or re-message the customer. Money is safe either way:
    # the executor's ledger already refuses a second run of the same event.
    delivery_id = request.headers.get("X-Razorpay-Event-Id")
    if delivery_id and not await run_in_threadpool(
        services.state_store.claim_delivery, delivery_id
    ):
        return {"accepted": True, "processed": False, "reason": "duplicate delivery"}

    try:
        # The pipeline blocks (DB, LLM). Off the event loop, so one slow
        # delivery cannot stall every other request past Razorpay's 5s timeout.
        # ponytail: still inline; persist-then-worker when deliveries queue up.
        result = await run_in_threadpool(services.pipeline.process, event)
    except Exception as exc:
        if delivery_id:
            # Let Razorpay's retry through: this delivery was never handled.
            await run_in_threadpool(services.state_store.release_delivery, delivery_id)
        raise _internal_error("Webhook processing", exc) from exc

    return {
        "accepted": True,
        "processed": True,
        "payment_id": event.razorpay_payment_id,
        "action": getattr(
            getattr(result.policy_decision, "action", None), "value", None
        ),
        "automatic_recovery_allowed": bool(
            result.policy_decision is not None
            and result.policy_decision.automatic_recovery_allowed
        ),
        "audit_id": getattr(result.audit_write, "audit_id", None),
    }

