"""The planted-signal test: when a non-default action really is better,
something must be able to find it."""

from __future__ import annotations

from app.evaluation.bandit import ThompsonBandit, run


def test_the_bandit_finds_the_planted_better_action():
    report = run(batches=20, per_batch=20, seed=0)
    first, last = report["history"][0], report["history"][-1]
    assert last["share_choosing_better_action"] >= 0.8
    assert last["share_choosing_better_action"] > first["share_choosing_better_action"] - 0.2
    assert last["bandit_recovered"] > last["policy_recovered"]


def test_the_fixed_policy_never_moves():
    """Policy keeps choosing its default, whatever the world says."""
    report = run(batches=5, per_batch=20, seed=1)
    totals = [b["policy_recovered"] for b in report["history"]]
    assert max(totals) <= 10  # 0.25 success rate on 20 events


def test_choices_stay_inside_the_permitted_set_and_log_propensity():
    bandit = ThompsonBandit(seed=3)
    for _ in range(50):
        action, propensity = bandit.choose("network_error", ["immediate_retry", "scheduled_retry"])
        assert action in ("immediate_retry", "scheduled_retry")
        assert 0.0 < propensity <= 1.0
    assert bandit.choose("expired_card", ["trigger_reauthorization"]) == ("trigger_reauthorization", 1.0)


def test_learning_shifts_the_propensity():
    bandit = ThompsonBandit(seed=4)
    for _ in range(40):
        bandit.update("network_error", "scheduled_retry", True)
        bandit.update("network_error", "immediate_retry", False)
    action, propensity = bandit.choose("network_error", ["immediate_retry", "scheduled_retry"])
    assert action == "scheduled_retry"
    assert propensity > 0.95
