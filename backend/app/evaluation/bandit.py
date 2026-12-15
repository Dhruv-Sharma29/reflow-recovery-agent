"""A Thompson-sampling arm, and the planted-signal test it must pass.

    python -m app.evaluation.bandit --batches 20   # writes evaluation_results/planted_signal.json

The question the old A/B could not answer: if an action other than policy's
default really is better in some context, does anything in this system find
it? Here a world is built where it is (for network errors the scheduled retry
recovers far more often than the immediate one policy prefers), and a
per-cause Thompson sampler chooses among the actions policy permits, batch
after batch, learning only from what it observed in earlier batches. The
deterministic policy cannot move; the sampler should.

The sampler only ever picks inside policy's permitted set, and it records the
probability (propensity) with which it picked, which is what off-policy
evaluation needs and a deterministic policy cannot supply.
"""

from __future__ import annotations

import argparse
import json
import random
from dataclasses import dataclass, field
from pathlib import Path

from app.classifier.engine import FailureClassifier
from app.evaluation.world import ACTIONS, CAUSES, World, true_cause
from app.ingestion.generator import generate_dataset
from app.models.payment_event import FailedTransactionEvent
from app.policy.engine import RecoveryPolicyEngine

_PROPENSITY_SAMPLES = 400


@dataclass
class ThompsonBandit:
    """Beta(1, 1) posteriors per (cause, action); choices stay inside policy."""

    seed: int = 0
    wins: dict[tuple[str, str], int] = field(default_factory=dict)
    losses: dict[tuple[str, str], int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def _draw(self, cause: str, action: str, rng: random.Random) -> float:
        return rng.betavariate(
            1 + self.wins.get((cause, action), 0), 1 + self.losses.get((cause, action), 0)
        )

    def choose(self, cause: str, permitted: list[str]) -> tuple[str, float]:
        """An action from ``permitted`` and the probability it is chosen."""
        if len(permitted) == 1:
            return permitted[0], 1.0
        choice = max(permitted, key=lambda a: self._draw(cause, a, self._rng))
        # The propensity, estimated by repeating the draw: logged so a later
        # off-policy estimate can reweight what this arm did.
        probe = random.Random(f"{self.seed}|{cause}|{sum(self.wins.values())}|{sum(self.losses.values())}")
        hits = sum(
            max(permitted, key=lambda a: self._draw(cause, a, probe)) == choice
            for _ in range(_PROPENSITY_SAMPLES)
        )
        return choice, hits / _PROPENSITY_SAMPLES

    def update(self, cause: str, action: str, success: bool) -> None:
        table = self.wins if success else self.losses
        table[(cause, action)] = table.get((cause, action), 0) + 1


def planted_world(better: str = "scheduled_retry", worse: str = "immediate_retry") -> World:
    """Network errors: the non-default action really is better."""
    rates = {(c, a): 0.3 for c in CAUSES for a in ACTIONS}
    rates[("network_error", better)] = 0.85
    rates[("network_error", worse)] = 0.25
    return World(
        seed=12345,
        rates=rates,
        half_life_hours={"insufficient_funds": 12.0, "limit_exceeded": 12.0},
        self_cure={c: 0.0 for c in CAUSES},
        attempt_decay=1.0,
    )


def _network_events(batch: int, per_batch: int) -> list[FailedTransactionEvent]:
    """Fresh one-time network-error events each batch (a temporal split:
    the sampler is scored on events it has never seen)."""
    pool = generate_dataset(seed=1000 + batch, total=200)
    picked = [e for e in pool if true_cause(e) == "network_error"]
    return [
        e.model_copy(update={
            "type": "one_time", "mandate_status": None, "attempt_number": 1,
            "amount": 49_900, "customer_id": f"cust_b{batch}_{i}",
        })
        for i, e in enumerate(picked[:per_batch])
    ]


def run(batches: int = 20, per_batch: int = 20, seed: int = 0) -> dict:
    world = planted_world()
    bandit = ThompsonBandit(seed=seed)
    classifier, policy = FailureClassifier(), RecoveryPolicyEngine()
    history = []
    for batch in range(batches):
        chosen, propensities, policy_ok, bandit_ok = [], [], 0, 0
        for event in _network_events(batch, per_batch):
            decision = policy.evaluate(event, classifier.classify(event))
            permitted = [a.value for a in decision.permitted_actions]
            action, propensity = bandit.choose("network_error", permitted)
            delay = decision.cooldown_seconds
            ok = world.recovers(event, action, delay)
            bandit.update("network_error", action, ok)
            chosen.append(action)
            propensities.append(propensity)
            bandit_ok += ok
            policy_ok += world.recovers(event, decision.action.value, delay)
        n = len(chosen)
        history.append({
            "batch": batch,
            "events": n,
            "share_choosing_better_action": round(chosen.count("scheduled_retry") / n, 3),
            "bandit_recovered": bandit_ok,
            "policy_recovered": policy_ok,
            "mean_logged_propensity": round(sum(propensities) / n, 3),
        })
    return {
        "planted": "network_error: scheduled_retry 0.85 vs immediate_retry (policy default) 0.25",
        "batches": batches,
        "per_batch": per_batch,
        "seed": seed,
        "history": history,
        "note": "The advisor is not in this test: it needs a live model, which this run does not use.",
    }


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batches", type=int, default=20)
    parser.add_argument("--per-batch", type=int, default=20)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--out", type=Path,
        default=Path(__file__).resolve().parents[2] / "evaluation_results" / "planted_signal.json",
    )
    args = parser.parse_args()
    report = run(args.batches, args.per_batch, args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    first, last = report["history"][0], report["history"][-1]
    print(f"batch 0:  bandit picks the better action {first['share_choosing_better_action']:.0%}")
    print(f"batch {last['batch']}: bandit picks the better action {last['share_choosing_better_action']:.0%}; "
          f"recovered {last['bandit_recovered']} vs policy {last['policy_recovered']} of {last['events']}")
    print(f"written to {args.out}")


if __name__ == "__main__":  # pragma: no cover
    main()
