"""Scheduler worker: run recovery actions whose cooldown has elapsed.

The worker does NOT make policy decisions. For each due job it replays the
deterministic pipeline over the stored event, so classification and policy
are re-derived exactly as they were, and the executor's idempotency ledger
guarantees a job can never move money twice.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.models.payment_event import FailedTransactionEvent, FailureCategory
from app.policy.engine import (
    REAUTH_RESPONSE_WINDOW_SECONDS,
    RECEIVABLE_LADDER_DAYS,
    next_receivable_rung,
)
from app.policy.result import PolicyAction

logger = logging.getLogger(__name__)

# A job still "running" after this long lost its worker (crash or restart).
STUCK_AFTER = timedelta(hours=1)


@dataclass
class SchedulerRunReport:
    """What one worker pass did."""

    ran: int = 0
    recovered: int = 0
    failed: int = 0
    # The action went through but no money has moved yet: a payment link the
    # customer has not paid, or a mandate debit the bank has not confirmed.
    awaiting_capture: int = 0
    # Handed to a person: the job's follow-up was an escalation, not an action.
    escalated: int = 0
    # Left "running" by a worker that died; now "stuck" for a person to check.
    stuck: int = 0
    amount_recovered: int = 0
    job_ids: list[str] = field(default_factory=list)
    # Recovered amount and count per failure category, so a caller can
    # attribute deferred recoveries back to the scenario they came from.
    # Seconds each recovered job waited between being scheduled and running.
    # A deferred retry recovers real money, just later — that lag is the
    # cost of the cooldown and is worth reporting.
    delays_seconds: list[int] = field(default_factory=list)
    amount_by_category: dict[str, int] = field(default_factory=dict)
    count_by_category: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "recovered": self.recovered,
            "failed": self.failed,
            "awaiting_capture": self.awaiting_capture,
            "escalated": self.escalated,
            "stuck": self.stuck,
            "amount_recovered": self.amount_recovered,
            "job_ids": list(self.job_ids),
            "delays_seconds": list(self.delays_seconds),
            "amount_by_category": dict(self.amount_by_category),
            "count_by_category": dict(self.count_by_category),
        }


def schedule_next_rung(store, event: FailedTransactionEvent, now: datetime) -> str:
    """After a receivables reminder runs, queue the next one on the ladder.

    Rungs already in the past are skipped, so a late start never sends a burst.
    After the last rung the follow-up is a hand-off: policy escalates any
    reminder past the ladder, which puts the invoice in front of a person.
    """
    following = next_receivable_rung(event, after=now)
    rung, at = following or (len(RECEIVABLE_LADDER_DAYS) + 1, now)
    return _follow_up(store, event, rung, at, PolicyAction.SEND_PAYMENT_REMINDER)


def schedule_reauth_check(store, event: FailedTransactionEvent, now: datetime) -> str:
    """After a re-authorisation request, look again in 72 hours.

    The implementation plan: "no response in 72h → escalate". The follow-up
    is the next attempt, which policy refuses (one re-authorisation only) and
    escalates, putting the customer in front of a person.
    """
    return _follow_up(
        store,
        event,
        event.attempt_number + 1,
        now + timedelta(seconds=REAUTH_RESPONSE_WINDOW_SECONDS),
        PolicyAction.TRIGGER_REAUTHORIZATION,
    )


def _follow_up(store, event, attempt: int, at: datetime, action: PolicyAction) -> str:
    root = re.sub(r"_r\d+$", "", event.event_id)[:120]
    follow_up = event.model_copy(
        update={"attempt_number": attempt, "event_id": f"{root}_r{attempt}"}
    )
    return store.schedule_job(
        payment_id=event.razorpay_payment_id,
        event_id=follow_up.event_id,
        action=action.value,
        next_eligible_at=at,
        event_json=follow_up.model_dump_json(),
    )


def schedule_follow_ups(store, result, event: FailedTransactionEvent, now: datetime) -> None:
    """Queue whatever must happen after an action that just ran."""
    decision = getattr(result, "policy_decision", None)
    execution = getattr(result, "execution", None)
    if decision is None or execution is None or not getattr(execution, "executed", False):
        return
    if decision.failure_category == FailureCategory.OVERDUE_RECEIVABLE:
        schedule_next_rung(store, event, now)
    elif decision.action == PolicyAction.TRIGGER_REAUTHORIZATION:
        schedule_reauth_check(store, event, now)


def run_due_jobs(store, pipeline, now: datetime | None = None) -> SchedulerRunReport:
    """Execute every scheduled job whose cooldown has elapsed.

    Args:
        store: A ``RecoveryStateStore`` holding the scheduled jobs.
        pipeline: A ``RecoveryPipeline`` used to replay each event. It must
            NOT carry the same state store, or the job would simply be
            rescheduled instead of executed.
        now: Evaluation time; defaults to UTC now. Passing it lets the demo
            run a 24h cooldown without waiting.

    Returns:
        A ``SchedulerRunReport`` summarising the pass.
    """
    evaluated_at = now or datetime.now(timezone.utc)
    report = SchedulerRunReport()

    # ponytail: a fixed hour; no job legitimately runs that long here.
    stuck = store.mark_stuck_jobs(datetime.now(timezone.utc) - STUCK_AFTER)
    if stuck:
        logger.error("Scheduler: %d job(s) left running by a dead worker: %s", len(stuck), stuck)
    report.stuck = len(stuck)

    for job in store.due_jobs(evaluated_at):
        job_id = job["job_id"]
        if not store.claim_job(job_id):
            # Another worker got there first.
            continue
        try:
            event = FailedTransactionEvent(**json.loads(job["event_json"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Scheduler: unreadable job %s: %s", job_id, exc)
            store.mark_job(job_id, "failed")
            report.ran += 1
            report.failed += 1
            report.job_ids.append(job_id)
            continue

        try:
            result = pipeline.process(event)
        except Exception as exc:  # noqa: BLE001
            logger.error("Scheduler: pipeline raised for %s: %s", job_id, exc)
            store.mark_job(job_id, "failed")
            report.ran += 1
            report.failed += 1
            report.job_ids.append(job_id)
            continue

        schedule_follow_ups(store, result, event, evaluated_at)

        execution = result.execution
        recovered = 0
        if execution is not None and isinstance(execution.amount_recovered, int):
            recovered = execution.amount_recovered

        category = (
            result.classification.category.value
            if result.classification is not None
            else "unknown"
        )

        report.ran += 1
        report.job_ids.append(job_id)
        if recovered > 0:
            report.recovered += 1
            report.amount_recovered += recovered
            try:
                waited = int(
                    (
                        datetime.fromisoformat(job["next_eligible_at"])
                        - datetime.fromisoformat(job["created_at"])
                    ).total_seconds()
                )
                report.delays_seconds.append(max(0, waited))
            except Exception:  # noqa: BLE001
                # A malformed timestamp must not lose the recovery itself.
                report.delays_seconds.append(0)
            report.amount_by_category[category] = (
                report.amount_by_category.get(category, 0) + recovered
            )
            report.count_by_category[category] = (
                report.count_by_category.get(category, 0) + 1
            )
            store.mark_job(job_id, "done")
        elif execution is not None and execution.status == "success":
            report.awaiting_capture += 1
            store.mark_job(job_id, "awaiting_capture")
        elif execution is None and getattr(
            getattr(result, "escalation", None), "status", None
        ) == "open":
            report.escalated += 1
            store.mark_job(job_id, "escalated")
        else:
            report.failed += 1
            store.mark_job(job_id, "failed")

    return report


def start_background_worker(store, pipeline, interval_seconds: float):
    """Run due jobs every ``interval_seconds`` on a daemon thread.

    Returns a function that stops the loop. Safe beside manual runs, because
    each job is claimed atomically before it executes.
    """
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval_seconds):
            try:
                report = run_due_jobs(store, pipeline)
                if report.ran:
                    logger.info("Scheduler: ran %d due jobs", report.ran)
            except Exception as exc:  # noqa: BLE001
                logger.error("Scheduler pass failed: %s", exc)

    thread = threading.Thread(target=_loop, name="scheduler", daemon=True)
    thread.start()

    def _stop() -> None:
        stop.set()
        thread.join(timeout=5)

    return _stop
