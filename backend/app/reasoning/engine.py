"""Reasoning layer via NVIDIA NIM.

This module communicates with the NVIDIA NIM API to produce
structured explanations of recovery decisions that have ALREADY been made
by the deterministic policy engine.

Architecture invariant
~~~~~~~~~~~~~~~~~~~~~~
The reasoning layer is an *explainer*, not a decision-maker:

* It receives the policy decision as input and explains it.
* It CANNOT authorize automatic recovery.
* It CANNOT override a policy denial.
* It CANNOT increase retry limits or bypass safety caps.
* It CANNOT execute payments, call Razorpay, or send notifications.

If the NIM API is unavailable, times out, or returns invalid output the
reasoner returns a safe deterministic fallback that preserves the
original policy decision unchanged.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.nim_retry import NO_THINKING, finish_reason, with_retries

from app.classifier.result import ClassificationResult
from app.config import settings
from app.errors import reference
from app.models.payment_event import FailedTransactionEvent
from app.policy.result import PolicyAction, PolicyDecision
from app.reasoning.cache import ExplanationCache
from app.reasoning.result import FallbackReason, ReasoningResult

logger = logging.getLogger(__name__)

# Default timeout for NIM HTTP calls (seconds). Kept short so a slow or
# unreachable NIM endpoint fails over to the deterministic fallback quickly.
_DEFAULT_TIMEOUT = 30.0

_PROMPT_VERSION = "2.0.0"
_SCHEMA_VERSION = "2.0.0"


# ---------------------------------------------------------------------------
# System prompt — instructs the NIM model about its role and constraints.
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are a payment-failure reasoning assistant embedded in a bounded recovery \
system. Your role is strictly to EXPLAIN decisions that have already been made \
by a deterministic policy engine. You do NOT make decisions.

CRITICAL CONSTRAINTS — you MUST obey ALL of these:
1. The policy decision provided to you is AUTHORITATIVE and FINAL.
2. You CANNOT authorize an action that the policy denied.
3. You CANNOT increase recovery limits or retry counts.
4. You CANNOT override escalation or manual-review decisions.
5. You CANNOT recommend executing a payment, calling an API, or sending \
   notifications.
6. If the policy denied recovery (automatic_recovery_allowed=false), you MUST \
   acknowledge the denial and explain why it is correct.

7. The customer message MUST NOT state amounts, promise a refund or \
   retry, or claim any action has been authorized.

OUTPUT FORMAT — respond with ONLY a JSON object, no markdown fencing:
{
  "recommendation": "<short action recommendation consistent with the policy>",
  "explanation": "<2-3 sentence explanation of WHY the payment failed and WHY the policy decision is appropriate>",
  "confidence": <float 0.0 to 1.0>,
  "root_cause_plain": "<one sentence, plain language, no jargon: why this payment failed>",
  "why_appropriate": "<one sentence: why the policy's action is the right response>",
  "customer_message": "<2 sentences of polite customer-facing copy. No amounts, no promises, no authorization claims>",
  "escalation_summary": "<one sentence for a human reviewer; empty string if not escalated>"
}
"""


def _build_user_prompt(
    payment_event: FailedTransactionEvent,
    classification: ClassificationResult,
    policy_decision: PolicyDecision,
    choice: dict[str, Any] | None = None,
) -> str:
    """The structured context, minimised to enums, codes and rule ids.

    No identifiers, amounts, attempt numbers or free text (the error
    description is attacker-reachable through the webhook). That keeps
    personal data away from the provider, keeps injected text out of the
    prompt, and lets the cache key cover every input.
    """
    return json.dumps(
        {
            "payment": {
                "payment_method": payment_event.payment_method.value,
                "type": payment_event.type.value,
                "error_code": payment_event.error_code,
                "error_reason": payment_event.error_reason,
            },
            "classification": {
                "category": classification.category.value,
                "rule_id": classification.rule_id,
            },
            "policy_decision": {
                "action": policy_decision.action.value,
                "automatic_recovery_allowed": policy_decision.automatic_recovery_allowed,
                "rule_id": policy_decision.rule_id,
                "escalation_required": policy_decision.escalation_required,
                "permitted_actions": [a.value for a in policy_decision.permitted_actions],
            },
            # Who chose: policy's own default, or the advisor inside policy's
            # set, so the explanation never credits policy with a model choice.
            "choice": choice or {"action_source": "policy"},
        },
        indent=2,
        sort_keys=True,
    )


Line = Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]


class ExplainerOutput(BaseModel):
    """Exactly what the explainer may return. Anything else is a fallback.

    Strict: no extra keys, no booleans or strings posing as numbers, nothing
    repaired. ``customer_message`` is accepted for compatibility but never
    used: customer copy comes from approved templates.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    recommendation: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    explanation: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    root_cause_plain: Line | None = None
    why_appropriate: Line | None = None
    customer_message: Line | None = None
    escalation_summary: Line | None = None


# Approved customer copy, one per action that asks the customer to act. Model
# text never reaches a customer: an injected description cannot shape it, and
# nothing in it can promise a refund, state an amount or name a deadline.
CUSTOMER_TEMPLATES: dict[PolicyAction, str] = {
    PolicyAction.TRIGGER_REAUTHORIZATION: (
        "Your saved payment method needs to be confirmed again. "
        "Please use the link we sent to re-authorise it."
    ),
    PolicyAction.RESEND_AUTH_PROMPT: (
        "Your last payment could not be verified. "
        "Please complete the verification step using the link we sent."
    ),
    PolicyAction.SWITCH_PAYMENT_METHOD: (
        "Your last payment did not go through. "
        "Please use the link we sent to pay with a different method."
    ),
    PolicyAction.SEND_PAYMENT_REMINDER: (
        "A payment on your account is due. "
        "Please use the link we sent to complete it."
    ),
    PolicyAction.SEND_CHECKOUT_LINK: (
        "You left a payment unfinished. "
        "You can complete it with the link we sent."
    ),
}


def customer_message_for(action: PolicyAction) -> str | None:
    return CUSTOMER_TEMPLATES.get(action)


def _build_fallback(
    policy_decision: PolicyDecision,
    model_id: str,
    error_msg: str,
    classification: ClassificationResult | None = None,
    fallback_reason: FallbackReason | None = None,
) -> ReasoningResult:
    """Return a safe deterministic fallback that preserves the policy decision.

    This is called whenever the API is unavailable, times out, or returns
    output that cannot be parsed into a valid structured response.

    The fallback NEVER authorizes recovery — ``policy_action_allowed`` is
    copied verbatim from the policy engine's ``automatic_recovery_allowed``.
    """
    classification_context = (
        f"Payment classified as {classification.category.value}: {classification.reason}. "
        if classification is not None
        else "The failure classification was unavailable. "
    )

    return ReasoningResult(
        success=False,
        recommendation=f"Follow policy decision: {policy_decision.action.value}",
        explanation=(
            f"{classification_context}"
            f"The deterministic policy decision is {policy_decision.action.value}: "
            f"{policy_decision.reason}."
        ),
        confidence=0.0,
        model_id=model_id,
        policy_action_allowed=policy_decision.automatic_recovery_allowed,
        is_fallback=True,
        # Grounded in the rule that actually fired, so the operator view is
        # never blank when the model is unavailable. Clearly labelled as the
        # fallback via is_fallback.
        root_cause_plain=(
            classification.reason
            if classification is not None
            else "The failure could not be classified."
        ),
        why_appropriate=policy_decision.reason,
        customer_message=customer_message_for(policy_decision.action),
        escalation_summary=(
            policy_decision.reason
            if policy_decision.escalation_required
            else None
        ),
        error=error_msg,
        fallback_reason=fallback_reason,
    )


# Recovery actions an explanation could misattribute. NO_ACTION and ESCALATE
# are left out: "no action" is ordinary English.
_NAMEABLE_ACTIONS = tuple(
    a for a in PolicyAction if a not in (PolicyAction.NO_ACTION, PolicyAction.ESCALATE)
)


def _unfaithful(
    output: "ExplainerOutput", allowed: set[PolicyAction], user_prompt: str
) -> str | None:
    """Why the explanation misstates its inputs, or None if it does not.

    Deterministic, because a model's account of its own reasoning is not
    evidence: the text may name only the action that will run or policy's
    default, and only numbers that were in the prompt.
    """
    text = " ".join(
        part or ""
        for part in (
            output.recommendation, output.explanation,
            output.root_cause_plain, output.why_appropriate, output.escalation_summary,
        )
    ).lower()
    for action in _NAMEABLE_ACTIONS:
        if action in allowed:
            continue
        if action.value in text or action.value.replace("_", " ") in text:
            return f"names '{action.value}', which is not the chosen action"
    for number in re.findall(r"\d+(?:\.\d+)?", text):
        if number not in user_prompt:
            return f"states the number {number}, which is not in its input"
    return None


def _parse_nim_response(
    raw_body: dict[str, Any],
    policy_decision: PolicyDecision,
    model_id: str,
    classification: ClassificationResult | None = None,
    user_prompt: str | None = None,
    allowed_actions: set[PolicyAction] | None = None,
) -> ReasoningResult:
    """Parse the NIM chat completion response into a ReasoningResult.

    If the model output is malformed or missing required fields, a safe
    fallback is returned.
    """
    try:
        choices = raw_body.get("choices", [])
        if not choices:
            raise ValueError("No choices returned in API response")
        message = choices[0].get("message", {})
        content = message.get("content", "")

        # Strip markdown code fencing if present
        cleaned = content.strip()
        if cleaned.startswith("```"):
            # Remove first line (```json or ```) and last line (```)
            lines = cleaned.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        output = ExplainerOutput.model_validate_json(cleaned)
    except ValidationError as exc:
        not_json = any(err["type"] == "json_invalid" for err in exc.errors())
        fields = sorted({".".join(map(str, err["loc"])) or "body" for err in exc.errors()})
        logger.warning("Explainer output failed validation on %s", fields)
        return _build_fallback(
            policy_decision,
            model_id,
            "Malformed model output: not valid JSON"
            if not_json
            else f"Model output failed the explainer schema on: {', '.join(fields)}",
            classification=classification,
            fallback_reason=(
                FallbackReason.INVALID_JSON_RESPONSE
                if not_json
                else FallbackReason.INVALID_MODEL_RESPONSE
            ),
        )
    except (TypeError, AttributeError, ValueError) as exc:
        logger.warning("API returned unusable content: %s", exc)
        return _build_fallback(
            policy_decision,
            model_id,
            f"Malformed model output: {exc}",
            classification=classification,
            fallback_reason=FallbackReason.INVALID_JSON_RESPONSE,
        )

    if user_prompt is not None:
        problem = _unfaithful(
            output, allowed_actions or {policy_decision.action}, user_prompt
        )
        if problem:
            logger.warning("Explainer output rejected: it %s", problem)
            return _build_fallback(
                policy_decision,
                model_id,
                f"Explanation rejected: it {problem}",
                classification=classification,
                fallback_reason=FallbackReason.INVALID_MODEL_RESPONSE,
            )

    # SAFETY: The reasoning layer MUST NOT upgrade a policy denial to allowed.
    # policy_action_allowed is ALWAYS copied from the policy engine. Text is
    # never edited to "fix" it: a reply either validates or is discarded.
    return ReasoningResult(
        success=True,
        recommendation=output.recommendation,
        explanation=output.explanation,
        confidence=output.confidence,
        model_id=model_id,
        policy_action_allowed=policy_decision.automatic_recovery_allowed,
        is_fallback=False,
        root_cause_plain=output.root_cause_plain or None,
        why_appropriate=output.why_appropriate or None,
        customer_message=customer_message_for(policy_decision.action),
        escalation_summary=output.escalation_summary or None,
        error=None,
    )


class RecoveryReasoner:
    """Reasoning layer via NVIDIA NIM.

    Communicates with the NVIDIA NIM API to generate
    structured explanations of recovery decisions.

    The reasoner is fully isolated from the deterministic policy engine:
    it cannot mutate payment events, change policy decisions, or
    authorize recovery actions.

    Args:
        nim_api_key: API Key for NIM.
            Defaults to ``settings.nim_api_key``.
        nim_base_url: Base URL of the NIM API.
            Defaults to ``settings.nim_base_url``.
        nim_model: Model identifier to use.
            Defaults to ``settings.nim_model``.
        timeout: HTTP timeout in seconds for the API call.
    """

    def __init__(
        self,
        nim_api_key: str | None = None,
        nim_base_url: str | None = None,
        nim_model: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        self._api_key = (
            nim_api_key if nim_api_key is not None else settings.nim_api_key.get_secret_value()
        )
        self._base_url = (
            nim_base_url if nim_base_url is not None else settings.nim_base_url
        )
        self._model = (
            nim_model if nim_model is not None else settings.nim_model
        )
        self._timeout = timeout
        self._client = httpx.Client(
            timeout=httpx.Timeout(connect=5.0, read=timeout, write=5.0, pool=5.0),
        )
        self.cache = ExplanationCache(maxsize=256)

    def close(self) -> None:
        """Shutdown the HTTP client cleanly."""
        self._client.close()

    @property
    def base_url(self) -> str:
        """The configured NIM base URL."""
        return self._base_url

    @property
    def model(self) -> str:
        """The configured NIM model identifier."""
        return self._model

    def analyze(
        self,
        payment_event: FailedTransactionEvent,
        classification: ClassificationResult | None,
        policy_decision: PolicyDecision | None,
        choice: dict[str, Any] | None = None,
    ) -> ReasoningResult:
        """Produce a structured reasoning explanation for a recovery decision.

        This method:
        1. Sends the payment context + policy decision to NIM.
        2. Parses the structured response.
        3. Returns a ``ReasoningResult`` that ALWAYS preserves the policy
           engine's ``automatic_recovery_allowed`` flag.

        On ANY failure (network, timeout, malformed response), returns a
        safe deterministic fallback.  Never raises, never crashes the
        recovery pipeline, never authorizes recovery on its own.

        Args:
            payment_event: The failed payment transaction event.
            classification: The classifier's result.
            policy_decision: The authoritative policy decision.

        Returns:
            A ``ReasoningResult`` — always safe to use.
        """
        if policy_decision is None:
            return ReasoningResult(
                success=False,
                recommendation="No action (Missing policy decision)",
                explanation="Cannot reason about a missing policy decision. Escalation required.",
                confidence=0.0,
                model_id=self._model,
                policy_action_allowed=False,
                is_fallback=True,
                error="policy_decision is None",
                fallback_reason=FallbackReason.POLICY_DECISION_MISSING,
            )

        if classification is None:
            return _build_fallback(
                policy_decision,
                self._model,
                "Classification is missing; there is nothing to explain",
                fallback_reason=FallbackReason.INVALID_MODEL_RESPONSE,
            )
        user_prompt = _build_user_prompt(
            payment_event, classification, policy_decision, choice
        )
        cache_key = self.cache.build_key(self._model, _PROMPT_VERSION, user_prompt)
        cached_result = self.cache.get(cache_key)
        if cached_result is not None:
            return cached_result

        # No API key configured: skip the network call entirely and return the
        # deterministic fallback immediately (avoids a guaranteed-401 round trip
        # and keeps the demo fast when NIM is not wired up).
        if not (self._api_key and self._api_key.strip()):
            logger.info("NIM_API_KEY not configured; using deterministic fallback")
            return _build_fallback(
                policy_decision,
                self._model,
                "NIM_API_KEY not configured; skipped NIM call",
                classification=classification,
                fallback_reason=FallbackReason.API_KEY_UNAVAILABLE,
            )

        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 256,
            # Instruct-mode sampling from the model card, not thinking-mode.
            "temperature": 0.2,
            "top_p": 0.95,
            "response_format": {"type": "json_object"},
            **NO_THINKING,
        }

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        try:
            import time
            start_time = time.perf_counter()
            def _send() -> httpx.Response:
                sent = self._client.post(
                    f"{self._base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
                # Raise inside the retry so a 503 is retried, not returned.
                sent.raise_for_status()
                return sent

            response = with_retries(_send, label="NIM reasoning")
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            raw_body = response.json()
        except httpx.TimeoutException:
            logger.warning("NIM request timed out after %.1fs", self._timeout)
            return _build_fallback(
                policy_decision,
                self._model,
                f"NIM request timed out after {self._timeout}s",
                classification=classification,
                fallback_reason=FallbackReason.NIM_TIMEOUT,
            )
        except httpx.HTTPStatusError as exc:
            logger.warning("NIM returned HTTP %d", exc.response.status_code)
            return _build_fallback(
                policy_decision,
                self._model,
                f"NIM HTTP error: {exc.response.status_code}",
                classification=classification,
                fallback_reason=FallbackReason.MODEL_UNAVAILABLE,
            )
        except httpx.ConnectError:
            logger.warning("Could not connect to NIM at %s", self._base_url)
            return _build_fallback(
                policy_decision,
                self._model,
                f"Could not connect to NIM at {self._base_url}",
                classification=classification,
                fallback_reason=FallbackReason.NETWORK_FAILURE,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Unexpected error calling NIM: %s", exc)
            return _build_fallback(
                policy_decision,
                self._model,
                reference("NIM reasoning call", exc),
                classification=classification,
                fallback_reason=FallbackReason.NETWORK_FAILURE,
            )

        if finish_reason(raw_body) == "length":
            return _build_fallback(
                policy_decision,
                self._model,
                "NIM output truncated (finish_reason=length)",
                classification=classification,
                fallback_reason=FallbackReason.TRUNCATED,
            )

        allowed = {policy_decision.action}
        default = (choice or {}).get("policy_default_action")
        if default:
            allowed.add(PolicyAction(default))
        result = _parse_nim_response(
            raw_body,
            policy_decision,
            self._model,
            classification=classification,
            user_prompt=user_prompt,
            allowed_actions=allowed,
        )

        if result.success:
            result.prompt_version = _PROMPT_VERSION
            result.schema_version = _SCHEMA_VERSION
            result.latency_ms = latency_ms

        # Cache successful results (the cache.put method itself skips failures)
        self.cache.put(cache_key, result)
        
        return result
