"""The application's long-lived objects, built once and injected.

Routes receive these through ``Depends(get_services)`` instead of reaching
for module-level singletons, so a test can swap them with
``app.dependency_overrides[get_services] = ...`` rather than monkeypatching
globals. ``get_services`` builds them on first use: the app's lifespan calls
it at startup, and a plain ``TestClient(app)`` without a lifespan still works.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.config import settings
from app.escalation.handler import EscalationHandler
from app.executor.mock import MockExecutor
from app.outreach import SimulatedOutreachDispatcher
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import RecoveryPolicyEngine
from app.reasoning.engine import RecoveryReasoner
from app.recommendation.engine import RecoveryRecommender


@dataclass
class Services:
    audit_logger: AuditLogger
    state_store: RecoveryStateStore
    # Carries the state store, so an action with a cooldown is persisted as
    # a scheduled job and reported pending.
    pipeline: RecoveryPipeline
    # Replays due jobs; see make_worker_pipeline.
    worker_pipeline: RecoveryPipeline


def make_executor(state_store=None):
    """Select executor based on EXECUTOR_MODE.

    Defaults to the simulated executor; RazorpayTestExecutor is only loaded
    when explicitly requested via EXECUTOR_MODE=razorpay_test.
    """
    if settings.executor_mode == "razorpay_test":
        from app.razorpay.executor import RazorpayTestExecutor

        return RazorpayTestExecutor(state_store=state_store)
    # realistic_capture on: an authorised action does not always land, so
    # the reported recovery rate is believable rather than a flat 100%.
    return MockExecutor(state_store=state_store, realistic_capture=True)


def isolated_store() -> RecoveryStateStore:
    return RecoveryStateStore(database_url="sqlite:///:memory:")


def arm_pipeline(
    state_store: RecoveryStateStore,
    *,
    allow_model_action_choice: bool = True,
    live_llm: bool = True,
    evidence: list[dict] | None = None,
    audit_logger: AuditLogger | None = None,
) -> RecoveryPipeline:
    """A pipeline bound to its own isolated state: an A/B arm or a demo batch.

    Demo runs must never touch the live store: sweeping it would fire every
    real pending retry, webhook-originated ones included. The audit logger is
    shared deliberately: the run should still be recorded, and audit writes
    cannot affect a recovery outcome.

    ``live_llm=False`` gives both engines an empty key, so a large batch makes
    no model calls. Reasoning is advisory and cannot change an outcome.
    """
    key = None if live_llm else ""
    return RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        recommender=RecoveryRecommender(nim_api_key=key),
        reasoner=RecoveryReasoner(nim_api_key=key),
        executor=make_executor(state_store=state_store),
        escalation_handler=EscalationHandler(),
        audit_logger=audit_logger or get_services().audit_logger,
        state_store=state_store,
        outreach=SimulatedOutreachDispatcher(),
        allow_model_action_choice=allow_model_action_choice,
        evidence=evidence,
    )


def make_worker_pipeline(
    state_store: RecoveryStateStore,
    *,
    live_llm: bool = True,
    audit_logger: AuditLogger | None = None,
) -> RecoveryPipeline:
    """Replays due jobs. Deliberately has NO state store, so a due job actually
    executes instead of rescheduling itself; its executor still records
    idempotency in ``state_store``."""
    return RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        recommender=RecoveryRecommender(nim_api_key=None if live_llm else ""),
        reasoner=RecoveryReasoner(nim_api_key=None if live_llm else ""),
        executor=make_executor(state_store=state_store),
        escalation_handler=EscalationHandler(),
        audit_logger=audit_logger or get_services().audit_logger,
    )


def build_services(database_url: str | None = None) -> Services:
    url = database_url or settings.database_url
    # Persistent stores: they honour DATABASE_URL, so records and recovery
    # state survive a restart.
    audit_logger = AuditLogger(url)
    state_store = RecoveryStateStore(url)
    pipeline = RecoveryPipeline(
        classifier=FailureClassifier(),
        policy_engine=RecoveryPolicyEngine(),
        recommender=RecoveryRecommender(),
        reasoner=RecoveryReasoner(),
        executor=make_executor(state_store=state_store),
        escalation_handler=EscalationHandler(),
        audit_logger=audit_logger,
        state_store=state_store,
        outreach=SimulatedOutreachDispatcher(),
    )
    return Services(
        audit_logger=audit_logger,
        state_store=state_store,
        pipeline=pipeline,
        worker_pipeline=make_worker_pipeline(state_store, audit_logger=audit_logger),
    )


_services: Services | None = None
_lock = threading.Lock()


def get_services() -> Services:
    """The app's services, built on first use (FastAPI dependency)."""
    global _services
    if _services is None:
        with _lock:
            if _services is None:
                _services = build_services()
    return _services
