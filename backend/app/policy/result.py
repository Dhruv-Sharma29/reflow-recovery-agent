"""Structured output of the deterministic recovery policy engine."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field

from app.models.payment_event import FailureCategory


class PolicyAction(str, Enum):
    """Actions the policy engine can prescribe.

    Matches the decision policy table in Section 4.3 of the
    implementation plan.
    """

    SCHEDULED_RETRY = "scheduled_retry"
    IMMEDIATE_RETRY = "immediate_retry"
    TRIGGER_REAUTHORIZATION = "trigger_reauthorization"
    SWITCH_PAYMENT_METHOD = "switch_payment_method"
    RESEND_AUTH_PROMPT = "resend_auth_prompt"
    SEND_PAYMENT_REMINDER = "send_payment_reminder"
    SEND_CHECKOUT_LINK = "send_checkout_link"
    ESCALATE = "escalate"
    NO_ACTION = "no_action"



# Actions that move money without the customer present (a saved-mandate
# charge). Every other executable action asks the customer to act.
# Actions that ask the customer to act; each one messages them (Razorpay
# delivers the link, and outreach follows only these).
CUSTOMER_ACTIONS: frozenset[PolicyAction] = frozenset(
    {
        PolicyAction.TRIGGER_REAUTHORIZATION,
        PolicyAction.RESEND_AUTH_PROMPT,
        PolicyAction.SWITCH_PAYMENT_METHOD,
        PolicyAction.SEND_PAYMENT_REMINDER,
        PolicyAction.SEND_CHECKOUT_LINK,
    }
)

CHARGE_ACTIONS: frozenset[PolicyAction] = frozenset(
    {PolicyAction.SCHEDULED_RETRY, PolicyAction.IMMEDIATE_RETRY}
)

class EscalationReason(str, Enum):
    """Why a transaction was escalated instead of auto-recovered."""

    AMOUNT_EXCEEDS_LIMIT = "amount_exceeds_limit"
    RETRY_LIMIT_EXHAUSTED = "retry_limit_exhausted"
    GLOBAL_ATTEMPT_CAP = "global_attempt_cap"
    NON_RETRYABLE_FAILURE = "non_retryable_failure"
    UNKNOWN_FAILURE = "unknown_failure"
    INVALID_CLASSIFICATION = "invalid_classification"
    MISSING_CLASSIFICATION = "missing_classification"
    UNSAFE_CONDITION = "unsafe_condition"


class RecommendationStatus(str, Enum):
    """How policy treated the model's advisory recommendation."""

    ACCEPTED = "accepted"
    CONSTRAINED = "constrained"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"


class PolicyDecision(BaseModel):
    """Result of a recovery policy evaluation.

    The policy engine determines WHAT the system is allowed to do.
    It does NOT execute the action.
    """

    action: PolicyAction = Field(
        ...,
        description="The prescribed recovery action",
    )
    automatic_recovery_allowed: bool = Field(
        ...,
        description="Whether the system may execute the action automatically",
    )
    reason: str = Field(
        ...,
        description="Human-readable explanation of the policy decision",
    )
    rule_id: str = Field(
        ...,
        description="Stable identifier of the policy rule that fired",
    )
    failure_category: FailureCategory = Field(
        ...,
        description="The classified failure category that drove the decision",
    )
    escalation_required: bool = Field(
        ...,
        description="Whether manual review / escalation is required",
    )
    escalation_reason: EscalationReason | None = Field(
        default=None,
        description="Reason for escalation, if applicable",
    )
    max_retries_for_category: int = Field(
        ...,
        description="Maximum retries permitted by policy for this failure category",
    )
    current_attempt: int = Field(
        ...,
        description="Current attempt number from the payment event",
    )
    amount: int = Field(
        ...,
        description="Transaction amount in paise",
    )
    permitted_actions: list[PolicyAction] = Field(
        default_factory=list,
        description=(
            "Every action the policy authorises for this decision. The "
            "advisor may pick among these; it can never add to the set, and "
            "it can never change whether recovery is allowed at all."
        ),
    )

    cooldown_min_seconds: int = Field(
        default=0,
        ge=0,
        description="Earliest the advisor may bring a retry forward to.",
    )
    cooldown_max_seconds: int = Field(
        default=0,
        ge=0,
        description="Latest the advisor may push a retry out to.",
    )
    cooldown_seconds: int = Field(
        default=0,
        description=(
            "Seconds the authorized action must wait before running. "
            "0 means execute immediately."
        ),
    )

    amount_limit: int = Field(
        ...,
        description="Configured automatic recovery amount limit in paise",
    )
    not_before: datetime | None = Field(
        default=None,
        description=(
            "Earliest time the action may run, when policy fixes a date rather "
            "than a cooldown (the receivables ladder)"
        ),
    )
    recommendation_status: RecommendationStatus = Field(
        default=RecommendationStatus.UNAVAILABLE,
        description=(
            "Whether an AI recommendation was accepted, constrained, rejected, "
            "or unavailable; this field never grants authority"
        ),
    )
    recommendation_reason: str | None = Field(
        default=None,
        description="Deterministic explanation of how policy treated the recommendation",
    )
