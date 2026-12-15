"""A simulated world, written apart from the policy, for scoring recovery.

The old simulator was one table of success rates written by the policy's own
author, in which every policy default had the higher rate, and it scored the
classifier's guess rather than the real cause. An evaluation run against it
measured the table, not the agent.

Here the world is a separate object with stated priors:

- Success is drawn from the event's TRUE cause (the generator's label), so a
  misclassification costs money.
- Each (cause, action) base rate is a parameter, swept across [0.05, 0.95]
  by Latin hypercube over the seeds (report, "What a credible evaluation
  needs" step 2). No public dataset gives retry success by cause, so no
  single table is claimed to be right.
- Timing matters where money or a limit has to recover: a charge for
  insufficient funds or a limit only succeeds as time passes, with a
  half-life swept across [2, 48] hours. A customer action is unaffected.
- Each further attempt is less likely to work (decay swept across
  [0.5, 0.95]).
- An event left alone can cure itself (the customer pays anyway), with a
  per-cause probability swept across [0.0, 0.3].
- Hard rules, not parameters: a charge on a hard decline never succeeds,
  an unattended debit above ₹15,000 fails (it would need the customer's
  additional authentication: RBI E-mandate Framework 2026 cl. 8(a)), and an
  abandoned checkout or an overdue invoice has no instrument to charge.
- Stated assumption: any other event can be charged. The live executor
  refuses an unattended charge without a saved mandate or token, so for
  one-time payments charge outcomes here are optimistic.

Outcomes are deterministic in (world seed, event, action, delay bucket), so
every arm faces the same luck on the same event: paired comparisons
(McNemar) are then meaningful.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field

from app.models.payment_event import FailedTransactionEvent
from app.policy.result import CHARGE_ACTIONS, CUSTOMER_ACTIONS, PolicyAction

CAUSES = (
    "insufficient_funds", "expired_card", "network_error", "bank_decline",
    "hard_decline", "limit_exceeded", "authentication_failure",
    "checkout_abandoned", "overdue_receivable", "unknown",
)
# Every recovery action a baseline may take. NO_ACTION and ESCALATE recover
# nothing by themselves (an escalated payment may still self-cure).
ACTIONS = tuple(
    a.value for a in PolicyAction if a not in (PolicyAction.NO_ACTION, PolicyAction.ESCALATE)
)
# A charge cannot succeed: the issuer refused the instrument, or there never
# was one (the customer left checkout; a B2B invoice has no mandate).
_NOTHING_TO_CHARGE = frozenset({"hard_decline", "checkout_abandoned", "overdue_receivable"})
# Causes whose charge only works once something recovers over time.
_TIME_SENSITIVE = frozenset({"insufficient_funds", "limit_exceeded"})
AFA_LIMIT_PAISE = 1_500_000

RATE_RANGE = (0.05, 0.95)
HALF_LIFE_HOURS_RANGE = (2.0, 48.0)
DECAY_RANGE = (0.5, 0.95)
SELF_CURE_RANGE = (0.0, 0.3)


def _lhs(n: int, dims: int, rng: random.Random) -> list[list[float]]:
    """Latin hypercube in [0, 1): each dimension's n strata used exactly once."""
    columns = []
    for _ in range(dims):
        strata = list(range(n))
        rng.shuffle(strata)
        columns.append([(s + rng.random()) / n for s in strata])
    return [[columns[d][i] for d in range(dims)] for i in range(n)]


def _scale(u: float, bounds: tuple[float, float]) -> float:
    low, high = bounds
    return low + u * (high - low)


def _unit(*parts: object) -> float:
    """A stable uniform draw in [0, 1) from the parts."""
    digest = hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def true_cause(event: FailedTransactionEvent) -> str:
    return getattr(event.failure_category, "value", str(event.failure_category))


@dataclass(frozen=True)
class World:
    seed: int
    rates: dict[tuple[str, str], float]
    half_life_hours: dict[str, float]
    self_cure: dict[str, float]
    attempt_decay: float
    notes: dict[str, str] = field(default_factory=dict)

    def success_probability(
        self, event: FailedTransactionEvent, action: str, delay_seconds: int
    ) -> float:
        cause = true_cause(event)
        act = PolicyAction(action)
        if act in CHARGE_ACTIONS and cause in _NOTHING_TO_CHARGE:
            return 0.0
        if act in CHARGE_ACTIONS and event.amount > AFA_LIMIT_PAISE:
            return 0.0
        p = self.rates.get((cause, action), 0.0)
        if act in CHARGE_ACTIONS and cause in _TIME_SENSITIVE:
            hours = max(0.0, delay_seconds / 3600)
            p *= 1 - 0.5 ** (hours / self.half_life_hours[cause])
        p *= self.attempt_decay ** max(0, event.attempt_number - 1)
        return p

    def recovers(
        self, event: FailedTransactionEvent, action: str, delay_seconds: int = 0
    ) -> bool:
        """Whether this action, after this delay, recovers the payment.

        Delays are bucketed to the hour so two arms that wait 24h and 24h01m
        share a draw, and the draw ignores the arm entirely.
        """
        if action in (PolicyAction.NO_ACTION.value, PolicyAction.ESCALATE.value):
            return self.self_cures(event)
        draw = _unit(self.seed, _event_key(event), action, delay_seconds // 3600)
        return draw < self.success_probability(event, action, delay_seconds)

    def self_cures(self, event: FailedTransactionEvent) -> bool:
        draw = _unit(self.seed, _event_key(event), "self_cure")
        return draw < self.self_cure.get(true_cause(event), 0.0)


def _event_key(event: FailedTransactionEvent) -> str:
    """Stable across runs of the same logical event, unlike generated ids."""
    return f"{event.customer_id}|{event.amount}|{event.attempt_number}|{true_cause(event)}"


def sample_worlds(n: int, seed: int = 0) -> list[World]:
    """``n`` worlds whose parameters cover their ranges by Latin hypercube."""
    rng = random.Random(seed)
    pairs = [(c, a) for c in CAUSES for a in ACTIONS]
    dims = len(pairs) + len(_TIME_SENSITIVE) + len(CAUSES) + 1
    points = _lhs(n, dims, rng)
    worlds = []
    for i, u in enumerate(points):
        it = iter(u)
        rates = {pair: _scale(next(it), RATE_RANGE) for pair in pairs}
        half = {c: _scale(next(it), HALF_LIFE_HOURS_RANGE) for c in sorted(_TIME_SENSITIVE)}
        cure = {c: _scale(next(it), SELF_CURE_RANGE) for c in CAUSES}
        decay = _scale(next(it), DECAY_RANGE)
        worlds.append(
            World(seed=seed * 1_000_003 + i, rates=rates, half_life_hours=half,
                  self_cure=cure, attempt_decay=decay)
        )
    return worlds


__all__ = [
    "World", "sample_worlds", "true_cause", "CAUSES", "ACTIONS",
    "CUSTOMER_ACTIONS", "RATE_RANGE",
]
