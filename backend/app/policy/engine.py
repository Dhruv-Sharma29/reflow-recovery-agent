"""Deterministic recovery policy engine.

The policy engine is the sole authority for recovery decisions.
It receives a payment event and a classification result, and returns
a structured policy decision.

It does NOT:
- execute the action
- call Razorpay
- call NIM / Nemotron
- mutate the payment event
- use randomness

Decision Policy Table (Section 4.3 of the implementation plan):

| Root Cause              | Action                        | Limit           | Escalation               |
|-------------------------|-------------------------------|-----------------|---------------------------|
| Insufficient funds      | Retry after 24h               | max 2 retries   | 3rd failure → escalate    |
| Expired/paused mandate  | Trigger re-authorization      | 1 attempt       | no response → escalate    |
| Bank/gateway timeout    | Immediate retry once          | 1 retry         | fails again → escalate    |
| Card declined           | Switch payment method         | 1 switch        | no alt → escalate         |
| Auth/OTP failure        | Resend auth prompt            | 1 resend        | fails again → escalate    |
| Unknown                 | No auto action                | 0               | always escalate           |

Global stopping rules:
- Hard cap: no more than 3 total automated attempts per transaction, ever.
- Amount cap: auto-recovery disabled above configured ₹ threshold.
- Every escalation and stop is logged with a reason string.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.config import settings
from app.classifier.result import ClassificationResult
from app.models.payment_event import (
    FailedTransactionEvent,
    FailureCategory,
    MandateStatus,
    PaymentMethod,
    TransactionType,
)
from app.policy.result import (
    CHARGE_ACTIONS,
    CUSTOMER_ACTIONS,
    EscalationReason,
    PolicyAction,
    PolicyDecision,
    RecommendationStatus,
)

if TYPE_CHECKING:  # annotations only; importing it at runtime closed a cycle
    from app.recommendation.result import RecoveryRecommendation

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Global hard cap. ``attempt`` is the number of the recovery attempt about to
# happen, counted by the server (see RecoveryPipeline); an attempt numbered
# GLOBAL_MAX_ATTEMPTS or higher escalates. So a payment gets at most
# MAX_AUTOMATED_EXECUTIONS automated executions, and the executor enforces
# that same number atomically in the ledger.
GLOBAL_MAX_ATTEMPTS = 3
MAX_AUTOMATED_EXECUTIONS = GLOBAL_MAX_ATTEMPTS - 1

# Default amount limit if none provided (from config: 500000 paise = ₹5,000)
DEFAULT_AMOUNT_LIMIT = 500000


# ---------------------------------------------------------------------------
# Per-category policy rules
# ---------------------------------------------------------------------------


# How far the advisor may move a retry from the category default. A cooldown
# exists because retrying too soon fails — halving it is the most impatience
# the rule tolerates, and tripling it the most delay, beyond which a customer
# has moved on. Stated once here rather than per category so the bound is one
# rule to audit instead of seven.
_COOLDOWN_MIN_FACTOR = 0.5
_COOLDOWN_MAX_FACTOR = 3.0

# RBI, Digital Payments – E-mandate Framework, 2026 (21 April 2026), clause
# 6(a): the issuer must notify the customer "at least 24 hours prior to the
# actual charge / debit" on a card, PPI or UPI mandate, and the customer may
# opt out of that debit. So no charge of a saved mandate can land sooner, and
# neither policy nor the advisor may schedule one sooner.
MANDATE_PRE_DEBIT_NOTICE_SECONDS = 86_400

# Same framework, clause 8(a): recurring transactions "may be authorised
# without AFA up to ₹15,000/- per transaction" (₹1,00,000 for insurance, mutual
# funds and credit-card bills, which Reflow does not single out). NPCI's UPI
# circular, clause 14.13, applies the same threshold to AutoPay. Above it the
# customer must authenticate, so no automatic recovery may run there.
AFA_FREE_RECURRING_LIMIT_PAISE = 1_500_000

# Rolling caps across payments, so a customer with several failed invoices is
# not charged or messaged once per invoice. No regulation sets these numbers:
# they are product values (the report's suggestions, chosen 2026-12-15).
# Past either cap the action is refused and escalated to a person.
MAX_CHARGES_PER_INSTRUMENT = 4
INSTRUMENT_WINDOW_SECONDS = 30 * 86_400
MAX_MESSAGES_PER_CUSTOMER = 1
MESSAGE_WINDOW_SECONDS = 86_400


# NPCI, UPI Consolidated Circular NPCI/UPI/CC/01 v1.0 (18 September 2026):
# clause 12.8 row 5 has UPI AutoPay executions "initiated in non-peak hours",
# at most 1 attempt and 3 retries per mandate sequence number; its definitions
# put peak hours "currently observed between 10:00 hours to 13:00 hours and
# from 17:00 hours to 21:30 hours". IST has no daylight saving, so a fixed
# offset is exact.
IST = timezone(timedelta(hours=5, minutes=30))
UPI_PEAK_WINDOWS = ((time(10, 0), time(13, 0)), (time(17, 0), time(21, 30)))


def next_upi_autopay_slot(at: datetime) -> datetime:
    """``at``, or the end of the UPI peak window it falls in."""
    local = at.astimezone(IST)
    for start, end in UPI_PEAK_WINDOWS:
        if start <= local.time() < end:
            moved = local.replace(
                hour=end.hour, minute=end.minute, second=0, microsecond=0
            )
            return moved.astimezone(at.tzinfo or timezone.utc)
    return at


def is_upi_mandate_charge(
    event: FailedTransactionEvent, action: PolicyAction
) -> bool:
    return (
        action in CHARGE_ACTIONS
        and event.payment_method == PaymentMethod.UPI
        and _is_mandate_debit(event)
    )


# Receivables ladder, in days from the due date: before it, on it, then a week,
# a fortnight and a month after. A person takes over after the last rung.
# Product values (vendor dunning guidance cited in the report, chosen
# 2026-12-15), not regulation.
RECEIVABLE_LADDER_DAYS = (-3, 0, 7, 15, 30)

# The implementation plan's rule for an expired or paused mandate: one
# re-authorisation request, and "no response in 72h → escalate".
REAUTH_RESPONSE_WINDOW_SECONDS = 72 * 3600


def receivable_rung_at(event: FailedTransactionEvent, rung: int) -> datetime | None:
    """When reminder ``rung`` (1-based) is due, or None past the last rung."""
    if not 1 <= rung <= len(RECEIVABLE_LADDER_DAYS):
        return None
    anchor = event.due_date or event.timestamp
    return anchor + timedelta(days=RECEIVABLE_LADDER_DAYS[rung - 1])


def next_receivable_rung(
    event: FailedTransactionEvent, after: datetime
) -> tuple[int, datetime] | None:
    """The next rung after ``event``'s still in the future, skipping missed ones.

    None once the ladder is used up, which is when a person takes over.
    """
    for rung in range(event.attempt_number + 1, len(RECEIVABLE_LADDER_DAYS) + 1):
        at = receivable_rung_at(event, rung)
        if at is not None and at > after:
            return rung, at
    return None


def _is_mandate_debit(event: FailedTransactionEvent) -> bool:
    """Would an unattended charge here debit a saved mandate or token?"""
    return (
        event.type == TransactionType.SUBSCRIPTION
        or event.mandate_status is not None
        or bool(event.razorpay and event.razorpay.token_id)
    )


@dataclass(frozen=True)
class _CategoryPolicy:
    """Policy definition for a single failure category."""

    category: FailureCategory
    action: PolicyAction
    max_retries: int
    rule_id: str
    reason_template: str
    # How long to wait before the authorized action may run. 0 means run now.
    cooldown_seconds: int = 0
    # Equally-authorised alternatives for the same cause. The advisor may
    # choose among these; it can never widen the set.
    alternatives: tuple[PolicyAction, ...] = ()


_CATEGORY_POLICIES: dict[FailureCategory, _CategoryPolicy] = {
    FailureCategory.INSUFFICIENT_FUNDS: _CategoryPolicy(
        category=FailureCategory.INSUFFICIENT_FUNDS,
        action=PolicyAction.SCHEDULED_RETRY,
        max_retries=2,
        cooldown_seconds=86_400,
        rule_id="policy.insufficient_funds.retry_24h",
        reason_template=(
            "Insufficient funds: retry after 24h cooldown permitted "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.EXPIRED_CARD: _CategoryPolicy(
        category=FailureCategory.EXPIRED_CARD,
        action=PolicyAction.TRIGGER_REAUTHORIZATION,
        max_retries=1,
        rule_id="policy.expired_card.reauthorize",
        reason_template=(
            "Expired card/mandate: trigger re-authorization request "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.NETWORK_ERROR: _CategoryPolicy(
        category=FailureCategory.NETWORK_ERROR,
        action=PolicyAction.IMMEDIATE_RETRY,
        max_retries=1,
        rule_id="policy.network_error.immediate_retry",
        alternatives=(PolicyAction.SCHEDULED_RETRY,),
        reason_template=(
            "Network/gateway error: immediate retry once "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.BANK_DECLINE: _CategoryPolicy(
        category=FailureCategory.BANK_DECLINE,
        action=PolicyAction.SWITCH_PAYMENT_METHOD,
        max_retries=1,
        rule_id="policy.bank_decline.switch_method",
        # No retry of the same instrument: a decline is not known to be soft.
        reason_template=(
            "Card declined by issuer: switch to alternate payment method "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.AUTHENTICATION_FAILURE: _CategoryPolicy(
        category=FailureCategory.AUTHENTICATION_FAILURE,
        action=PolicyAction.RESEND_AUTH_PROMPT,
        max_retries=1,
        rule_id="policy.auth_failure.resend_prompt",
        reason_template=(
            "Authentication/OTP failure: resend authentication prompt "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.CHECKOUT_ABANDONED: _CategoryPolicy(
        category=FailureCategory.CHECKOUT_ABANDONED,
        action=PolicyAction.SEND_CHECKOUT_LINK,
        # Nothing was declined, so there is nothing to retry: the only lever
        # is asking the customer to come back. The first nudge after an hour,
        # because a basket goes cold quickly; the second a day later, outside
        # the 1-message-per-24h cap (decision 2026-12-15). A third is
        # harassment.
        max_retries=2,
        cooldown_seconds=3_600,
        rule_id="policy.checkout_abandoned.nudge_1h",
        reason_template=(
            "Checkout abandoned: send the customer a link to finish paying "
            "(attempt {attempt}/{max_retries})"
        ),
        alternatives=(PolicyAction.SEND_PAYMENT_REMINDER,),
    ),
    FailureCategory.OVERDUE_RECEIVABLE: _CategoryPolicy(
        category=FailureCategory.OVERDUE_RECEIVABLE,
        action=PolicyAction.SEND_PAYMENT_REMINDER,
        # One reminder per rung of RECEIVABLE_LADDER_DAYS; the dates come from
        # the ladder, not a cooldown. Reminders are links, not charges, so the
        # global cap does not apply (product decision, 2026-12-15).
        max_retries=5,
        rule_id="policy.overdue_receivable.ladder",
        reason_template=(
            "Overdue receivable: payment reminder {attempt}/{max_retries} on the "
            "due-date ladder"
        ),
    ),
    FailureCategory.HARD_DECLINE: _CategoryPolicy(
        category=FailureCategory.HARD_DECLINE,
        action=PolicyAction.SWITCH_PAYMENT_METHOD,
        # The issuer or a risk check will refuse this instrument again, so
        # nothing ever re-presents it. The customer picks a new method or
        # re-authorises; those are the only two actions on the menu.
        max_retries=1,
        rule_id="policy.hard_decline.never_retry",
        alternatives=(PolicyAction.TRIGGER_REAUTHORIZATION,),
        reason_template=(
            "Hard decline: never retry this instrument; ask for another "
            "payment method (attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.LIMIT_EXCEEDED: _CategoryPolicy(
        category=FailureCategory.LIMIT_EXCEEDED,
        action=PolicyAction.SCHEDULED_RETRY,
        # A daily or NPCI frequency limit: any retry inside the window fails
        # by rule, so the earliest useful retry is a day later.
        max_retries=1,
        cooldown_seconds=86_400,
        rule_id="policy.limit_exceeded.retry_next_window",
        alternatives=(PolicyAction.SWITCH_PAYMENT_METHOD,),
        reason_template=(
            "Transaction limit reached: retry once the 24h window resets "
            "(attempt {attempt}/{max_retries})"
        ),
    ),
    FailureCategory.UNKNOWN: _CategoryPolicy(
        category=FailureCategory.UNKNOWN,
        action=PolicyAction.NO_ACTION,
        max_retries=0,
        rule_id="policy.unknown.escalate",
        reason_template="Unknown failure: no automatic action permitted",
    ),
}

def _can_charge(cat_policy: _CategoryPolicy) -> bool:
    return bool({cat_policy.action, *cat_policy.alternatives} & CHARGE_ACTIONS)


# A category that can charge but promises more retries than the global cap
# allows is config that silently never runs. Refuse to start with one.
# Reminder-only categories are exempt: the cap is about money movement.
_over_cap = [
    c.category.value
    for c in _CATEGORY_POLICIES.values()
    if c.max_retries > MAX_AUTOMATED_EXECUTIONS and _can_charge(c)
]
if _over_cap:
    raise RuntimeError(
        f"max_retries above the global cap of {MAX_AUTOMATED_EXECUTIONS}: {_over_cap}"
    )


_INACTIVE_MANDATES = frozenset(
    {MandateStatus.EXPIRED, MandateStatus.PAUSED, MandateStatus.CANCELLED}
)


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def _permitted(cat_policy: _CategoryPolicy) -> tuple[PolicyAction, ...]:
    """The default action plus the alternatives the advisor may choose.

    When the default asks the customer to act (a link, an auth prompt), an
    unattended charge is never on the menu: the advisor must not be able to
    turn "ask the customer" into "debit the mandate now".
    """
    if cat_policy.action in CHARGE_ACTIONS:
        return (cat_policy.action, *cat_policy.alternatives)
    return (
        cat_policy.action,
        *(a for a in cat_policy.alternatives if a not in CHARGE_ACTIONS),
    )


class RecoveryPolicyEngine:
    """Deterministic, bounded recovery policy engine.

    The engine evaluates a payment event and its classification to produce
    a policy decision. It never executes actions, calls APIs, or uses
    randomness.

    Args:
        amount_limit: Auto-recovery disabled above this amount (paise).
            Defaults to the value from Settings.auto_recovery_amount_limit.
    """

    def __init__(self, amount_limit: int | None = None) -> None:
        # Honor the configured limit (AUTO_RECOVERY_AMOUNT_LIMIT) when the
        # caller does not pass one explicitly, instead of a hardcoded constant.
        if amount_limit is not None:
            self._amount_limit = amount_limit
        else:
            self._amount_limit = settings.auto_recovery_amount_limit
        if not 0 < self._amount_limit <= AFA_FREE_RECURRING_LIMIT_PAISE:
            raise ValueError(
                f"amount_limit {self._amount_limit} must be between 1 and "
                f"{AFA_FREE_RECURRING_LIMIT_PAISE} paise (₹15,000): no unattended "
                "debit may need the customer's additional authentication"
            )

    @property
    def amount_limit(self) -> int:
        return self._amount_limit

    def evaluate(
        self,
        payment_event: FailedTransactionEvent,
        classification: ClassificationResult | None,
        recommendation: RecoveryRecommendation | None = None,
    ) -> PolicyDecision:
        """Evaluate a payment event against recovery policy.

        Args:
            payment_event: The failed payment transaction event.
            classification: The classifier's result, or None if missing.

        Returns:
            A PolicyDecision with the prescribed action. The optional model
            recommendation is only evaluated as an untrusted candidate.

        The original payment_event is never mutated.
        """
        amount = payment_event.amount
        attempt = payment_event.attempt_number

        # --- Guard: missing classification ---
        if classification is None:
            return self._escalate(
                category=FailureCategory.UNKNOWN,
                reason="Classification is missing; cannot make a policy decision",
                rule_id="policy.guard.missing_classification",
                escalation_reason=EscalationReason.MISSING_CLASSIFICATION,
                attempt=attempt,
                amount=amount,
                max_retries=0,
            )

        category = classification.category

        # --- Guard: invalid / unrecognized category ---
        if category not in _CATEGORY_POLICIES:
            return self._escalate(
                category=category,
                reason=(
                    f"Failure category '{category.value}' has no matching policy rule; "
                    "escalating as a safety measure"
                ),
                rule_id="policy.guard.invalid_classification",
                escalation_reason=EscalationReason.INVALID_CLASSIFICATION,
                attempt=attempt,
                amount=amount,
                max_retries=0,
            )

        cat_policy = _CATEGORY_POLICIES[category]

        # --- Razorpay Subscriptions is already retrying ---
        # It retries a failed card or UPI charge on T+1, T+2 and T+3, emails
        # the customer a link to change method, and halts the subscription
        # when retries run out (subscription.halted). Acting here would add
        # charges and messages on top of Razorpay's own.
        if (
            payment_event.type == TransactionType.SUBSCRIPTION
            and payment_event.razorpay is not None
            and payment_event.razorpay.invoice_id
        ):
            return PolicyDecision(
                action=PolicyAction.NO_ACTION,
                automatic_recovery_allowed=False,
                reason=(
                    "Razorpay Subscriptions is retrying this charge and contacting "
                    "the customer itself; Reflow acts only if the subscription halts"
                ),
                rule_id="policy.subscription.razorpay_retrying",
                failure_category=category,
                escalation_required=False,
                escalation_reason=None,
                max_retries_for_category=0,
                current_attempt=attempt,
                amount=amount,
                amount_limit=self._amount_limit,
            )

        # --- The customer opted out of this mandate debit ---
        # On a recurring charge Razorpay's payment_declined means "the customer
        # opted out of the payment" (recurring card error codes page), the
        # opt-out RBI's E-mandate Framework 2026, clause 6(c), guarantees. That
        # is a refusal, not a failure: no retry, no message, no escalation.
        if (
            _is_mandate_debit(payment_event)
            and (payment_event.error_reason or "").strip().lower() == "payment_declined"
        ):
            return PolicyDecision(
                action=PolicyAction.NO_ACTION,
                automatic_recovery_allowed=False,
                reason=(
                    "The customer opted out of this mandate debit; that is a "
                    "refusal, so nothing is retried or sent"
                ),
                rule_id="policy.mandate.customer_opted_out",
                failure_category=category,
                escalation_required=False,
                escalation_reason=None,
                max_retries_for_category=0,
                current_attempt=attempt,
                amount=amount,
                amount_limit=self._amount_limit,
            )

        # --- An inactive mandate cannot be charged; only re-authorised ---
        if payment_event.mandate_status in _INACTIVE_MANDATES and category not in (
            FailureCategory.UNKNOWN,
        ):
            cat_policy = _CategoryPolicy(
                category=category,
                action=PolicyAction.TRIGGER_REAUTHORIZATION,
                max_retries=1,
                rule_id="policy.mandate_inactive.reauthorize",
                reason_template=(
                    "Mandate is not active: ask the customer to re-authorise; "
                    "no charge is attempted (attempt {attempt}/{max_retries})"
                ),
            )

        # --- Global stopping rule: amount cap ---
        if amount <= 0 or amount > self._amount_limit:
            return self._escalate(
                category=category,
                reason=(
                    f"Transaction amount ₹{amount / 100:,.2f} is invalid or exceeds the automatic recovery "
                    f"limit of ₹{self._amount_limit / 100:,.2f}; escalating to manual review"
                ),
                rule_id="policy.guard.amount_cap",
                escalation_reason=EscalationReason.AMOUNT_EXCEEDS_LIMIT,
                attempt=attempt,
                amount=amount,
                max_retries=cat_policy.max_retries,
            )

        # --- Global stopping rule: hard cap on attempts ---
        # Reminders are exempt: they ask, they never debit.
        capped = cat_policy.action != PolicyAction.SEND_PAYMENT_REMINDER
        if attempt <= 0 or (capped and attempt >= GLOBAL_MAX_ATTEMPTS):
            return self._escalate(
                category=category,
                reason=(
                    f"Transaction attempt {attempt} is invalid or has reached the global hard cap of "
                    f"{GLOBAL_MAX_ATTEMPTS} attempts; no further automatic recovery"
                ),
                rule_id="policy.guard.global_attempt_cap",
                escalation_reason=EscalationReason.GLOBAL_ATTEMPT_CAP,
                attempt=attempt,
                amount=amount,
                max_retries=cat_policy.max_retries,
            )

        # --- Unknown always escalates ---
        if category == FailureCategory.UNKNOWN:
            return self._escalate(
                category=category,
                reason=cat_policy.reason_template,
                rule_id=cat_policy.rule_id,
                escalation_reason=EscalationReason.UNKNOWN_FAILURE,
                attempt=attempt,
                amount=amount,
                max_retries=cat_policy.max_retries,
            )

        # --- Per-category retry limit ---
        if attempt > cat_policy.max_retries:
            return self._escalate(
                category=category,
                reason=(
                    f"Retry limit exhausted for {category.value}: "
                    f"attempt {attempt} exceeds maximum {cat_policy.max_retries} retries"
                ),
                rule_id=f"policy.{category.value}.retry_limit_exhausted",
                escalation_reason=EscalationReason.RETRY_LIMIT_EXHAUSTED,
                attempt=attempt,
                amount=amount,
                max_retries=cat_policy.max_retries,
            )

        # --- A mandate charge waits for the pre-debit notice ---
        # "Immediate" cannot exist for a mandate debit, so it becomes a
        # scheduled retry, and every charge waits at least the notice period.
        floor = 0
        if _is_mandate_debit(payment_event) and (
            cat_policy.action in CHARGE_ACTIONS
            or set(cat_policy.alternatives) & CHARGE_ACTIONS
        ):
            floor = MANDATE_PRE_DEBIT_NOTICE_SECONDS
            action = (
                PolicyAction.SCHEDULED_RETRY
                if cat_policy.action == PolicyAction.IMMEDIATE_RETRY
                else cat_policy.action
            )
            cat_policy = replace(
                cat_policy,
                action=action,
                alternatives=tuple(
                    a for a in cat_policy.alternatives
                    if a not in (PolicyAction.IMMEDIATE_RETRY, action)
                ),
                cooldown_seconds=max(cat_policy.cooldown_seconds, floor),
            )

        # --- A follow-up message waits out the per-customer message window ---
        # Otherwise the rolling message cap refuses it and pages a person.
        if (
            attempt > 1
            and cat_policy.cooldown_seconds > 0
            and cat_policy.action in CUSTOMER_ACTIONS
        ):
            floor = max(floor, MESSAGE_WINDOW_SECONDS)
            cat_policy = replace(
                cat_policy,
                cooldown_seconds=max(cat_policy.cooldown_seconds, floor),
            )

        # --- Allowed: return the prescribed recovery action ---
        reason = cat_policy.reason_template.format(
            attempt=attempt, max_retries=cat_policy.max_retries
        )
        if floor:
            reason += (
                "; a mandate debit waits at least 24h for the RBI pre-debit notice"
            )
        return PolicyDecision(
            action=cat_policy.action,
            automatic_recovery_allowed=True,
            reason=reason,
            rule_id=cat_policy.rule_id,
            failure_category=category,
            escalation_required=False,
            escalation_reason=None,
            max_retries_for_category=cat_policy.max_retries,
            current_attempt=attempt,
            amount=amount,
            cooldown_seconds=cat_policy.cooldown_seconds,
            # The advisor's window never reaches below the regulatory floor.
            cooldown_min_seconds=max(
                int(cat_policy.cooldown_seconds * _COOLDOWN_MIN_FACTOR), floor
            ),
            cooldown_max_seconds=int(
                cat_policy.cooldown_seconds * _COOLDOWN_MAX_FACTOR
            ),
            permitted_actions=list(_permitted(cat_policy)),
            amount_limit=self._amount_limit,
            not_before=(
                receivable_rung_at(payment_event, attempt)
                if category == FailureCategory.OVERDUE_RECEIVABLE
                else None
            ),
            recommendation_status=self._recommendation_status(
                recommendation, category, cat_policy
            )[0],
            recommendation_reason=self._recommendation_status(
                recommendation, category, cat_policy
            )[1],
        )

    # --- Internal helpers ---

    def _escalate(
        self,
        *,
        category: FailureCategory,
        reason: str,
        rule_id: str,
        escalation_reason: EscalationReason,
        attempt: int,
        amount: int,
        max_retries: int,
    ) -> PolicyDecision:
        """Build an escalation decision. All escalations route here."""
        return PolicyDecision(
            action=PolicyAction.ESCALATE,
            automatic_recovery_allowed=False,
            reason=reason,
            rule_id=rule_id,
            failure_category=category,
            escalation_required=True,
            escalation_reason=escalation_reason,
            max_retries_for_category=max_retries,
            current_attempt=attempt,
            amount=amount,
            amount_limit=self._amount_limit,
        )

    @staticmethod
    def permitted_actions_for(
        category: FailureCategory | None,
    ) -> tuple[PolicyAction, ...]:
        """The actions this cause could be authorised to take.

        Published so the advisor can be asked to choose from the real menu
        instead of the whole enum. This narrows what the model may propose;
        it never widens what policy will allow. The authoritative check still
        happens in ``evaluate`` — this is a hint, not a grant.
        """
        if category is None or category not in _CATEGORY_POLICIES:
            return ()
        return _permitted(_CATEGORY_POLICIES[category])

    @staticmethod
    def cooldown_window_for(category: FailureCategory | None) -> dict[str, int]:
        """The wait this cause tolerates, published for the advisor.

        Empty when the cause has no cooldown, which is how the advisor is told
        there is no timing decision to make here.
        """
        if category is None or category not in _CATEGORY_POLICIES:
            return {}
        default = _CATEGORY_POLICIES[category].cooldown_seconds
        if default <= 0:
            return {}
        return {
            "default_seconds": default,
            "min_seconds": int(default * _COOLDOWN_MIN_FACTOR),
            "max_seconds": int(default * _COOLDOWN_MAX_FACTOR),
        }

    @staticmethod
    def _recommendation_status(
        recommendation: RecoveryRecommendation | None,
        category: FailureCategory,
        category_policy: _CategoryPolicy,
    ) -> tuple[RecommendationStatus, str]:
        """Classify an advisory recommendation without changing policy output."""
        if recommendation is None or not recommendation.success:
            return (
                RecommendationStatus.UNAVAILABLE,
                "No live AI recommendation was available; deterministic policy used",
            )
        if recommendation.suggested_cause != category:
            return (
                RecommendationStatus.REJECTED,
                "AI cause did not match the independently verified failure category",
            )
        if recommendation.suggested_action is None:
            return (
                RecommendationStatus.REJECTED,
                "AI did not provide a candidate action",
            )
        if recommendation.suggested_action != category_policy.action:
            return (
                RecommendationStatus.CONSTRAINED,
                (
                    f"AI suggested {recommendation.suggested_action.value}; policy "
                    f"constrained the action to {category_policy.action.value}"
                ),
            )
        return (
            RecommendationStatus.ACCEPTED,
            "AI recommendation matched the independently verified policy action",
        )
