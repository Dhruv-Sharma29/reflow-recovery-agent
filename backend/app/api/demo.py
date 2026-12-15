"""Demo runs: batches, the streamed batch, and the A/B."""

from __future__ import annotations

import itertools
import json
import logging
import queue
import random
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import AsyncIterator, Callable, Iterator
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

from app.api.batch import _execute_batch
from app.api.common import _internal_error
from app.services import Services, get_services, arm_pipeline as _arm_pipeline, isolated_store as _isolated_store

logger = logging.getLogger(__name__)

router = APIRouter()

# The streamed batch and the plain one accept the same sizes, so a count the
# UI allows never silently falls back to the blocking call.
MAX_BATCH = 500
# A comment frame this often keeps proxies from closing a quiet stream.
HEARTBEAT_SECONDS = 15


@router.post("/run-batch", dependencies=[Depends(batch_limit)])
def run_batch(
    count: int = Query(default=25, ge=1, le=MAX_BATCH, description="Events to process"),
    run_scheduler: bool = Query(
        default=True,
        description="Run deferred retries to completion before measuring",
    ),
    seed: int | None = Query(
        default=None, description="Fix the generator seed for a reproducible batch"
    ),
    explain: bool = Query(
        default=False,
        description=(
            "Call the live model for every event. Off by default: reasoning "
            "is advisory and cannot change any outcome, so a batch would pay "
            "one LLM round trip per event for text nobody reads."
        ),
    ),
) -> dict[str, Any]:
    """Process a fresh batch of synthetic failures and measure money recovered.

    Repeatable by design: every call generates new event ids, so runs
    accumulate rather than deduplicating against earlier ones.
    """
    acquire_batch_slot()
    store = _isolated_store()
    try:
        return _execute_batch(
            count,
            seed,
            run_scheduler,
            explain,
            _arm_pipeline(store, live_llm=explain),
            state_store=store,
        )
    finally:
        store.close()
        release_batch_slot()


# A sentinel that cannot collide with a progress record, so the SSE drain loop
# can tell "batch finished" from "no case ready yet".
_STREAM_DONE = object()


@router.post("/run-batch/stream", dependencies=[Depends(batch_limit)])
def run_batch_stream(
    request: Request,
    count: int = Query(10, ge=1, le=MAX_BATCH),
    seed: int | None = Query(None),
    run_scheduler: bool = Query(True),
    explain: bool = Query(False),
) -> StreamingResponse:
    """Stream a batch as server-sent events, one frame per case.

    Same work and same summary as ``/run-batch`` — the difference is when the
    caller learns about it. With ``explain=true`` each case costs an LLM round
    trip, so a batch that would otherwise be a long silence becomes a feed
    that fills in as the agent works through it.
    """
    acquire_batch_slot()
    frames: queue.Queue[Any] = queue.Queue()
    stop = threading.Event()
    try:
        store = _isolated_store()
        pipeline = _arm_pipeline(store, live_llm=explain)
    except Exception:
        release_batch_slot()
        raise

    def _run() -> None:
        try:
            summary = _execute_batch(
                count, seed, run_scheduler, explain, pipeline,
                on_event=frames.put, state_store=store, should_stop=stop.is_set,
            )
            frames.put(("summary", summary))
        except Exception as exc:  # noqa: BLE001
            frames.put(("error", {"message": _internal_error("Streaming batch", exc).detail}))
        finally:
            store.close()
            release_batch_slot()
            # Always released, so a failed batch closes the stream rather than
            # leaving the client waiting on a connection that will never speak.
            frames.put(_STREAM_DONE)

    worker = threading.Thread(target=_run, name="run-batch-stream", daemon=True)
    worker.start()

    async def _frames() -> AsyncIterator[str]:
        try:
            yield _sse("start", {"count": count, "seed": seed, "explain": explain})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    frame = await run_in_threadpool(
                        frames.get, True, HEARTBEAT_SECONDS
                    )
                except queue.Empty:
                    yield ": keep-alive\n\n"
                    continue
                if frame is _STREAM_DONE:
                    break
                if isinstance(frame, tuple):
                    name, payload = frame
                    yield _sse(name, payload)
                else:
                    yield _sse("case", frame)
        finally:
            # The client left or the run ended: either way the worker skips
            # every event it has not started, instead of running unwatched.
            stop.set()

    return StreamingResponse(
        _frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Proxies that buffer would defeat the entire point of streaming.
            "X-Accel-Buffering": "no",
        },
    )


def _sse(event: str, data: Any) -> str:
    """Encode one server-sent event frame."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"

@router.post("/run-ab", dependencies=[Depends(batch_limit)])
def run_ab(
    count: int = Query(default=25, ge=1, le=200, description="Events per arm"),
    seed: int = Query(default=42, description="Same seed for both arms"),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    """Measure what the advisor's action choice is actually worth.

    Runs the same seeded batch twice — once with the advisor allowed to pick
    among the policy's permitted actions, once forced to the policy default.
    Both arms use live reasoning; the only difference between them is who
    chose the action.
    """
    # Each arm gets its own throwaway state. An A/B is only a comparison if
    # the arms are independent: sharing the live store let whichever ran first
    # sweep every deferred retry pending from earlier batches and book the
    # money as its own, which produced differences the advisor never caused —
    # including recovery rates above 100%.
    acquire_batch_slot()
    control_store = _isolated_store()
    treatment_store = _isolated_store()
    # Freeze the evidence before either arm runs: both write to the shared
    # audit log, and an arm must not learn from the other arm's results.
    evidence = services.audit_logger.outcome_stats(min_observations=1)
    try:
        # The arms are independent: each has its own state store and the
        # only experimental variable remains action choice. Running them in
        # parallel matters when live NIM is configured — otherwise the
        # second arm waits for a full batch of model calls and can make a
        # perfectly valid comparison look like a client timeout.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ab-arm") as executor:
            control_future = executor.submit(
                _execute_batch,
                count,
                seed,
                True,
                True,
                _arm_pipeline(
                    control_store, allow_model_action_choice=False, evidence=evidence
                ),
                state_store=control_store,
            )
            treatment_future = executor.submit(
                _execute_batch,
                count,
                seed,
                True,
                True,
                _arm_pipeline(
                    treatment_store, allow_model_action_choice=True, evidence=evidence
                ),
                state_store=treatment_store,
            )
            control = control_future.result()
            treatment = treatment_future.result()
    finally:
        control_store.close()
        treatment_store.close()
        release_batch_slot()

    def _median(arm: dict[str, Any]) -> int | None:
        return arm["timing"]["median_seconds"]

    choices = treatment["reasoning"].get("chose_action", 0)
    return {
        "count_per_arm": count,
        "seed": seed,
        "control": {
            "label": "policy default action",
            "recovered_amount": control["total_recovered_amount"],
            "recovery_rate_of_recoverable": control["recovery_rate_of_recoverable"],
            "median_seconds_to_recovery": _median(control),
        },
        "treatment": {
            "label": "advisor chose among permitted actions",
            "recovered_amount": treatment["total_recovered_amount"],
            "recovery_rate_of_recoverable": treatment["recovery_rate_of_recoverable"],
            "median_seconds_to_recovery": _median(treatment),
            "actions_chosen_by_model": choices,
        },
        "delta": {
            "recovered_amount": treatment["total_recovered_amount"]
            - control["total_recovered_amount"],
            "recovery_rate_of_recoverable": treatment["recovery_rate_of_recoverable"]
            - control["recovery_rate_of_recoverable"],
            "median_seconds_to_recovery": (
                None
                if _median(control) is None or _median(treatment) is None
                else _median(treatment) - _median(control)
            ),
        },
        # Conclusive means the comparison could actually run, not that the
        # advisor changed something. A model that answered, had real choices
        # available, and agreed with policy every time has produced a finding
        # — reporting that as "inconclusive" throws the finding away.
        "conclusive": bool(choices)
        or bool(
            treatment["advisor"]["model_answers"]
            and treatment["advisor"]["events_with_alternatives"]
        ),
        "advisor": treatment["advisor"],
        "note": _ab_note(choices, count, treatment["advisor"]),
    }


def _ab_note(choices: int, count: int, advisor: dict[str, Any]) -> str:
    """Explain the result, and when there is none, explain why.

    "The advisor made no action choices" is true but useless: it reads as a
    missing API key when the usual cause is that policy authorised exactly one
    action, leaving nothing to choose. Each branch below names the actual
    constraint so the reader knows what to change.
    """
    opportunities = advisor["events_with_alternatives"]

    if choices:
        return (
            f"The advisor changed the action on {choices} of {count} events "
            f"({opportunities} offered more than one permitted action)."
        )

    if opportunities == 0:
        return (
            f"Policy authorised exactly one action for all {count} events, so "
            "there was nothing for the advisor to choose. This is a property "
            "of the batch, not a missing model — a comparison needs causes "
            "with alternatives, such as bank declines or network errors."
        )

    if advisor["model_answers"] == 0:
        return (
            f"{opportunities} of {count} events offered a real choice, but no "
            "live model answers were available, so both arms used the policy "
            "default. Set NIM_API_KEY to compare."
        )

    if advisor["blocked_by_confidence"]:
        return (
            f"The advisor proposed a change on {advisor['proposed_change']} "
            f"events but {advisor['blocked_by_confidence']} fell below the "
            "confidence threshold, so policy's default stood. Lower "
            "MODEL_ACTION_CHOICE_MIN_CONFIDENCE to admit them."
        )

    return (
        f"The advisor answered on {advisor['model_answers']} events and agreed "
        f"with policy every time, across {opportunities} that offered a real "
        "choice. Agreement is a result, not a failure."
    )

