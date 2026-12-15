# 07 — Risks and known gaps

Two kinds of risk: **claim risks** (Reflow runs, but a number or a sentence says more than the
evidence does) and **operational gaps** (something the running system does not handle yet). The
first kind is worse, because a results table can look finished while measuring the wrong thing.
Each entry says what happens today and what would close it.

## Claim risks

### R1 — A simulated result read as real recovery

Every recovered rupee in these docs comes from the simulated `World`, whose rates are swept, not
measured.

**Today:** every executor result carries `simulated: true` until a gateway is called; the pitch
says "simulated" beside each figure; the figures are generated and drift-tested
([05](05-evaluation.md)).
**Closes when:** recovery is measured on live Razorpay test-mode traffic, then on real traffic.

### R2 — The naive arms read as proof the caps cost money

B1 and B2 recover more simulated rupees than policy, because they charge what policy hands to a
person. The simulation prices no wrong charge, dispute, annoyed customer or human recovery.

**Today:** the result is shown, not hidden, with that explanation beside it ([PITCH.md](PITCH.md)).
**Closes when:** the world prices escalation outcomes and the cost of a wrong charge.

### R3 — The advisor's value is unmeasured

Without a live model the advisor falls back to policy, so B5 equals B3 by construction. The LLM
eval set (`backend/tests/fixtures/llm_eval_set.json`) is hand-written, not recorded.

**Today:** the planted-signal test shows the learning loop can find a better action, using a
bandit, not the advisor.
**Closes when:** a live-model run is recorded, scored against B3, and its replies added to the
eval set.

### R4 — The 0.7 confidence gate is self-reported and uncalibrated

`MODEL_ACTION_CHOICE_MIN_CONFIDENCE` compares against the model's own confidence.

**Today:** the gate only chooses among actions policy already permits, so a miscalibrated model
picks a worse permitted action, never an unpermitted one.
**Closes when:** live-model outcomes exist to calibrate it, or a measured signal replaces it.

### R5 — Classification accuracy is a lookup

Generated events carry documented `error_reason` values, so a high score shows the table is
complete, not that classification generalises ([04](04-dataset-card.md)).

**Today:** an unrecognised reason is `unknown` and escalated, never guessed from the text.
**Closes when:** classification is checked on recorded Razorpay test-mode failures.

## Operational gaps

### R6 — Payment does not stop follow-ups

Nothing cancels the receivables ladder when an invoice is paid (there is no live receivables
source), `payment.captured` does not cancel pending jobs, and no `awaiting_capture` job moves to
`done` when the customer pays. A scheduled job stores the failed payment's id, not the link or
debit Razorpay created, so a capture cannot be matched to it.

**Closes when:** the created link or debit id is persisted on the job and checked against live
test-mode webhooks.

### R7 — The 72-hour re-authorisation check always escalates

No signal says the customer re-authorised, so every request goes to a person after 72 hours
unless someone cancels the job. Fail-safe, but noisy.

**Closes when:** a re-authorisation signal (a new token or mandate) cancels the check.

### R8 — The audit chain does not detect a cut tail, and has no key rotation

The chain proves each record follows the one before it, so dropping the newest records leaves a
valid shorter chain. A new `AUDIT_HMAC_KEY` fails verification of every earlier record.

**Closes when:** the latest hash is anchored somewhere the database holder cannot reach. Until
keys are versioned, rotating one means starting a new log.

### R9 — A crash mid-execution leaves an `in_progress` ledger row

Replays of that event return `duplicate` and the row counts toward the cap: fail-closed, but a
person must reconcile it against the gateway. A scheduled job left `running` for an hour is
marked `stuck` for the same reason.

**Closes when:** a reconciler reads the gateway's status for stale rows.

### R10 — Single-process assumptions

The scheduler runs in the API process; a second instance runs its own loop, and the atomic job
claim keeps them apart only if both share one database. Rate limits and `/metrics` counters are in
memory, per process, and reset on restart; behind a proxy uvicorn does not trust, all callers share
one rate-limit budget. SQLite needs a persistent disk: Render's free plan has none, so its state is
wiped on every restart.

**Closes when:** state moves to Postgres (`app/audit/store.py` and `app/persistence/store.py` are
raw `sqlite3`) and limits and counters move to a shared store.

### R11 — Narrow cases outside the caps

- An unidentified customer (`customer_id` "unknown") is not message-capped, since grouping every
  unknown customer would block real messages.
- Peak-hour timing and the rolling caps apply only when a state store is present. Tests and ad-hoc
  scripts that run the executor without one get the in-process claim only. With a store, every
  mandate charge is scheduled because of the 24-hour floor.
- Merchant-run eMandate debits (no Razorpay invoice) are not held until the previous debit's final
  status is known; eMandate is not a modelled payment method.
- Whether a failed subscription charge also fires `payment.failed` is not stated in Razorpay's
  subscription docs. Both paths are handled, but not tested against live traffic.

### R12 — The demo key is public

`VITE_API_KEY` ships in the browser bundle, so it opens only the demo tier. `/run-ab` stays in that
tier and can spend up to 400 live model calls a request, bounded by the batch rate limit and the
two-batch cap.

**Closes when:** the demo needs no key, or the A/B run moves behind the operator key.
