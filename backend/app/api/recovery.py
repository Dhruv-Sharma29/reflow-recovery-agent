"""Single-event recovery: /process and the golden path."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from app.dashboard_models import DashboardResponse, _pipeline_to_response

from app.config import settings

from app.models.payment_event import (
    FailedTransactionEvent,
    FailureCategory,
    PaymentMethod,
    TransactionType,
)

from app.auth import (
    require_operator_for_live_execution,
)
from app.ratelimit import (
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
        type=TransactionType.ONE_TIME,
        amount=settings.auto_recovery_amount_limit - 100,  # Below cap
        currency="INR",
        payment_method=PaymentMethod.UPI,
        error_code="BAD_REQUEST_ERROR",
        error_description="Your payment could not be completed due to insufficient balance. Please ensure you have sufficient funds and try again.",
        failure_category=FailureCategory.INSUFFICIENT_FUNDS,
        attempt_number=1,
        timestamp=datetime.now(timezone.utc),
    )
    
    try:
        # We always want the reasoner to run for the golden path to show the full output.
        result = services.pipeline.process(event)
    except Exception as exc:
        raise _internal_error("Golden path", exc) from exc
        
    return _pipeline_to_response(result, event)
