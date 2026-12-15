"""Single-event recovery: /process and the golden path."""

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

router = APIRouter()


@router.post(
    "/process",
    response_model=DashboardResponse,
    dependencies=[
        Depends(require_operator_for_live_execution),
        Depends(single_event_limit),
    ],
)
def process_payment(event: FailedTransactionEvent, services: Services = Depends(get_services)) -> DashboardResponse:
    """Run a payment event through the recovery pipeline.

    The pipeline makes all decisions. This endpoint only projects
    the result for display.
    """
    try:
        result = services.pipeline.process(event)
    except Exception as exc:
        raise _internal_error("Pipeline processing", exc) from exc

    return _pipeline_to_response(result, event)


@router.post("/golden-path", dependencies=[Depends(single_event_limit)])
def run_golden_path(services: Services = Depends(get_services)) -> DashboardResponse:
    """Run a fixed synthetic event through the full pipeline.
    
    This exercises classification -> policy -> reasoner -> executor -> audit log
    with a guaranteed "insufficient funds" failure and an amount below the 
    auto-recovery cap, so the policy engine will allow execution.
    """
    event = FailedTransactionEvent(
        event_id=str(uuid.uuid4()),
        razorpay_payment_id=f"pay_golden_{uuid.uuid4().hex[:8]}",
        merchant_id="merchant_demo",
        customer_id="cust_demo",
        type="one_time",
        amount=settings.auto_recovery_amount_limit - 100,  # Below cap
        currency="INR",
        payment_method="upi",
        error_code="BAD_REQUEST_ERROR",
        error_description="Your payment could not be completed due to insufficient balance. Please ensure you have sufficient funds and try again.",
        failure_category="insufficient_funds",
        attempt_number=1,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    
    try:
        # We always want the reasoner to run for the golden path to show the full output.
        result = services.pipeline.process(event)
    except Exception as exc:
        raise _internal_error("Golden path", exc) from exc
        
    return _pipeline_to_response(result, event)
