"""Operator routes: the scheduler, reset, audit export."""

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

from app.api.common import _internal_error, _require_non_production
from app.services import Services, get_services

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/run-scheduled", dependencies=[Depends(require_operator)])
def run_scheduled(
    now: str | None = Query(
        default=None,
        description=(
            "ISO-8601 evaluation time. Lets a demo run a 24h cooldown "
            "without waiting. Defaults to the current time."
        ),
    ),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    """Execute every scheduled retry whose cooldown has elapsed."""
    if now is None:
        evaluated_at = datetime.now(timezone.utc)
    else:
        # Choosing the clock is choosing to skip every cooldown.
        _require_non_production("The 'now' override")
        try:
            evaluated_at = datetime.fromisoformat(now)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid 'now' timestamp: {now}"
            ) from exc
        if evaluated_at.tzinfo is None:
            evaluated_at = evaluated_at.replace(tzinfo=timezone.utc)

    try:
        report = run_due_jobs(services.state_store, services.worker_pipeline, now=evaluated_at)
    except Exception as exc:
        raise _internal_error("Scheduler run", exc) from exc

    payload = report.as_dict()
    payload["evaluated_at"] = evaluated_at.isoformat()
    return payload


@router.post("/reset", dependencies=[Depends(require_operator)])
def reset_state(services: Services = Depends(get_services)) -> dict[str, Any]:
    """Clear recovery state so a demo can re-run cleanly. Test-mode only.

    Deliberately does NOT delete audit records: the audit log is
    append-only, and that guarantee is the point of the system. Clearing
    idempotency, attempt history, and scheduled jobs is enough to make a
    fresh batch behave like a first run.
    """
    _require_non_production("Reset")
    try:
        services.state_store.clear()
    except Exception as exc:  # noqa: BLE001
        raise _internal_error("Reset", exc) from exc
    return {
        "cleared": True,
        "recovery_state_cleared": True,
        "audit_log_preserved": True,
        "note": "Audit history is append-only and is never deleted.",
    }


@router.get("/audit/export", dependencies=[Depends(require_operator)])
def export_audit_log(services: Services = Depends(get_services)):
    from fastapi.responses import PlainTextResponse

    try:
        csv_data = services.audit_logger.export_csv()
        return PlainTextResponse(content=csv_data, media_type="text/csv")
    except Exception as exc:
        logger.error("Audit log export failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not export audit database") from exc
