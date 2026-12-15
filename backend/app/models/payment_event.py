"""Pydantic models for failed payment transaction events.

Schema matches Section 4.1 of the implementation plan.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# Bounds on everything a caller can send. The webhook and /process accept
# these fields from outside, and error_description reaches the model prompt.
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
ErrorCode = Annotated[str, StringConstraints(min_length=1, max_length=64)]
ErrorText = Annotated[str, StringConstraints(max_length=1024)]
# A plain shape check, not deliverability: Razorpay validates the address.
Email = Annotated[
    str, StringConstraints(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
]
# E.164 digits, with the leading + optional because Razorpay accepts both.
Phone = Annotated[str, StringConstraints(pattern=r"^\+?[1-9][0-9]{7,14}$")]

# ₹1,000 crore in paise. Far above any automatic cap (those escalate), but an
# absurd value is refused before it reaches SQLite's 64-bit integers.
MAX_AMOUNT_PAISE = 10**12


class FailureCategory(str, Enum):
    """Root-cause categories from the failure taxonomy (Section 4.2)."""

    INSUFFICIENT_FUNDS = "insufficient_funds"
    EXPIRED_CARD = "expired_card"
    NETWORK_ERROR = "network_error"
    BANK_DECLINE = "bank_decline"
    AUTHENTICATION_FAILURE = "authentication_failure"
    OVERDUE_RECEIVABLE = "overdue_receivable"
    CHECKOUT_ABANDONED = "checkout_abandoned"
    # The issuer or a risk check refused this instrument; retrying it fails
    # again. Only a new method or a fresh authorisation can recover it.
    HARD_DECLINE = "hard_decline"
    # A daily or frequency limit on the card or UPI rail. A retry fails by
    # rule until the window resets.
    LIMIT_EXCEEDED = "limit_exceeded"
    UNKNOWN = "unknown"


class PaymentMethod(str, Enum):
    """Supported payment methods."""

    UPI = "upi"
    CARD = "card"
    NETBANKING = "netbanking"


class TransactionType(str, Enum):
    """Payment transaction type."""

    ONE_TIME = "one_time"
    SUBSCRIPTION = "subscription"


class MandateStatus(str, Enum):
    """Mandate status for subscription payments."""

    ACTIVE = "active"
    EXPIRED = "expired"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class RazorpayContext(BaseModel):
    """Identifiers a real Razorpay recovery call needs, when they exist.

    Entirely optional. Synthetic batches carry none of this, and the
    simulated executor never looks at it — it exists so the live executor
    can tell "this customer has a mandate we may charge" apart from "this
    customer must be asked to pay again", rather than guessing.
    """

    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[Identifier] = Field(
        default=None,
        description="Razorpay customer handle (cust_...), not the merchant's own id.",
    )
    token_id: Optional[Identifier] = Field(
        default=None,
        description=(
            "Saved card/mandate token from a prior authorised payment. Without "
            "one there is no lawful way to charge the customer unattended."
        ),
    )
    email: Optional[Email] = Field(
        default=None, description="Where a payment link may be sent."
    )
    invoice_id: Optional[Identifier] = Field(
        default=None,
        description=(
            "Razorpay invoice (inv_...). Subscriptions charge through invoices, "
            "so its presence means Razorpay Subscriptions owns the retries."
        ),
    )
    contact: Optional[Phone] = Field(
        default=None, description="Phone number a payment link may be sent to."
    )


class FailedTransactionEvent(BaseModel):
    """A single failed payment transaction event.

    Matches the input schema defined in Section 4.1 of the
    recovery-agent-implementation-plan.
    """

    # An unknown field is a client bug or a probe; either way, say so.
    model_config = ConfigDict(extra="forbid")

    event_id: Identifier = Field(..., description="Unique event identifier, e.g. evt_001")
    razorpay_payment_id: Identifier = Field(
        ..., description="Razorpay payment ID, e.g. pay_test_xxx"
    )
    merchant_id: Identifier = Field(..., description="Merchant identifier")
    customer_id: Identifier = Field(..., description="Customer identifier")
    type: TransactionType = Field(
        ..., description="subscription or one_time"
    )
    amount: int = Field(
        ...,
        ge=100,
        le=MAX_AMOUNT_PAISE,
        description="Amount in smallest currency unit (paise)",
    )
    # INR only: every amount cap in policy and the executor is in paise, so a
    # USD 4,999.00 event would otherwise pass under the Rs 5,000 cap.
    currency: Literal["INR"] = Field(default="INR", description="ISO 4217 currency code")
    payment_method: PaymentMethod = Field(
        ..., description="upi, card, or netbanking"
    )
    error_code: ErrorCode = Field(
        ..., description="Razorpay-style error code"
    )
    error_description: ErrorText = Field(
        ..., description="Human-readable failure description"
    )
    # Razorpay's granular error fields. Its docs say to branch on reason and
    # source, not on description text; the code is only one of three values.
    error_reason: Optional[ErrorCode] = Field(
        default=None, description="Razorpay error_reason, e.g. insufficient_funds"
    )
    error_source: Optional[ErrorCode] = Field(
        default=None, description="Razorpay error_source, e.g. customer, issuer, bank"
    )
    error_step: Optional[ErrorCode] = Field(
        default=None, description="Razorpay error_step, e.g. payment_authorization"
    )
    failure_category: FailureCategory = Field(
        ..., description="Classified root-cause category"
    )
    attempt_number: int = Field(
        ..., ge=1, le=100, description="Which attempt this is (1-indexed)"
    )
    mandate_status: Optional[MandateStatus] = Field(
        default=None,
        description="Mandate status for subscription payments, null for one_time",
    )
    razorpay: Optional[RazorpayContext] = Field(
        default=None,
        description=(
            "Live-gateway identifiers. Absent for synthetic events, which is "
            "why the live executor must refuse rather than improvise."
        ),
    )

    timestamp: datetime = Field(
        ..., description="ISO 8601 timestamp of the event"
    )
    due_date: Optional[datetime] = Field(
        default=None,
        description=(
            "When an invoice fell due. Anchors the receivables reminder ladder; "
            "without it the event's timestamp is used."
        ),
    )
