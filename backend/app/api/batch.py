"""Synthetic batches and the metrics computed over them."""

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

from app.api.reports import revenue_at_risk
from app.services import make_worker_pipeline as _make_worker_pipeline

logger = logging.getLogger(__name__)


def _timing_summary(delays: list[int]) -> dict[str, Any]:
    """How fast the money came back, not just how much.

    Median is reported alongside the mean because a single 72h receivable
    reminder would otherwise dominate a batch of instant retries.
    """
    if not delays:
        return {"recovered_count": 0, "median_seconds": None, "max_seconds": None,
                "instant_count": 0}
    ordered = sorted(delays)
    mid = len(ordered) // 2
    median = (
        ordered[mid]
        if len(ordered) % 2
        else (ordered[mid - 1] + ordered[mid]) // 2
    )
    return {
        "recovered_count": len(ordered),
        "median_seconds": median,
        "max_seconds": ordered[-1],
        "instant_count": sum(1 for d in ordered if d == 0),
    }


def _fresh_batch(count: int, seed: int | None = None) -> list[FailedTransactionEvent]:
    """Generate ``count`` synthetic failed events with brand-new identifiers.

    Fresh ids on every run are what make the batch runner repeatable: runs
    accumulate in the audit log instead of colliding on idempotency. The
    seed is random by default so repeated demo runs produce different
    numbers; ``evaluate.py`` keeps its fixed seed for reproducibility.
    """
    pool_seed = seed if seed is not None else random.randrange(1_000_000)
    pool = generate_dataset(seed=pool_seed, total=100)

    events: list[FailedTransactionEvent] = []
    for i in range(count):
        template = pool[i % len(pool)]
        suffix = uuid.uuid4().hex[:12]
        events.append(
            template.model_copy(
                update={
                    "event_id": f"evt_batch_{suffix}",
                    "razorpay_payment_id": f"pay_batch_{suffix}",
                }
            )
        )
    return events





# What acting wrongly costs, in paise. A stated model, not measured data —
# the same standing as the capture rates in the executor, and labelled as such
# in the response so nobody mistakes it for an invoice.
#
# Counting only gross recoveries makes any agent look good, because retrying
# everything always recovers something. These are the prices of the attempts
# that should not have been made.
_COST_PER_ISSUER_ATTEMPT = 200          # Rs 2  — gateway and issuer processing
_COST_PER_CUSTOMER_FRICTION = 500       # Rs 5  — chasing someone wrongly
_COST_PER_DOUBLE_CHARGE_RISK = 2000     # Rs 20 — a dispute a human must handle


def _restraint_cost(naive: dict[str, int]) -> dict[str, Any]:
    """Price the attempts the policy declined to make.

    "85 attempts avoided" is a count nobody can weigh. The same restraint
    stated in rupees is comparable against the money recovered, which is the
    only way to argue that stopping was worth more than chasing.
    """
    issuer = naive["extra_attempts"] * _COST_PER_ISSUER_ATTEMPT
    # Retrying past the cap is where a customer gets charged twice, and a
    # dispute costs far more than the retry that caused it.
    double_charge = naive["attempts_past_retry_cap"] * _COST_PER_DOUBLE_CHARGE_RISK
    # A blind retry on a cause nobody understood still reaches the customer.
    friction = (
        naive["blind_retries_on_unknown_cause"] + naive["non_retryable_retried"]
    ) * _COST_PER_CUSTOMER_FRICTION
    return {
        "cost_avoided": issuer + double_charge + friction,
        "cost_breakdown": {
            "issuer_attempts": issuer,
            "double_charge_exposure": double_charge,
            "customer_friction": friction,
        },
        "cost_model": {
            "per_issuer_attempt": _COST_PER_ISSUER_ATTEMPT,
            "per_customer_friction": _COST_PER_CUSTOMER_FRICTION,
            "per_double_charge_risk": _COST_PER_DOUBLE_CHARGE_RISK,
            "stated_not_measured": True,
        },
    }


def _progress_record(
    index: int,
    total: int,
    event: FailedTransactionEvent,
    result: PipelineResult | None,
) -> dict[str, Any]:
    """One line of the live feed: what the agent decided about one payment.

    Deliberately small — the full batch summary still arrives at the end, and
    a progress frame that duplicated it would just be a slower response.
    """
    decision = result.policy_decision if result is not None else None
    classification = result.classification if result is not None else None
    execution = result.execution if result is not None else None
    outcome = (
        getattr(result.final_outcome, "value", None) if result is not None else None
    )
    return {
        "index": index,
        "total": total,
        "payment_id": event.razorpay_payment_id,
        "amount": event.amount,
        "category": getattr(getattr(classification, "category", None), "value", None),
        "action": getattr(getattr(decision, "action", None), "value", None),
        "allowed": bool(decision.automatic_recovery_allowed) if decision else False,
        "escalation_reason": getattr(
            getattr(decision, "escalation_reason", None), "value", None
        ),
        "recovered": bool(execution is not None and execution.executed),
        "outcome": outcome,
    }


def _execute_batch(
    count: int,
    seed: int | None,
    run_scheduler: bool,
    explain: bool,
    pipeline: RecoveryPipeline,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    *,
    state_store: RecoveryStateStore,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run one batch through the given pipeline and summarise it.

    ``on_event`` receives a small progress record as each case finishes, so a
    caller can stream the run. It fires from a worker thread.
    """
    started = datetime.now(timezone.utc)
    events = _fresh_batch(count, seed)

    attempted_amount = 0
    recoverable_amount = 0
    recovered_amount = 0
    reasoning_model_generated = 0
    reasoning_fallback = 0
    reasoning_customer_messages = 0
    reasoning_from_cache = 0
    reasoning_latencies: list[int] = []
    reasoning_prompt_version: str | None = None
    reasoning_schema_version: str | None = None
    recommendation_model_generated = 0
    recommendation_fallback = 0
    recommendation_risk_detected = 0
    recommendation_latencies: list[int] = []
    recommendation_prompt_version: str | None = None
    recommendation_statuses = {
        "accepted": 0,
        "constrained": 0,
        "rejected": 0,
        "unavailable": 0,
    }
    # Computed, never assumed: the reasoner copies policy_action_allowed
    # verbatim, so this must stay 0. A non-zero value would mean the safety
    # boundary had been breached, and is worth surfacing rather than hiding.
    reasoning_overrode_policy = 0
    # Times the advisor picked a different — but equally authorised —
    # action from the policy's permitted set. This is the AI's one
    # measurable effect on behaviour.
    model_chose_action = 0
    # A real contact attempt, not a synonym for "an action executed".
    outreach_attempted = 0
    outreach_delivered = 0
    # Delay per recovered payment, in seconds. Inline actions land now; a
    # deferred retry lands after its cooldown.
    recovery_delays: list[int] = []
    # What a naive "retry everything" agent would have done with the cases
    # this one refused. Derived from the policy's own refusal reason, so it
    # is a restatement of real decisions rather than a guess.
    naive = {
        "extra_attempts": 0,
        "amount_chased_past_cap": 0,
        "attempts_past_retry_cap": 0,
        "blind_retries_on_unknown_cause": 0,
        "non_retryable_retried": 0,
    }
    # Why the advisor did or did not influence this run. Without these the
    # only available explanation is "no choices were made", which blames the
    # model for what is usually a lack of opportunity.
    advisor = {
        "events_with_alternatives": 0,
        "model_answers": 0,
        "proposed_change": 0,
        "blocked_by_confidence": 0,
        "applied": 0,
    }
    audit_ids: list[str] = []
    outcomes: dict[str, int] = {}
    funnel = {"raw": 0, "needed_signal": 0, "contacted": 0, "confirmed_recovered": 0}
    by_category: dict[str, dict[str, Any]] = {}

    # Recovery actions breakdown — executor-level, distinct from the funnel.
    ra_retries_attempted = 0
    ra_payments_recovered = 0
    ra_payments_pending = 0
    ra_payments_escalated = 0
    ra_execution_failed = 0

    # Process events in parallel via the pipeline's thread pool
    progress_index = itertools.count(1)

    def _report(
        event: FailedTransactionEvent, result: PipelineResult | None
    ) -> None:
        """Emit one case's outcome the moment the pipeline finishes with it."""
        if on_event is None:
            return
        on_event(_progress_record(next(progress_index), len(events), event, result))

    results = pipeline.process_batch(
        events,
        max_workers=5,
        on_result=_report if on_event else None,
        should_stop=should_stop,
    )

    for event, result in zip(events, results):
        if result is None:
            # Exception was logged by process_batch
            continue

        decision = result.policy_decision
        if decision is not None:
            permitted = decision.permitted_actions or []
            # The ceiling on what any advisor could change. One permitted
            # action means there was nothing to decide.
            if len(permitted) > 1:
                advisor["events_with_alternatives"] += 1
            rec = result.recommendation
            if rec is not None and rec.success:
                advisor["model_answers"] += 1
            if result.action_source == "model":
                advisor["applied"] += 1
            elif (
                rec is not None
                and rec.suggested_action is not None
                and rec.suggested_action in permitted
                and rec.suggested_action != decision.action
                and decision.automatic_recovery_allowed
            ):
                # action_source is "policy", so decision.action is still the
                # default: the advisor wanted a change and did not get it.
                advisor["proposed_change"] += 1
                if rec.confidence < settings.model_action_choice_min_confidence:
                    advisor["blocked_by_confidence"] += 1

        if decision is not None and not decision.automatic_recovery_allowed:
            # Naive would have retried this anyway.
            naive["extra_attempts"] += 1
            reason = getattr(decision.escalation_reason, "value", None)
            amount_here = event.amount or 0
            if reason == "amount_exceeds_limit":
                naive["amount_chased_past_cap"] += amount_here
            elif reason in ("retry_limit_exhausted", "global_attempt_cap"):
                naive["attempts_past_retry_cap"] += 1
            elif reason == "unknown_failure":
                naive["blind_retries_on_unknown_cause"] += 1
            elif reason == "non_retryable_failure":
                naive["non_retryable_retried"] += 1

        if result.outreach is not None and result.outreach.attempted:
            outreach_attempted += 1
            if result.outreach.delivered:
                outreach_delivered += 1

        if getattr(result, "action_source", "policy") == "model":
            model_chose_action += 1

        attempted_amount += event.amount or 0
        # What policy actually authorised chasing. Recovered/recoverable
        # measures the agent; recovered/attempted is dominated by the cases
        # it correctly refused to touch.
        if (
            result.policy_decision is not None
            and result.policy_decision.automatic_recovery_allowed
        ):
            recoverable_amount += event.amount or 0
        outcome = result.final_outcome.value
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if result.audit_write is not None and result.audit_write.record is not None:
            audit_ids.append(result.audit_write.record.audit_id)

        if result.recommendation is not None:
            recommendation = result.recommendation
            if recommendation.is_fallback:
                recommendation_fallback += 1
            else:
                recommendation_model_generated += 1
            if recommendation.revenue_at_risk:
                recommendation_risk_detected += 1
            if recommendation.latency_ms is not None:
                recommendation_latencies.append(recommendation.latency_ms)
            if recommendation.prompt_version and recommendation_prompt_version is None:
                recommendation_prompt_version = recommendation.prompt_version
            status = (
                result.policy_decision.recommendation_status.value
                if result.policy_decision is not None
                else "unavailable"
            )
            recommendation_statuses[status] = recommendation_statuses.get(status, 0) + 1

        if result.reasoning is not None:
            if result.reasoning.is_fallback:
                reasoning_fallback += 1
            else:
                reasoning_model_generated += 1
                if result.reasoning.from_cache:
                    reasoning_from_cache += 1
            if result.reasoning.latency_ms is not None:
                reasoning_latencies.append(result.reasoning.latency_ms)
            if result.reasoning.prompt_version and reasoning_prompt_version is None:
                reasoning_prompt_version = result.reasoning.prompt_version
            if result.reasoning.schema_version and reasoning_schema_version is None:
                reasoning_schema_version = result.reasoning.schema_version
            if result.reasoning.customer_message:
                reasoning_customer_messages += 1
            if (
                result.policy_decision is not None
                and result.reasoning.policy_action_allowed
                != result.policy_decision.automatic_recovery_allowed
            ):
                reasoning_overrode_policy += 1

        execution = result.execution
        got = (
            execution.amount_recovered
            if execution is not None and isinstance(execution.amount_recovered, int)
            else 0
        )
        recovered_amount += got
        if got > 0 and execution is not None:
            recovery_delays.append(
                int(getattr(execution, "recovery_delay_seconds", 0) or 0)
            )

        # Recovery actions counters — derived from outcome + execution.
        if execution is not None and execution.executed:
            ra_retries_attempted += 1
        if outcome == "recovered":
            ra_payments_recovered += 1
        elif outcome == "pending":
            ra_payments_pending += 1
        elif outcome == "escalated":
            ra_payments_escalated += 1
        elif outcome == "execution_failed":
            ra_execution_failed += 1

        category = (
            result.classification.category.value
            if result.classification is not None
            else "unknown"
        )
        bucket = by_category.setdefault(
            category,
            {"count": 0, "recovered_count": 0, "attempted_amount": 0,
             "recovered_amount": 0, "recovery_rate_amount": 0.0},
        )
        bucket["count"] += 1
        bucket["attempted_amount"] += event.amount or 0
        bucket["recovered_amount"] += got
        if got > 0:
            bucket["recovered_count"] += 1

        stages = classify_funnel_stage(
            automatic_recovery_allowed=bool(
                result.policy_decision is not None
                and result.policy_decision.automatic_recovery_allowed
            ),
            escalated=outcome == "escalated",
            executed=bool(execution is not None and execution.executed is True),
            recovered_amount=got,
        )
        for stage, hit in stages.items():
            funnel[stage] += int(hit)

    # Deferred retries only move money once the worker runs them.
    scheduler_summary: dict[str, Any] | None = None
    if run_scheduler:
        # Far enough ahead that every cooldown in this batch has elapsed.
        horizon = datetime.now(timezone.utc) + timedelta(days=365)
        # Only the store this run owns, which is always an isolated one:
        # sweeping the shared queue would fire real pending retries and book
        # them as this batch's recovery.
        report = run_due_jobs(
            state_store,
            _make_worker_pipeline(state_store, live_llm=explain),
            now=horizon,
        )
        scheduler_summary = report.as_dict()
        recovered_amount += report.amount_recovered
        recovery_delays.extend(report.delays_seconds)
        funnel["contacted"] += (
            report.recovered + report.failed + report.awaiting_capture
        )
        funnel["confirmed_recovered"] += report.recovered
        # Attribute deferred recoveries to the scenario they came from, or
        # the per-scenario card would contradict the batch total.
        for cat, amount in report.amount_by_category.items():
            bucket = by_category.setdefault(
                cat,
                {"count": 0, "recovered_count": 0, "attempted_amount": 0,
                 "recovered_amount": 0, "recovery_rate_amount": 0.0},
            )
            bucket["recovered_amount"] += amount
        for cat, hits in report.count_by_category.items():
            by_category[cat]["recovered_count"] += hits
        if report.recovered:
            outcomes["recovered"] = outcomes.get("recovered", 0) + report.recovered
            outcomes["pending"] = max(
                0, outcomes.get("pending", 0) - report.recovered
            )
        # Reconcile recovery_actions with every deferred retry that ran, not
        # only when one of them recovered money.
        ra_retries_attempted += (
            report.recovered + report.failed + report.awaiting_capture
        )
        ra_payments_recovered += report.recovered
        ra_payments_pending = max(0, ra_payments_pending - report.recovered)
        ra_execution_failed += report.failed

    for bucket in by_category.values():
        if bucket["attempted_amount"] > 0:
            bucket["recovery_rate_amount"] = (
                bucket["recovered_amount"] / bucket["attempted_amount"]
            )

    processed = sum(outcomes.values())
    return {
        "transactions_processed": processed,
        "total_attempted_amount": attempted_amount,
        "total_recoverable_amount": recoverable_amount,
        "total_recovered_amount": recovered_amount,
        "recovery_rate_by_amount": (
            recovered_amount / attempted_amount if attempted_amount else 0.0
        ),
        "recovery_rate_of_recoverable": (
            recovered_amount / recoverable_amount if recoverable_amount else 0.0
        ),
        "recovery_rate_by_count": (
            funnel["confirmed_recovered"] / processed if processed else 0.0
        ),
        "outcomes": outcomes,
        "funnel": funnel,
        "by_scenario": [
            {"scenario": name, **values} for name, values in sorted(by_category.items())
        ],
        "timing": _timing_summary(recovery_delays),
        "advisor": advisor,
        "restraint": {
            **naive,
            **_restraint_cost(naive),
            "note": (
                "What a retry-everything agent would have done with the cases "
                "this one refused. Each extra attempt is a real issuer hit and "
                "a chance to charge a customer twice."
            ),
        },
        "outreach": {
            "attempted": outreach_attempted,
            "delivered": outreach_delivered,
            "simulated": True,
        },
        "audit_ids": audit_ids,
        "reasoning": {
            "mode": "model" if explain else "skipped",
            "consultations": reasoning_model_generated + reasoning_fallback,
            "model_generated": reasoning_model_generated,
            "fallback": reasoning_fallback,
            "from_cache": reasoning_from_cache,
            "customer_messages": reasoning_customer_messages,
            "overrode_policy": reasoning_overrode_policy,
            "chose_action": model_chose_action,
            "model": settings.nim_model,
            "prompt_version": reasoning_prompt_version,
            "schema_version": reasoning_schema_version,
            "average_latency_ms": (sum(reasoning_latencies) / len(reasoning_latencies)) if reasoning_latencies else 0.0,
        },
        "recommendation": {
            "mode": "model" if explain else "skipped",
            "consultations": recommendation_model_generated + recommendation_fallback,
            "model_generated": recommendation_model_generated,
            "fallback": recommendation_fallback,
            "risk_detected": recommendation_risk_detected,
            "accepted": recommendation_statuses["accepted"],
            "constrained": recommendation_statuses["constrained"],
            "rejected": recommendation_statuses["rejected"],
            "unavailable": recommendation_statuses["unavailable"],
            "model": settings.nim_model,
            "prompt_version": recommendation_prompt_version,
            "average_latency_ms": (
                sum(recommendation_latencies) / len(recommendation_latencies)
                if recommendation_latencies
                else 0.0
            ),
        },
        "recovery_actions": {
            "retries_attempted": ra_retries_attempted,
            "payments_recovered": ra_payments_recovered,
            "payments_pending": ra_payments_pending,
            "payments_escalated": ra_payments_escalated,
            "execution_failed": ra_execution_failed,
        },
        "scheduler": scheduler_summary,
        "simulated": True,
        "duration_seconds": (
            datetime.now(timezone.utc) - started
        ).total_seconds(),
    }
