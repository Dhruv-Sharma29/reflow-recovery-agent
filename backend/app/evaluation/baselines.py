"""Compare recovery strategies B0-B6 on identical events in sampled worlds.

    python -m app.evaluation.baselines --seeds 30     # writes evaluation_results/baselines.json

Every number this prints comes from this script and its seeds; nothing is
typed in by hand. Arms (the report's set, chosen 2026-12-15):

    B0  no action: the customer may pay on their own (self-cure) and nothing else
    B1  a fixed schedule: retry 4 days after the failure, then 8 days after
    B2  retry everything immediately, twice
    B3  today's rules-only policy (the production control)
    B4  a random choice among the actions policy permits
    B5  the advisor inside policy. Run WITHOUT a live model (no NIM key), it
        falls back to policy, so it equals B3 here by construction and is
        reported as such, never as a model result
    B6  oracle: the best permitted action, known in advance (an upper bound)

B1 and B2 ignore policy entirely, as a real naive retrier would: they charge
hard declines and amounts above the automatic cap, and the world decides.

An arm acts in steps, up to the global cap of 2 executions (the receivables
ladder's reminders can go to 5). An event counts as recovered if any step
succeeds or the customer self-cures, so every arm is scored against the same
B0 floor. Steps for a policy arm re-run the policy with the next attempt
number, so retry limits and escalation apply exactly as in production.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.classifier.engine import FailureClassifier
from app.evaluation.world import World, sample_worlds
from app.models.payment_event import FailedTransactionEvent
from app.policy.engine import MAX_AUTOMATED_EXECUTIONS, RecoveryPolicyEngine
from app.policy.result import PolicyAction, PolicyDecision

ARMS = ("B0", "B1", "B2", "B3", "B4", "B5", "B6")
DAY = 86_400
MAX_REMINDER_STEPS = 5

_classifier = FailureClassifier()
_policy = RecoveryPolicyEngine()


@dataclass(frozen=True)
class Step:
    action: str
    delay_seconds: int


def _decide(event: FailedTransactionEvent):
    return _policy.evaluate(event, _classifier.classify(event))


def _attempt(event: FailedTransactionEvent, step: int) -> FailedTransactionEvent:
    return event.model_copy(update={"attempt_number": event.attempt_number + step})


def _policy_steps(
    event: FailedTransactionEvent, choose: Callable[[PolicyDecision, int], str]
) -> list[Step]:
    """Steps a policy-bound arm takes: re-evaluate before each one."""
    steps: list[Step] = []
    elapsed = 0
    for i in range(MAX_REMINDER_STEPS):
        decision = _decide(_attempt(event, i))
        if not decision.automatic_recovery_allowed:
            break
        action = choose(decision, i)
        reminder = action == PolicyAction.SEND_PAYMENT_REMINDER.value
        if i >= MAX_AUTOMATED_EXECUTIONS and not reminder:
            break
        elapsed += decision.cooldown_seconds
        steps.append(Step(action, elapsed))
    return steps


def arm_steps(arm: str, event: FailedTransactionEvent, rng: random.Random) -> list[Step]:
    if arm == "B0":
        return []
    if arm == "B1":
        return [Step("scheduled_retry", 4 * DAY), Step("scheduled_retry", 8 * DAY)]
    if arm == "B2":
        return [Step("immediate_retry", 0), Step("immediate_retry", 0)]
    if arm in ("B3", "B5"):
        return _policy_steps(event, lambda d, i: d.action.value)
    if arm == "B4":
        return _policy_steps(
            event, lambda d, i: rng.choice(d.permitted_actions or [d.action]).value
        )
    raise ValueError(f"unknown arm {arm}")


def _recovered(world: World, event: FailedTransactionEvent, steps: list[Step]) -> bool:
    if world.self_cures(event):
        return True
    return any(
        world.recovers(_attempt(event, i), s.action, s.delay_seconds)
        for i, s in enumerate(steps)
    )


def _oracle(world: World, event: FailedTransactionEvent) -> bool:
    """B6: at each step, whichever permitted action would work."""
    if world.self_cures(event):
        return True
    elapsed = 0
    for i in range(MAX_REMINDER_STEPS):
        decision = _decide(_attempt(event, i))
        if not decision.automatic_recovery_allowed:
            return False
        elapsed += decision.cooldown_seconds
        options = decision.permitted_actions or [decision.action]
        if i >= MAX_AUTOMATED_EXECUTIONS and PolicyAction.SEND_PAYMENT_REMINDER not in options:
            return False
        if any(world.recovers(_attempt(event, i), a.value, elapsed) for a in options):
            return True
    return False


def run_world(world: World, events: list[FailedTransactionEvent], seed: int) -> dict[str, list[bool]]:
    """Per arm, per event: recovered or not. Paired across arms."""
    outcomes: dict[str, list[bool]] = {arm: [] for arm in ARMS}
    for index, event in enumerate(events):
        for arm in ARMS:
            if arm == "B6":
                outcomes[arm].append(_oracle(world, event))
                continue
            rng = random.Random(f"{seed}|{index}|{arm}")
            outcomes[arm].append(_recovered(world, event, arm_steps(arm, event, rng)))
    return outcomes


def bootstrap_ci(values: list[float], *, draws: int = 2000, seed: int = 0) -> tuple[float, float]:
    """95% percentile bootstrap interval for the mean."""
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def mcnemar(a: list[bool], b: list[bool]) -> dict[str, float]:
    """Paired test on per-event outcomes: does A recover events B misses
    more often than the reverse? Continuity-corrected chi-square, 1 df."""
    only_a = sum(x and not y for x, y in zip(a, b))
    only_b = sum(y and not x for x, y in zip(a, b))
    if only_a + only_b == 0:
        return {"only_a": 0, "only_b": 0, "chi2": 0.0, "p_value": 1.0}
    chi2 = (abs(only_a - only_b) - 1) ** 2 / (only_a + only_b)
    return {
        "only_a": only_a,
        "only_b": only_b,
        "chi2": round(chi2, 4),
        "p_value": round(math.erfc(math.sqrt(chi2 / 2)), 6),
    }


def evaluate(events: list[FailedTransactionEvent], seeds: int, world_seed: int = 0) -> dict:
    worlds = sample_worlds(seeds, seed=world_seed)
    total_failed = sum(e.amount for e in events)
    per_seed: dict[str, list[float]] = {arm: [] for arm in ARMS}
    pooled: dict[str, list[bool]] = {arm: [] for arm in ARMS}
    for i, world in enumerate(worlds):
        outcomes = run_world(world, events, seed=i)
        for arm in ARMS:
            per_seed[arm].append(
                sum(e.amount for e, ok in zip(events, outcomes[arm]) if ok) / 100
            )
            pooled[arm].extend(outcomes[arm])

    arms = {}
    for arm in ARMS:
        values = per_seed[arm]
        incremental = [v - b0 for v, b0 in zip(values, per_seed["B0"])]
        mean = sum(values) / len(values)
        arms[arm] = {
            "recovered_rupees_mean": round(mean, 2),
            "recovered_rupees_ci95": [round(x, 2) for x in bootstrap_ci(values, seed=1)],
            "incremental_over_b0_mean": round(sum(incremental) / len(incremental), 2),
            "incremental_over_b0_ci95": [round(x, 2) for x in bootstrap_ci(incremental, seed=2)],
            "recovered_share_of_failed_rupees": round(mean / (total_failed / 100), 4),
            "events_recovered": sum(pooled[arm]),
            "events_scored": len(pooled[arm]),
        }
    comparisons = {
        f"{a}_vs_{b}": mcnemar(pooled[a], pooled[b])
        for a, b in (("B3", "B0"), ("B3", "B1"), ("B3", "B2"), ("B3", "B4"),
                     ("B5", "B3"), ("B6", "B3"))
    }
    return {
        "seeds": seeds,
        "world_seed": world_seed,
        "events": len(events),
        "failed_rupees": total_failed / 100,
        "arms": arms,
        "mcnemar": comparisons,
        "notes": {
            "B5": "Run without a live model: the advisor falls back to policy, so B5 equals B3 by construction.",
            "world": "Rates swept across [0.05, 0.95] by Latin hypercube; see app/evaluation/world.py.",
        },
    }


def main() -> None:  # pragma: no cover - exercised through evaluate()
    from app.ingestion.generator import GENERATOR_VERSION, _git_sha

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--world-seed", type=int, default=0)
    parser.add_argument(
        "--data", type=Path,
        default=Path(__file__).resolve().parents[3] / "data" / "synthetic" / "failed_transactions.json",
    )
    parser.add_argument(
        "--out", type=Path,
        default=Path(__file__).resolve().parents[2] / "evaluation_results" / "baselines.json",
    )
    args = parser.parse_args()
    events = [FailedTransactionEvent(**raw) for raw in json.loads(args.data.read_text())]
    report = evaluate(events, args.seeds, args.world_seed)
    report["provenance"] = {
        "command": f"python -m app.evaluation.baselines --seeds {args.seeds} --world-seed {args.world_seed}",
        "data": str(args.data.relative_to(args.data.parents[2])),
        "generator_version": GENERATOR_VERSION,
        "git_sha": _git_sha(),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for arm, row in report["arms"].items():
        lo, hi = row["incremental_over_b0_ci95"]
        print(f"{arm}: Rs {row['recovered_rupees_mean']:>12,.2f}  "
              f"+{row['incremental_over_b0_mean']:,.2f} over B0 [{lo:,.2f}, {hi:,.2f}]  "
              f"{row['recovered_share_of_failed_rupees']:.1%} of failed")
    print(f"written to {args.out}")


if __name__ == "__main__":  # pragma: no cover
    main()
