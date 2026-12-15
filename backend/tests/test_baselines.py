"""The baseline runner scores arms fairly and its statistics are right."""

from __future__ import annotations

import math
import random

import pytest

from app.evaluation.baselines import (
    ARMS,
    arm_steps,
    bootstrap_ci,
    evaluate,
    mcnemar,
    run_world,
)
from app.evaluation.world import sample_worlds
from app.ingestion.generator import generate_dataset


@pytest.fixture(scope="module")
def events():
    return generate_dataset(seed=42, total=64)


@pytest.fixture(scope="module")
def outcomes(events):
    pooled = {arm: [] for arm in ARMS}
    for i, world in enumerate(sample_worlds(8, seed=3)):
        result = run_world(world, events, seed=i)
        for arm in ARMS:
            pooled[arm].extend(result[arm])
    return pooled


def test_every_arm_is_at_least_the_self_cure_floor(outcomes):
    for arm in ARMS:
        assert all(a or not b0 for a, b0 in zip(outcomes[arm], outcomes["B0"])), arm


def test_the_oracle_never_does_worse_than_policy(outcomes):
    assert all(o or not p for o, p in zip(outcomes["B6"], outcomes["B3"]))


def test_without_a_live_model_the_advisor_arm_is_policy(outcomes):
    assert outcomes["B5"] == outcomes["B3"]


def test_policy_arms_respect_the_charge_cap(events):
    rng = random.Random(0)
    for event in events:
        steps = arm_steps("B3", event, rng)
        charges = [s for s in steps if s.action in ("immediate_retry", "scheduled_retry")]
        assert len(charges) <= 2


def test_a_hard_decline_is_only_ever_recovered_by_self_cure(events):
    world = sample_worlds(1, seed=9)[0]
    hard = [e for e in events if e.failure_category.value == "hard_decline"]
    assert hard
    result = run_world(world, hard, seed=0)
    for arm in ("B1", "B2"):
        assert result[arm] == result["B0"]


def test_same_seeds_same_report(events):
    assert evaluate(events, seeds=4) == evaluate(events, seeds=4)


class TestStatistics:
    def test_mcnemar_matches_the_formula(self):
        a = [True] * 10 + [False] * 2 + [True] * 5
        b = [False] * 10 + [True] * 2 + [True] * 5
        result = mcnemar(a, b)
        chi2 = (abs(10 - 2) - 1) ** 2 / 12
        assert result["only_a"] == 10 and result["only_b"] == 2
        assert result["chi2"] == pytest.approx(chi2, abs=1e-4)
        assert result["p_value"] == pytest.approx(math.erfc(math.sqrt(chi2 / 2)), abs=1e-6)

    def test_mcnemar_with_no_disagreement(self):
        assert mcnemar([True, False], [True, False])["p_value"] == 1.0

    def test_bootstrap_interval_brackets_the_mean(self):
        values = [float(v) for v in range(1, 31)]
        low, high = bootstrap_ci(values, seed=1)
        assert low < sum(values) / len(values) < high
        assert bootstrap_ci(values, seed=1) == (low, high)


def test_the_report_carries_incremental_rupees_and_the_rupee_share(events):
    report = evaluate(events, seeds=3)
    for arm in ARMS:
        row = report["arms"][arm]
        assert row["incremental_over_b0_ci95"][0] <= row["incremental_over_b0_mean"] <= row["incremental_over_b0_ci95"][1]
        assert 0.0 <= row["recovered_share_of_failed_rupees"] <= 1.0
    assert report["arms"]["B0"]["incremental_over_b0_mean"] == 0.0
