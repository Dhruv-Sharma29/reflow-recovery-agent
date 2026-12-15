"""Helpers shared by the dashboard routes."""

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


logger = logging.getLogger(__name__)


def _internal_error(what: str, exc: Exception) -> HTTPException:
    """Log the exception under a reference and tell the client only the reference.

    Exception text can carry SQL, file paths, upstream responses or payload
    fragments, none of which belong in a response body.
    """
    return HTTPException(status_code=500, detail=reference(what, exc))


def _require_non_production(what: str) -> None:
    """Demo controls that skip cooldowns or erase the ledger. Never in production."""
    if settings.environment == "production":
        raise HTTPException(status_code=403, detail=f"{what} is disabled in production")

