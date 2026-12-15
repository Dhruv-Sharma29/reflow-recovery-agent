"""Read-only views: audit, risk, learned rates, telemetry, provider."""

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

from app.services import Services, get_services

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/razorpay-check")
def razorpay_check() -> dict[str, Any]:
    """Would a real recovery call reach Razorpay right now?

    Makes one authenticated, read-only request that creates nothing. Answers
    the question that bad credentials, no network, and a correctly-refused
    missing mandate would otherwise all answer the same way.

    Never returns the secret — only whether one is set, and a masked key id.
    """
    return check_credentials()


@router.get("/learned")
def learned_outcomes(
    min_observations: int = Query(
        3,
        ge=1,
        description=(
            "Withhold a rate until it rests on at least this many attempts. "
            "One observation is noise, not a lesson."
        ),
    ),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    """What the agent has measured about its own recovery actions.

    Aggregated from the append-only audit log, so these are outcomes the
    system actually produced — not a hardcoded table. The same figures are
    fed to the advisor, which is what lets it choose an action on evidence.

    Empty on a fresh database: the agent has not done anything to learn from
    yet, and saying so is more honest than showing a made-up prior.
    """
    rows = services.audit_logger.outcome_stats(min_observations=min_observations)
    return {
        "min_observations": min_observations,
        "rows": rows,
        "learned": bool(rows),
        "note": (
            "Measured from this system's own audit log, not configured. "
            "Run more batches to sharpen it."
        ),
    }


@router.get("/provider")
def provider_status() -> dict[str, Any]:
    """Which reasoning provider is configured.

    Never returns the API key itself — only whether one is present, so the
    UI can say "the agent is on" without having to process an event first.
    """
    key = settings.nim_api_key.get_secret_value()
    return {
        "provider": "nvidia-nim",
        "model": settings.nim_model,
        "base_url": settings.nim_base_url,
        "configured": bool(key.strip()),
        # Lets the UI hide Reset rather than show a button that 403s.
        "demo_controls": settings.environment != "production",
    }


@router.get("/risk")
def revenue_at_risk(
    limit: int = Query(default=5, ge=1, le=50, description="Rows per breakdown"),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    """Revenue-at-risk rollups derived from the audit log.

    Read-only aggregation over records the pipeline already wrote — no
    reprocessing, no new decisions. "At risk" is the value of failed
    payments; "recovered" is what the executor actually captured.
    """
    records = services.audit_logger.list_records()

    by_merchant: dict[str, dict[str, int]] = {}
    by_customer: dict[str, dict[str, int]] = {}
    subscription = {"count": 0, "at_risk_amount": 0, "mandate_issues": 0}
    total_at_risk = 0
    total_recovered = 0

    for r in records:
        amount = r.amount or 0
        recovered = r.amount_recovered or 0
        total_at_risk += amount
        total_recovered += recovered

        if r.merchant_id:
            m = by_merchant.setdefault(
                r.merchant_id,
                {"failures": 0, "at_risk_amount": 0, "recovered_amount": 0},
            )
            m["failures"] += 1
            m["at_risk_amount"] += amount
            m["recovered_amount"] += recovered

        if r.customer_ref:
            c = by_customer.setdefault(
                r.customer_ref, {"failures": 0, "at_risk_amount": 0}
            )
            c["failures"] += 1
            c["at_risk_amount"] += amount

        if r.transaction_type == "subscription":
            subscription["count"] += 1
            subscription["at_risk_amount"] += amount
            # An expired or paused mandate cannot be retried into success:
            # it needs the customer to re-authorize.
            if r.mandate_status in ("expired", "paused"):
                subscription["mandate_issues"] += 1

    merchants = sorted(
        (
            {"merchant_id": k, **v, "outstanding_amount": v["at_risk_amount"] - v["recovered_amount"]}
            for k, v in by_merchant.items()
        ),
        key=lambda m: m["outstanding_amount"],
        reverse=True,
    )[:limit]

    # Only customers who failed more than once are "repeat" failures.
    repeats = sorted(
        (
            {"customer_ref": k, **v}
            for k, v in by_customer.items()
            if v["failures"] > 1
        ),
        key=lambda c: (c["failures"], c["at_risk_amount"]),
        reverse=True,
    )[:limit]

    return {
        "total_at_risk_amount": total_at_risk,
        "total_recovered_amount": total_recovered,
        "outstanding_amount": total_at_risk - total_recovered,
        "records_considered": len(records),
        "by_merchant": merchants,
        "repeat_customers": repeats,
        "subscription_failures": subscription,
    }


@router.get("/scheduled")
def list_scheduled(
    status: str | None = Query(
        default=None, description=(
            "Filter by job status "
            "(pending/running/done/awaiting_capture/escalated/stuck/failed)"
        )
    ),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    """Read-only view of scheduled retry jobs."""
    jobs = services.state_store.list_jobs(status=status)
    # event_json is the full stored payload; omit it from the listing.
    trimmed = [{k: v for k, v in job.items() if k != "event_json"} for job in jobs]
    return {"jobs": trimmed, "count": len(trimmed)}


@router.get("/audit", response_model=AuditLogResponse)
def get_audit_log(
    limit: int | None = Query(
        default=None, ge=1, le=500,
        description="Max records to return; omit to return all",
    ),
    offset: int = Query(default=0, ge=0, description="Records to skip (pagination)"),
    outcome: str | None = Query(
        default=None, description="Filter by final_outcome (e.g. 'recovered')"
    ),
    services: Services = Depends(get_services),
) -> AuditLogResponse:
    """Return audit records. Read-only.

    Supports pagination (``limit``/``offset``) and an optional
    ``final_outcome`` filter. Omitting ``limit`` returns all matching records
    for backward compatibility. ``count`` is the size of the returned page;
    ``total`` is the full matching count.
    """
    try:
        records = services.audit_logger.list_records(limit=limit, offset=offset, outcome=outcome)
        total = services.audit_logger.count_records(outcome=outcome)
    except Exception as exc:
        logger.error("Audit log retrieval failed: %s", exc)
        raise HTTPException(
            status_code=500, detail="Could not read from audit database"
        ) from exc

    return AuditLogResponse(records=records, count=len(records), total=total)


@router.get("/audit/verify")
def verify_audit_log(services: Services = Depends(get_services)) -> dict[str, Any]:
    """Recompute the audit hash chain now and say whether it still holds."""
    return services.audit_logger.verify_chain()


@router.get("/telemetry")
def get_telemetry(services: Services = Depends(get_services)) -> dict[str, Any]:
    """Expose operational metrics for the recovery agent."""
    try:
        records = services.audit_logger.list_records(limit=None)

        total_records = len(records)
        recovered_count = sum(1 for r in records if r.final_outcome == AuditOutcome.RECOVERED)
        recovery_rate = (recovered_count / total_records) if total_records > 0 else 0.0

        reasoned = [r for r in records if r.reasoning_is_fallback is not None]
        fallback_count = sum(1 for r in reasoned if r.reasoning_is_fallback)
        fallback_rate = (fallback_count / len(reasoned)) if reasoned else 0.0

        latencies = [
            r.recommendation_latency_ms
            for r in records
            if r.recommendation_latency_ms is not None
        ]
        avg_latency = (sum(latencies) / len(latencies)) if latencies else 0.0

        cache = getattr(services.pipeline.reasoner, 'cache', None)
        cache_hits = cache.hits if cache else 0
        cache_misses = cache.misses if cache else 0
        total_cache = cache_hits + cache_misses
        cache_hit_rate = (cache_hits / total_cache) if total_cache > 0 else 0.0

        return {
            "recovery_rate": round(recovery_rate, 4),
            "fallback_rate": round(fallback_rate, 4),
            "cache_hit_rate": round(cache_hit_rate, 4),
            "average_latency_ms": round(avg_latency, 2),
            "total_processed": total_records,
            "total_recovered": recovered_count,
        }
    except Exception as exc:
        logger.error("Telemetry computation failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not compute telemetry") from exc
