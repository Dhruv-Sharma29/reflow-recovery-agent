# 04 — Dataset card

## What it is

Two slices of synthetic failed-payment events in Razorpay's error shape, written by a seeded
generator (`backend/app/ingestion/generator.py`, `GENERATOR_VERSION = "2.0.0"`):

| Slice | File | Events | Seed | Pools |
|---|---|---|---|---|
| Development | `data/synthetic/failed_transactions.json` | 64 | 42 | `cust_synth_*`, `merch_synth_*` |
| Held-out | `data/held_out/failed_transactions.json` | 16 | 43 | `cust_held_*`, `merch_held_*` |

Counts, seeds, pools, category weights, the generating command and the git SHA it ran at are in
each slice's `provenance.json`. Regenerate both with `python -m app.ingestion.generator` from
`backend/`.

## How events are generated

- **Shape.** Each event has one of Razorpay's three error codes (`BAD_REQUEST_ERROR`,
  `GATEWAY_ERROR`, `SERVER_ERROR`) plus a documented `error_reason`, which is what the classifier
  reads.
- **Causes.** Ten categories drawn by fixed weights (insufficient funds 25, expired card 15,
  network error 15, authentication failure 15, unknown 15, checkout abandoned 12, bank decline 10,
  overdue receivable 10, hard decline 8, limit exceeded 5; `provenance.json`). The category is the
  event's true cause, which the evaluation scores against ([05](05-evaluation.md)).
- **Amounts.** Uniform between ₹50 and ₹25,000 (`rng.randint(5000, 2500000)` paise, rounded to
  whole rupees).
- **Held-out separation.** The held-out slice is generated separately, not split off one list: it
  draws customers, merchants and error descriptions from disjoint pools
  (`_HELD_OUT_DESCRIPTIONS`). An earlier split of one list put 9 of 12 held-out customers and
  every merchant in the development set too (comment at the pool definitions).

## Known weaknesses

- **Classification accuracy is a lookup.** Generated events carry documented `error_reason`
  values, so a high score shows the mapping table is complete, not that the classifier
  generalises.
- **The amount distribution has no source.** There is no public data on failed-payment amounts.
  Under the uniform range most events exceed the ₹5,000 automatic limit, so policy hands them to
  a person; this shapes every recovered-rupee figure ([PITCH.md](PITCH.md)).
- **Small slices.** 64 and 16 events. The baselines and the pitch run the 64 development events
  through 30 sampled worlds, so their intervals are over worlds, not over a large event sample.
  The planted-signal test generates its own fresh events per batch.
- **Synthetic wording.** Descriptions are hand-written phrase pools, not recorded gateway text.
