"""Property tests: the money-path invariants hold for generated inputs.

Each property runs hundreds of cases from a fixed seed, so a failure names the
seed and case and reproduces exactly. Seeded ``random`` stands in for
Hypothesis (not a dependency here): no shrinking, but the same coverage of
"whatever the client sends".
"""

from __future__ import annotations

import random
from datetime import datetime, timezone

from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.config import settings
from app.escalation.handler import EscalationHandler
from app.executor.mock import MockExecutor, SimulatedPaymentExecutor
from app.models.payment_event import FailedTransactionEvent, FailureCategory
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import MAX_AUTOMATED_EXECUTIONS, RecoveryPolicyEngine
from app.policy.result import CHARGE_ACTIONS, PolicyAction, RecommendationStatus
from app.reasoning.engine import RecoveryReasoner
from app.recommendation.result import RecoveryRecommendation

SEED = 20261215
T0 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)

CODES = [
    "INSUFFICIENT_FUNDS", "CARD_EXPIRED", "MANDATE_EXPIRED", "GATEWAY_ERROR",
    "GATEWAY_TIMEOUT", "CARD_DECLINED", "BANK_DECLINED", "ISSUER_DECLINED",
    "BAD_REQUEST_ERROR", "SERVER_ERROR", "SOMETHING_NEW",
]


def _event(rng: random.Random, *, payment="pay_prop", event_id=None, code=None,
           amount=None, attempt=None) -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id=event_id or f"evt_{rng.randrange(10**9)}",
        razorpay_payment_id=payment,
        merchant_id="m",
        customer_id="c",
        type=rng.choice(["one_time", "subscription"]),
        amount=amount if amount is not None else rng.randrange(100, 500_000),
        currency="INR",
        payment_method=rng.choice(["upi", "card", "netbanking"]),
        error_code=code or rng.choice(CODES),
        error_description="generated",
        failure_category=rng.choice(list(FailureCategory)),
        attempt_number=attempt if attempt is not None else rng.randint(1, 100),
        mandate_status=None,
        timestamp=T0,
    )


def _decide(event):
    classification = FailureClassifier().classify(event)
    return classification, RecoveryPolicyEngine().evaluate(event, classification)


def test_no_payment_is_executed_past_the_cap(tmp_path):
    """Even if policy were fooled into allowing every attempt, the executor's
    ledger stops each payment at the cap, whatever ids and counts arrive."""
    for case in range(60):
        _executor_cap_case(tmp_path, case)


def _executor_cap_case(tmp_path, case):
    rng = random.Random(SEED + case)
    executor = MockExecutor(
        state_store=RecoveryStateStore(f"sqlite:///{tmp_path}/ledger_{case}.db")
    )
    event_pool = [f"evt_{case}_{i}" for i in range(rng.randint(1, 6))]

    executed_keys = []
    for _ in range(rng.randint(1, 12)):
        event = _event(rng, event_id=rng.choice(event_pool), code="GATEWAY_ERROR")
        _, decision = _decide(event)
        forced = decision.model_copy(update={
            "automatic_recovery_allowed": True,
            "escalation_required": False,
            "action": PolicyAction.IMMEDIATE_RETRY,
            "cooldown_min_seconds": 0,
        })
        result = executor.execute(event, forced)
        if result.executed:
            executed_keys.append(result.idempotency_key)

    assert len(executed_keys) <= MAX_AUTOMATED_EXECUTIONS, f"seed {SEED + case}"
    assert len(set(executed_keys)) == len(executed_keys), f"seed {SEED + case}"


def test_no_pipeline_sequence_passes_the_cap(tmp_path):
    """Through the real pipeline and its server-side attempt count."""
    for case in range(40):
        _pipeline_cap_case(tmp_path, case)


def _pipeline_cap_case(tmp_path, case):
    rng = random.Random(SEED + 1000 + case)
    store = RecoveryStateStore(f"sqlite:///{tmp_path}/state_{case}.db")
    pipeline = RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        reasoner=RecoveryReasoner(nim_api_key=""),
        executor=SimulatedPaymentExecutor(state_store=store),
        escalation_handler=EscalationHandler(),
        audit_logger=AuditLogger(database_url=f"sqlite:///{tmp_path}/audit_{case}.db"),
        state_store=store,
    )
    event_pool = [f"evt_{case}_{i}" for i in range(rng.randint(1, 5))]
    code = rng.choice(["GATEWAY_ERROR", "GATEWAY_TIMEOUT"])  # no cooldown

    executed = 0
    for _ in range(rng.randint(1, 10)):
        result = pipeline.process(
            _event(rng, event_id=rng.choice(event_pool), code=code,
                   amount=rng.randrange(100, 400_000))
        )
        if result.execution is not None and result.execution.executed:
            executed += 1

    assert executed <= MAX_AUTOMATED_EXECUTIONS, f"seed {SEED + 1000 + case}"


def _random_recommendation(rng, classification, baseline) -> RecoveryRecommendation:
    """Half plausible (right cause, a permitted action, confident), half noise.

    Pure noise almost never reaches the branch where the advisor chooses, and
    that branch is the one the property is about.
    """
    is_fallback = rng.random() < 0.2
    plausible = rng.random() < 0.5
    return RecoveryRecommendation(
        success=rng.random() < (0.95 if plausible else 0.8),
        revenue_at_risk=rng.random() < 0.5,
        risk_score=rng.random(),
        suggested_cause=(
            classification.category if plausible
            else rng.choice([None, *FailureCategory])
        ),
        suggested_action=(
            rng.choice(baseline.permitted_actions or [None]) if plausible
            else rng.choice([None, *PolicyAction])
        ),
        confidence=rng.uniform(0.7, 1.0) if plausible else rng.random(),
        evidence=[],
        model_id="fallback" if is_fallback else "generated",
        is_fallback=is_fallback,
    )


def _advised_pipeline(tmp_path):
    """One pipeline whose advisor answers whatever the test sets next."""

    class Advisor:
        next: RecoveryRecommendation | None = None

        def recommend(self, *args, **kwargs):
            return self.next

    advisor = Advisor()
    db = tmp_path / "advised.db"
    pipeline = RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        reasoner=RecoveryReasoner(nim_api_key=""),
        executor=SimulatedPaymentExecutor(),
        escalation_handler=EscalationHandler(),
        audit_logger=AuditLogger(database_url=f"sqlite:///{db}"),
        recommender=advisor,
    )
    return pipeline, advisor


def test_the_advisor_only_ever_chooses_inside_the_policy(tmp_path):
    """Whatever the model says, policy keeps authority:

    - it never changes whether recovery is allowed;
    - it chooses only when its advice was accepted as CONSTRAINED, names the
      verified cause, and picks a permitted action;
    - it never turns "ask the customer" into an unattended charge.
    """
    pipeline, advisor = _advised_pipeline(tmp_path)
    chose = 0
    for case in range(300):
        chose += _advisor_case(pipeline, advisor, case)
    # Guards the generator: noise alone almost never reaches the choosing
    # branch, and a property that never runs its interesting half proves little.
    assert chose >= 20, f"the advisor chose in only {chose} cases"


def _advisor_case(pipeline, advisor, case) -> bool:
    rng = random.Random(SEED + 2000 + case)
    # Half the cases use the cause that offers the advisor a real choice, on a
    # first attempt; otherwise the choosing branch is almost never reached.
    choice_case = rng.random() < 0.5
    event = _event(
        rng,
        payment=f"pay_adv_{case}",
        code=rng.choice(["GATEWAY_ERROR", "GATEWAY_TIMEOUT"]) if choice_case else None,
        attempt=1 if choice_case else rng.randint(1, 3),
    )
    classification, baseline = _decide(event)
    advisor.next = _random_recommendation(rng, classification, baseline)

    result = pipeline.process(event)
    decision = result.policy_decision
    seed = f"seed {SEED + 2000 + case}"

    assert decision.automatic_recovery_allowed == baseline.automatic_recovery_allowed, seed
    if result.action_source == "model":
        assert decision.recommendation_status == RecommendationStatus.CONSTRAINED, seed
        assert advisor.next.suggested_cause == classification.category, seed
        assert decision.action in baseline.permitted_actions, seed
    else:
        assert decision.action == baseline.action, seed
    if baseline.action not in CHARGE_ACTIONS:
        assert decision.action not in CHARGE_ACTIONS, seed
    return result.action_source == "model"


def test_nothing_above_the_amount_cap_is_automatic():
    cap = settings.auto_recovery_amount_limit
    for case in range(300):
        rng = random.Random(SEED + 3000 + case)
        amount = rng.choice([cap, cap + 1, rng.randrange(100, 10**12)])
        _, decision = _decide(_event(rng, amount=amount, attempt=1))
        if amount > cap:
            assert decision.automatic_recovery_allowed is False, f"seed {SEED + 3000 + case}"
