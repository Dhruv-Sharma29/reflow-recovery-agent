"""Data that can be trusted: Razorpay-shaped, a real held-out set, provenance,
and learned rates that say how uncertain they are."""

from __future__ import annotations

import json

import pytest

from app.audit.store import _wilson
from app.ingestion.generator import (
    GENERATOR_VERSION,
    generate_and_write,
    generate_dataset,
)

_RAZORPAY_CODES = {"BAD_REQUEST_ERROR", "GATEWAY_ERROR", "SERVER_ERROR"}
_MERCHANT_TELEMETRY = {"checkout_abandoned", "overdue_receivable"}


class TestRazorpayShape:
    def test_gateway_failures_carry_one_of_three_codes_and_a_reason(self):
        for event in generate_dataset(seed=42, total=80):
            if event.failure_category.value in _MERCHANT_TELEMETRY:
                continue
            assert event.error_code in _RAZORPAY_CODES, event.error_code
            assert event.error_reason, event.event_id

    def test_every_event_classifies_to_its_true_cause(self):
        from app.classifier.engine import FailureClassifier

        classifier = FailureClassifier()
        for event in generate_dataset(seed=42, total=80):
            assert classifier.classify(event).category == event.failure_category


class TestHeldOutIsDisjoint:
    """A split of one list put most held-out customers and every merchant in
    the development set too."""

    def test_no_customer_or_merchant_is_shared(self):
        dev = generate_dataset(seed=42, total=64)
        held = generate_dataset(seed=43, total=16, held_out=True)
        assert not {e.customer_id for e in dev} & {e.customer_id for e in held}
        assert not {e.merchant_id for e in dev} & {e.merchant_id for e in held}

    def test_held_out_wording_is_its_own(self):
        dev = generate_dataset(seed=42, total=64)
        held = generate_dataset(seed=43, total=16, held_out=True)
        assert not {e.error_description for e in dev} & {e.error_description for e in held}


def test_each_dataset_has_provenance(tmp_path):
    generate_and_write(seed=42, data_dir=tmp_path)
    for slice_dir, seed in (("synthetic", 42), ("held_out", 43)):
        meta = json.loads((tmp_path / slice_dir / "provenance.json").read_text())
        assert meta["generator_version"] == GENERATOR_VERSION
        assert meta["seed"] == seed
        assert meta["git_sha"]


class TestLearnedRatesShowTheirUncertainty:
    @pytest.mark.parametrize(
        "successes, n, low, high",
        # The report's own figures for the old "learned" rates.
        [(4, 5, 0.38, 0.96), (2, 3, 0.21, 0.94), (2, 5, 0.12, 0.77), (11, 14, 0.52, 0.92)],
    )
    def test_wilson_intervals(self, successes, n, low, high):
        ci = _wilson(successes, n)
        assert ci["ci_low"] == pytest.approx(low, abs=0.01)
        assert ci["ci_high"] == pytest.approx(high, abs=0.01)

    def test_rows_carry_interval_and_posterior(self, tmp_path):
        from datetime import datetime, timezone

        from app.audit.store import AuditLogger
        from app.classifier.engine import FailureClassifier
        from app.escalation.handler import EscalationHandler
        from app.executor.mock import MockExecutor
        from app.pipeline.engine import RecoveryPipeline
        from app.policy.engine import RecoveryPolicyEngine
        from app.reasoning.engine import RecoveryReasoner

        audit = AuditLogger(database_url=f"sqlite:///{tmp_path}/a.db")
        pipeline = RecoveryPipeline(
            classifier=FailureClassifier(), policy_engine=RecoveryPolicyEngine(),
            reasoner=RecoveryReasoner(nim_api_key=""), executor=MockExecutor(),
            escalation_handler=EscalationHandler(), audit_logger=audit,
        )
        for event in generate_dataset(seed=1, total=20)[:20]:
            pipeline.process(event.model_copy(update={
                "timestamp": datetime.now(timezone.utc),
                "amount": 49_900,  # inside the automatic cap
                "attempt_number": 1,
            }))
        rows = audit.outcome_stats()
        assert rows
        for row in rows:
            assert 0.0 <= row["ci_low"] <= row["success_rate"] <= row["ci_high"] <= 1.0
            assert row["posterior_mean"] == round((row["recovered"] + 1) / (row["attempts"] + 2), 3)


def test_ab_arms_read_one_frozen_snapshot():
    """Both arms write to the shared audit log; neither may learn from the
    other's results mid-run."""
    from app.pipeline.engine import RecoveryPipeline

    snapshot = [{"category": "network_error", "action": "immediate_retry",
                 "recovered": 1, "attempts": 2}]

    class Boom:
        def outcome_stats(self, **kwargs):
            raise AssertionError("an arm with a snapshot must not read the log")

    pipeline = RecoveryPipeline.__new__(RecoveryPipeline)
    pipeline.audit_logger = Boom()
    pipeline._frozen_evidence = snapshot
    pipeline._outcome_cache, pipeline._outcome_cache_at = [], None
    assert pipeline._observed_outcomes() == snapshot
