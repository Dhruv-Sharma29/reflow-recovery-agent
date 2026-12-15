"""The simulated world is separate from the policy and behaves as stated."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.evaluation.harness import Evaluator
from app.evaluation.world import (
    ACTIONS,
    CAUSES,
    HALF_LIFE_HOURS_RANGE,
    RATE_RANGE,
    World,
    sample_worlds,
)
from app.executor.mock import MockExecutor
from app.models.payment_event import FailedTransactionEvent

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _event(cause="insufficient_funds", amount=49_900, attempt=1, customer="c1"):
    return FailedTransactionEvent(
        event_id="evt_w", razorpay_payment_id="pay_w", merchant_id="m",
        customer_id=customer, type="one_time", amount=amount, currency="INR",
        payment_method="upi", error_code="GATEWAY_ERROR", error_description="x",
        failure_category=cause, attempt_number=attempt, mandate_status=None,
        timestamp=T0,
    )


def _flat(rate: float, **over) -> World:
    fields = dict(
        seed=1,
        rates={(c, a): rate for c in CAUSES for a in ACTIONS},
        half_life_hours={"insufficient_funds": 12.0, "limit_exceeded": 12.0},
        self_cure={c: 0.0 for c in CAUSES},
        attempt_decay=1.0,
    )
    fields.update(over)
    return World(**fields)


class TestSampling:
    def test_latin_hypercube_uses_every_stratum_once(self):
        worlds = sample_worlds(30, seed=7)
        values = sorted(w.rates[("network_error", "immediate_retry")] for w in worlds)
        low, high = RATE_RANGE
        strata = [int((v - low) / (high - low) * 30) for v in values]
        assert strata == list(range(30))

    def test_rates_stay_in_range(self):
        for w in sample_worlds(10, seed=1):
            assert all(RATE_RANGE[0] <= r <= RATE_RANGE[1] for r in w.rates.values())
            assert all(
                HALF_LIFE_HOURS_RANGE[0] <= h <= HALF_LIFE_HOURS_RANGE[1]
                for h in w.half_life_hours.values()
            )

    def test_same_seed_same_worlds(self):
        assert sample_worlds(5, seed=3) == sample_worlds(5, seed=3)

    def test_policy_defaults_are_not_favoured_by_construction(self):
        """The old table gave every policy default the higher rate. Across
        sampled worlds the alternative sometimes wins."""
        worlds = sample_worlds(30, seed=11)
        wins = sum(
            w.rates[("network_error", "scheduled_retry")]
            > w.rates[("network_error", "immediate_retry")]
            for w in worlds
        )
        assert 0 < wins < 30


class TestOutcomes:
    def test_the_true_cause_decides_not_the_classifier(self):
        """The executor used to score the classifier's verdict, so a
        misclassification never cost money."""
        world = _flat(0.0, rates={("network_error", "immediate_retry"): 1.0})
        assert world.recovers(_event(cause="network_error"), "immediate_retry")
        assert not world.recovers(_event(cause="insufficient_funds"), "immediate_retry")

    def test_waiting_helps_a_charge_for_insufficient_funds(self):
        world = _flat(1.0)
        now = world.success_probability(_event(), "scheduled_retry", 0)
        day = world.success_probability(_event(), "scheduled_retry", 86_400)
        assert now == 0.0 < day

    def test_timing_does_not_change_a_customer_action(self):
        world = _flat(0.6)
        assert world.success_probability(_event(), "switch_payment_method", 0) == \
            world.success_probability(_event(), "switch_payment_method", 86_400)

    def test_a_hard_decline_charge_never_succeeds(self):
        assert _flat(1.0).success_probability(_event(cause="hard_decline"), "scheduled_retry", 86_400) == 0.0

    def test_an_unattended_debit_over_15000_rupees_fails(self):
        assert _flat(1.0).success_probability(_event(cause="network_error", amount=1_500_001), "immediate_retry", 0) == 0.0

    def test_later_attempts_are_less_likely(self):
        world = _flat(0.8, attempt_decay=0.5)
        assert world.success_probability(_event(cause="network_error", attempt=2), "immediate_retry", 0) == pytest.approx(0.4)

    def test_doing_nothing_can_still_self_cure(self):
        world = _flat(0.0, self_cure={c: 1.0 for c in CAUSES})
        assert world.recovers(_event(), "no_action")

    def test_outcomes_are_shared_across_arms(self):
        """Same event, same action, same delay: same draw, whoever chose it."""
        world = sample_worlds(1, seed=5)[0]
        assert world.recovers(_event(), "scheduled_retry", 86_400) == \
            world.recovers(_event(), "scheduled_retry", 86_400 + 60)


def test_the_evaluator_is_realistic_by_default():
    """It used to run MockExecutor() with every action recovering."""
    evaluator = Evaluator()
    assert isinstance(evaluator.executor, MockExecutor)
    assert evaluator.executor.realistic_capture is True
    assert isinstance(evaluator.world, World)


@pytest.mark.parametrize("cause", ["checkout_abandoned", "overdue_receivable", "hard_decline"])
def test_nothing_to_charge_means_no_charge_succeeds(cause):
    """No instrument (abandoned checkout, B2B invoice) or a refused one."""
    assert _flat(1.0).success_probability(_event(cause=cause), "scheduled_retry", 86_400) == 0.0
