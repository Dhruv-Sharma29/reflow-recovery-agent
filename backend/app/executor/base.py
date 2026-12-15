"""Abstract base for recovery executors.

The executor abstraction enforces the contract between the policy engine
and the execution layer:

1. Only policy-authorized actions may be executed.
2. Execution never reinterprets the failure category or makes its own
   recovery decision.
3. Idempotency is enforced — the same payment/action is never executed
   twice.
4. The original payment event is never mutated.
5. Execution failures produce structured results, never exceptions that
   crash the pipeline.

Concrete implementations (e.g. ``MockExecutor``, a future Razorpay
adapter) implement ``_do_execute`` to perform the actual action.
"""

from __future__ import annotations

import abc
import hashlib
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from app.executor.result import ExecutionResult, ExecutionStatus
from app.models.payment_event import FailedTransactionEvent
from app.errors import reference
from app.persistence.store import RecoveryStateStore
from app.policy.engine import (
    INSTRUMENT_WINDOW_SECONDS,
    MAX_AUTOMATED_EXECUTIONS,
    MAX_CHARGES_PER_INSTRUMENT,
    MAX_MESSAGES_PER_CUSTOMER,
    MESSAGE_WINDOW_SECONDS,
)
from app.policy.result import (
    CHARGE_ACTIONS,
    CUSTOMER_ACTIONS,
    PolicyAction,
    PolicyDecision,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecOutcome:
    """What a concrete executor reports back to the base class.

    Subclasses may still return a plain ``(success, error)`` tuple; the
    base class adapts it, leaving the payment fields unset.
    """

    success: bool
    error: str | None = None
    payment_status: str | None = None
    amount_recovered: int | None = None
    # False only when a real gateway was actually contacted. Defaults to True
    # so an executor has to claim otherwise deliberately.
    simulated: bool = True
    # The gateway says this exact request was already made (for example a
    # reused reference id). Nothing new happened; the earlier attempt stands.
    duplicate: bool = False

    @classmethod
    def coerce(cls, raw: "ExecOutcome | tuple[bool, str | None]") -> "ExecOutcome":
        if isinstance(raw, cls):
            return raw
        assert isinstance(raw, tuple)
        return cls(success=raw[0], error=raw[1])


# Policy actions that should NEVER trigger automated execution.
_NON_EXECUTABLE_ACTIONS: frozenset[PolicyAction] = frozenset(
    {
        PolicyAction.ESCALATE,
        PolicyAction.NO_ACTION,
    }
)

# Policy actions that are valid for automated execution.
_EXECUTABLE_ACTIONS: frozenset[PolicyAction] = frozenset(
    {
        PolicyAction.SCHEDULED_RETRY,
        PolicyAction.IMMEDIATE_RETRY,
        PolicyAction.TRIGGER_REAUTHORIZATION,
        PolicyAction.SWITCH_PAYMENT_METHOD,
        PolicyAction.RESEND_AUTH_PROMPT,
        PolicyAction.SEND_PAYMENT_REMINDER,
        PolicyAction.SEND_CHECKOUT_LINK,
    }
)


def compute_idempotency_key(
    payment_event: FailedTransactionEvent,
    policy_decision: PolicyDecision,
) -> str:
    """Derive a deterministic idempotency key from the payment context.

    The key is a SHA-256 hex digest of event_id, razorpay_payment_id and
    action. It deliberately leaves out ``attempt_number``: that field is
    client input, and including it let a replay mint a fresh key by changing
    one number. A different event_id is a different event, so it gets its own
    key, but it still counts against the per-payment cap the ledger enforces
    in ``RecoveryStateStore.reserve_execution``.
    """
    raw = (
        f"{payment_event.event_id}"
        f"|{payment_event.razorpay_payment_id}"
        f"|{policy_decision.action.value}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_REFUSALS = {
    "cap": "Payment already has {cap} automated executions; no further automatic recovery",
    "cooldown": "The last attempt on this payment is inside the {cooldown}s cooldown",
    "instrument_cap": (
        "This card or token has reached its limit of charges in the rolling "
        "window; a person decides whether to charge it again"
    ),
    "message_cap": (
        "This customer was already contacted inside the rolling window; a "
        "person decides whether to contact them again"
    ),
}


def _rolling_scope(event: FailedTransactionEvent, action: PolicyAction) -> dict:
    """Who a rolling cap counts against: the instrument for a charge, the
    customer for a message. An unidentified customer is not grouped."""
    token = event.razorpay.token_id if event.razorpay else None
    customer = event.customer_id if event.customer_id != "unknown" else None
    return {
        "customer_id": customer,
        "instrument_id": token if action in CHARGE_ACTIONS else None,
        "contact": action in CUSTOMER_ACTIONS,
        "max_per_instrument": MAX_CHARGES_PER_INSTRUMENT,
        "instrument_window_seconds": INSTRUMENT_WINDOW_SECONDS,
        "max_messages": MAX_MESSAGES_PER_CUSTOMER,
        "message_window_seconds": MESSAGE_WINDOW_SECONDS,
    }


class RecoveryExecutor(abc.ABC):
    """Abstract recovery executor.

    Subclasses implement ``_do_execute`` to perform the concrete action
    (mock, sandbox, or real Razorpay API).  All policy-gate checks,
    idempotency tracking, and result construction are handled here.

    The executor NEVER:
    - Reinterprets the failure category.
    - Makes its own recovery decision.
    - Overrides or weakens the policy decision.
    - Bypasses amount limits.
    - Mutates the payment event.
    """

    def __init__(self, state_store: RecoveryStateStore | None = None) -> None:
        # Fast in-memory idempotency cache for the current process.
        self._executed_keys: dict[str, ExecutionResult] = {}
        # Keys claimed by this process, checked and set under one lock so two
        # threads can never both pass the idempotency guard.
        self._claimed_keys: set[str] = set()
        self._claim_lock = threading.Lock()
        # Optional durable store: persists idempotency + attempt history so a
        # retry is never re-executed even across a restart. When None the
        # executor behaves exactly as before (in-memory only).
        self._state_store = state_store

    @property
    def state_store(self) -> RecoveryStateStore | None:
        return self._state_store

    def execute(
        self,
        payment_event: FailedTransactionEvent,
        policy_decision: PolicyDecision,
    ) -> ExecutionResult:
        """Execute a recovery action if authorized by the policy engine.

        This is the main entry point.  It performs all safety checks
        before delegating to ``_do_execute``.

        Args:
            payment_event: The failed payment transaction event.
            policy_decision: The authoritative policy decision.

        Returns:
            A structured ``ExecutionResult`` — always safe to use.
            Never raises exceptions that would crash the pipeline.
        """
        now = datetime.now(timezone.utc)

        # --- Guard: malformed input ---
        if payment_event is None or policy_decision is None:
            return ExecutionResult(
                status=ExecutionStatus.INVALID,
                action_attempted="unknown",
                payment_id="unknown",
                event_id="unknown",
                executed=False,
                idempotency_key="",
                error="Payment event or policy decision is None",
                reason="Cannot execute with missing input",
                timestamp=now,
            )

        event_id = payment_event.event_id
        payment_id = payment_event.razorpay_payment_id
        action = policy_decision.action
        action_str = action.value

        # Compute idempotency key before any checks
        try:
            idem_key = compute_idempotency_key(payment_event, policy_decision)
        except Exception as exc:
            logger.warning("Failed to compute idempotency key: %s", exc)
            return ExecutionResult(
                status=ExecutionStatus.INVALID,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                idempotency_key="",
                error=reference("Idempotency key computation", exc),
                reason="Cannot execute without a valid idempotency key",
                timestamp=now,
            )

        # --- Guard: policy denied recovery ---
        if not policy_decision.automatic_recovery_allowed:
            return ExecutionResult(
                status=ExecutionStatus.REJECTED,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                idempotency_key=idem_key,
                error=None,
                reason=(
                    f"Policy denied automatic recovery: {policy_decision.reason}"
                ),
                timestamp=now,
            )

        # --- Guard: escalation / no-action are non-executable ---
        if action in _NON_EXECUTABLE_ACTIONS:
            return ExecutionResult(
                status=ExecutionStatus.REJECTED,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                idempotency_key=idem_key,
                error=None,
                reason=(
                    f"Action '{action_str}' is not executable by the "
                    "recovery executor; requires manual handling"
                ),
                timestamp=now,
            )

        # --- Guard: unrecognized action (fail closed) ---
        if action not in _EXECUTABLE_ACTIONS:
            return ExecutionResult(
                status=ExecutionStatus.INVALID,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                idempotency_key=idem_key,
                error=f"Unrecognized policy action: {action_str}",
                reason="Unknown action; failing closed for safety",
                timestamp=now,
            )

        def refused(status: ExecutionStatus, reason: str, *, error: str | None = None,
                    execution_id: str | None = None) -> ExecutionResult:
            return ExecutionResult(
                status=status,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                execution_id=execution_id,
                idempotency_key=idem_key,
                error=error,
                reason=reason,
                timestamp=now,
            )

        # --- Guard: idempotency (in-memory, this process) ---
        with self._claim_lock:
            already_claimed = idem_key in self._claimed_keys
            if not already_claimed:
                self._claimed_keys.add(idem_key)
        if already_claimed:
            prior = self._executed_keys.get(idem_key)
            prior_id = prior.execution_id if prior is not None else None
            return refused(
                ExecutionStatus.DUPLICATE,
                "Duplicate execution prevented; action was already "
                f"executed with execution_id={prior_id}"
                if prior is not None
                else "Duplicate execution prevented; the same action is in progress",
                execution_id=prior_id,
            )

        # --- Guard: durable reservation (cap, cooldown, idempotency) ---
        # Claimed in the ledger BEFORE executing, so neither a second thread,
        # a second process nor a restart can run the same key twice, and no
        # payment can pass the cap however its events are labelled.
        if self._state_store is not None:
            try:
                verdict = self._state_store.reserve_execution(
                    idempotency_key=idem_key,
                    payment_id=payment_id,
                    event_id=event_id,
                    action=action_str,
                    max_executions=(
                        None
                        if policy_decision.action == PolicyAction.SEND_PAYMENT_REMINDER
                        else MAX_AUTOMATED_EXECUTIONS
                    ),
                    min_gap_seconds=policy_decision.cooldown_min_seconds,
                    now=now,
                    **_rolling_scope(payment_event, policy_decision.action),
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Ledger reservation failed for %s: %s", event_id, exc)
                self._release(idem_key)
                return refused(
                    ExecutionStatus.FAILED,
                    "The execution ledger was unavailable, so nothing was executed",
                    error=reference("Ledger reservation", exc),
                )
            if verdict == "duplicate":
                prior_row = self._state_store.get_execution(idem_key) or {}
                return refused(
                    ExecutionStatus.DUPLICATE,
                    "Duplicate execution prevented (durable ledger); action "
                    f"was already recorded with execution_id={prior_row.get('execution_id')}",
                    execution_id=prior_row.get("execution_id"),
                )
            if verdict != "reserved":
                self._release(idem_key)
                result = refused(
                    ExecutionStatus.REJECTED,
                    _REFUSALS.get(verdict, verdict).format(
                        cap=MAX_AUTOMATED_EXECUTIONS,
                        cooldown=policy_decision.cooldown_min_seconds,
                    ),
                )
                # A cap means a person decides what happens next; a cooldown
                # only means "not yet".
                return result.model_copy(update={"needs_review": verdict != "cooldown"})

        # --- Execute via concrete implementation ---
        execution_id = str(uuid.uuid4())
        try:
            outcome = ExecOutcome.coerce(
                self._do_execute(
                    payment_event=payment_event,
                    policy_decision=policy_decision,
                    execution_id=execution_id,
                )
            )
            success, exec_error = outcome.success, outcome.error
        except Exception as exc:
            logger.warning(
                "Execution failed for %s/%s: %s",
                event_id,
                action_str,
                exc,
            )
            result = ExecutionResult(
                status=ExecutionStatus.FAILED,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                execution_id=execution_id,
                idempotency_key=idem_key,
                error=reference("Execution", exc),
                reason="The recovery action raised an unexpected error",
                payment_status="failed",
                amount_recovered=0,
                timestamp=now,
            )
            # Record even failed attempts to prevent re-execution
            self._executed_keys[idem_key] = result
            self._persist(result)
            return result

        if outcome.duplicate:
            result = ExecutionResult(
                status=ExecutionStatus.DUPLICATE,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                execution_id=execution_id,
                idempotency_key=idem_key,
                error=exec_error,
                reason="The gateway already holds this request; the earlier "
                "attempt stands and nothing new was executed",
                payment_status=outcome.payment_status,
                amount_recovered=0,
                simulated=outcome.simulated,
                timestamp=now,
            )
        elif success:
            result = ExecutionResult(
                status=ExecutionStatus.SUCCESS,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=True,
                execution_id=execution_id,
                idempotency_key=idem_key,
                error=None,
                reason=f"Successfully executed {action_str} for {payment_id}",
                payment_status=outcome.payment_status,
                amount_recovered=outcome.amount_recovered,
                simulated=outcome.simulated,
                timestamp=now,
            )
        else:
            result = ExecutionResult(
                status=ExecutionStatus.FAILED,
                action_attempted=action_str,
                payment_id=payment_id,
                event_id=event_id,
                executed=False,
                execution_id=execution_id,
                idempotency_key=idem_key,
                error=exec_error or "Execution returned failure",
                reason=f"Execution of {action_str} failed for {payment_id}",
                payment_status=outcome.payment_status or "failed",
                amount_recovered=outcome.amount_recovered or 0,
                simulated=outcome.simulated,
                timestamp=now,
            )

        # Record for idempotency (in-memory + durable)
        self._executed_keys[idem_key] = result
        self._persist(result)
        return result

    def _persist(self, result: ExecutionResult) -> None:
        """Best-effort durable record of an execution attempt.

        Writes the idempotency outcome and one attempt-history row. Never
        raises — a store failure must not crash the pipeline.
        """
        if self._state_store is None:
            return
        try:
            self._state_store.finish_execution(
                idempotency_key=result.idempotency_key,
                status=result.status.value,
                execution_id=result.execution_id,
                executed=result.executed,
            )
            self._state_store.record_attempt(
                payment_id=result.payment_id,
                event_id=result.event_id,
                action=result.action_attempted,
                status=result.status.value,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Durable execution record failed: %s", exc)

    def _release(self, idem_key: str) -> None:
        """Drop an in-memory claim for a key that was never executed."""
        with self._claim_lock:
            self._claimed_keys.discard(idem_key)

    @abc.abstractmethod
    def _do_execute(
        self,
        payment_event: FailedTransactionEvent,
        policy_decision: PolicyDecision,
        execution_id: str,
    ) -> "ExecOutcome | tuple[bool, str | None]":
        """Perform the concrete execution action.

        Subclasses implement this method.  The base class handles all
        policy-gate checks and idempotency before calling this.

        Args:
            payment_event: The failed payment (read-only).
            policy_decision: The authoritative policy decision.
            execution_id: Unique ID for this execution attempt.

        Returns:
            An ``ExecOutcome`` carrying success, error, and the simulated
            payment result. A plain ``(success, error)`` tuple is still
            accepted and leaves the payment fields unset.
        """
        ...
