# Architecture

## The one rule

**The policy engine is the sole authority on whether money moves.** Everything
else either supplies evidence to it or carries out what it decided.

The model never classifies, never authorises, never sets a limit, and never
executes. It has one bounded power, described below.

---

## Request path

```
FailedTransactionEvent
        │
   1. Classifier          deterministic rules: Razorpay's error_reason
        │                 first, then the error code, then the description.
        │                 The event's self-reported failure_category is
        │                 never trusted as input.
        │
   2. Recommender  (NIM)  advisory. Sees the classification, redacted
        │                 customer history, the permitted-action menu, and
        │                 measured outcomes; never an identifier or the
        │                 error description. Returns a suggestion.
        │
   3. Policy engine       decides. Amount cap, retry limits, global attempt
        │                 cap, cooldown. Publishes permitted_actions.
        │
   3b. Bounded choice     the advisor's suggestion becomes the action ONLY if
        │                 it is already inside permitted_actions, recovery is
        │                 authorised, confidence ≥ threshold, and the
        │                 suggestion named the cause the classifier verified.
        │
   4b. Bounded timing     the advisor may move the cooldown inside a published
        │                 window (0.5×–3× the default). Outside it is
        │                 discarded, never clamped.
        │
   4c. Explainer   (NIM)  runs after both choices and is told who made them.
        │                 Sees enums, codes and rule ids only: no amounts,
        │                 identifiers or free text.
        │
   5. Executor            only policy-authorised actions. Reserves the key in
        │                 the ledger before running, refusing past the
        │                 per-payment cap or inside the cooldown. Deferred
        │                 retries are scheduled, not executed.
        │
   6. Outreach            customer contact, only after a successful execution
        │                 of an action that warrants it. A silent rail retry
        │                 is not contact.
        │
   7. Audit               append-only, hash-chained, written last, so it
                          includes any customer contact.
```

`action_source`, `delay_source` and `policy_default_action` are written to
every audit record, so the trail says what policy chose and whether the model
replaced the action or moved the delay.

Both model replies are validated against strict Pydantic schemas
(`ExplainerOutput`, `AdvisorOutput`: no extra keys, no booleans posing as
numbers, a delay is a non-negative whole number). A reply that fails is
discarded and the deterministic fallback stands; nothing is clamped,
redacted or repaired. An explanation that names a recovery action other than
the one that will run (or policy's default, when the advisor chose), or states
a number that was not in its input, is discarded the same way. Customer copy is never model text: it comes from
`CUSTOMER_TEMPLATES`, one approved message per customer action. The
explainer cache key is a hash of the whole prompt plus model id and prompt
version; the advisor key adds the customer's approved history, model and
prompt version.

---

## Modules

| Path | Responsibility |
|---|---|
| `app/classifier/` | Razorpay `error_reason` (or, without one, error code and description) → failure category. Deterministic. An unrecognised reason is `unknown`, never guessed from the text. |
| `app/recommendation/` | NIM advisory: cause, action, risk, retry timing. |
| `app/policy/` | The authority. Rules, caps, permitted actions, cooldown windows. |
| `app/pipeline/` | Orchestration and the bounded-choice gates. |
| `app/executor/` | Simulated and real execution behind one contract. |
| `app/razorpay/` | Live sandbox executor, webhook ingestion, credential check. |
| `app/outreach/` | Customer contact dispatch. |
| `app/scheduler/` | Deferred retries whose cooldown has elapsed. A background thread runs them every `SCHEDULER_INTERVAL_SECONDS` (default 60; 0 turns it off). |
| `app/persistence/` | Idempotency ledger, attempt history, scheduled jobs. |
| `app/audit/` | Append-only hash-chained log, plus outcome aggregation. |
| `app/evaluation/` | Harness, the simulated world, baselines B0–B6, the bandit and the pitch numbers. |
| `app/ingestion/` | Seeded synthetic event generation. |
| `app/api/` | HTTP routes split by concern: `recovery`, `admin` (operator key), `demo`, `reports`, `webhooks` (signature only); batch maths in `batch.py`. |
| `app/observability.py` | JSON log lines carrying the request id (`X-Request-ID`), and request and pipeline-outcome counters in Prometheus text at the operator-only `/api/dashboard/metrics`. Stdlib only. |
| `app/services.py` | The stores and pipelines, built once and injected with `Depends(get_services)`; tests swap them with `app.dependency_overrides`. |

---

## Policy rules

| Cause | Action | Retries | Cooldown | Alternatives |
|---|---|---|---|---|
| `insufficient_funds` | `scheduled_retry` | 2 | 24h | — |
| `expired_card` | `trigger_reauthorization` | 1 | — | — |
| `network_error` | `immediate_retry` | 1 | — | `scheduled_retry` |
| `bank_decline` | `switch_payment_method` | 1 | — | — |
| `authentication_failure` | `resend_auth_prompt` | 1 | — | — |
| `hard_decline` | `switch_payment_method` | 1 | — | `trigger_reauthorization` |
| `limit_exceeded` | `scheduled_retry` | 1 | 24h | `switch_payment_method` |
| `checkout_abandoned` | `send_checkout_link` | 2 | 1h, then 24h | `send_payment_reminder` |
| `overdue_receivable` | `send_payment_reminder` | 5 | ladder | — |
| `unknown` | `no_action` | 0 | — | — |

Where the default asks the customer to act, policy never offers an unattended
charge as an alternative. `hard_decline` covers Razorpay reasons where the
issuer or a risk check refused the instrument (`card_declined`,
`payment_declined`, `payment_risk_check_failed`, `invalid_vpa` and others):
nothing re-presents that instrument. `limit_exceeded` covers daily and NPCI
frequency limits, where a retry fails by rule until the window resets. Only
the six technical reasons (`server_error`, `gateway_technical_error`,
`bank_technical_error`, `issuer_technical_error`, `payment_timed_out`,
`psp_not_available`) can lead to an immediate retry.

Four causes offer the advisor a genuine choice. Everywhere else policy is
decisive and there is nothing to decide — which is why the A/B reports its
opportunity ceiling alongside its result.

Two rules sit in front of the table:

- **Razorpay Subscriptions owns its retries.** A failed subscription charge
  (type `subscription` with a Razorpay `invoice_id`) gets `no_action`, no
  escalation, audit outcome `recorded`. Razorpay retries cards and UPI on
  T+1, T+2 and T+3 and emails the customer; `subscription.halted` is the
  hand-over, and opens an escalation in the audit log. `subscription.pending`,
  `activated` and `charged` are acknowledged without action.
- **A customer's opt-out is a refusal.** On a mandate debit, Razorpay's
  `payment_declined` means the customer opted out of that debit (the right
  RBI's E-mandate Framework 2026, clause 6(c), gives them). It gets
  `no_action`: no retry, no message, no escalation.
- **An inactive mandate is never charged.** With `mandate_status` expired,
  paused or cancelled, the only permitted action is `trigger_reauthorization`,
  once; a second attempt escalates. Every re-authorisation request schedules a
  check 72 hours later, which escalates: the plan's "no response in 72h →
  escalate".
- **A mandate charge waits for the pre-debit notice.** RBI's E-mandate
  Framework 2026, clause 6(a), has the issuer notify the customer at least 24
  hours before a card, PPI or UPI mandate debit. Where an unattended charge
  would debit a saved mandate (a subscription, a mandate status, or a saved
  token), `immediate_retry` becomes `scheduled_retry`, every charge waits at
  least 24h, and the advisor's timing window starts at 24h, not half the
  category cooldown.
- **UPI AutoPay runs outside peak hours.** NPCI's UPI Consolidated Circular
  (NPCI/UPI/CC/01 v1.0, 18 Sep 2026, clause 12.8 row 5) requires AutoPay
  executions in non-peak hours, defined as 10:00–13:00 and 17:00–21:30 IST. A
  scheduled UPI mandate charge that would land in a peak window moves to its
  end. The same row allows 1 attempt and 3 retries per mandate sequence
  number; Reflow's cap of 2 automated executions stays inside it.

Overdue invoices follow a reminder ladder anchored to `due_date` (or the
event's timestamp without one): T-3, T0, +7, +15 and +30 days, then a person.
After each reminder the next future rung is scheduled; rungs already past are
skipped, so a late invoice gets one reminder now, not a burst. Reminders are
exempt from the global cap of 2 and the per-payment ledger cap, because they
ask rather than debit; charges are still capped. Product values, chosen
2026-12-15.

Across payments, two rolling caps count against the instrument and the
customer, not the transaction. They are product values, not regulation: at
most 4 charges per card or token in a rolling 30 days, and at most 1 message
(any customer action: link, reminder, re-auth prompt) per customer in a
rolling 24 hours. Both are checked inside the ledger reservation; past either,
the action is refused and escalated to a person, as is a refusal at the
per-payment cap. A follow-up customer message waits out the 24-hour window, so
checkout's second nudge goes a day after the first rather than being refused.

Above these sit a global attempt cap (at most 2 automated executions per
payment, counted by the server, never taken from the request) and an amount limit
(`AUTO_RECOVERY_AMOUNT_LIMIT`, default ₹5,000). Anything above the cap is
escalated for manual handling and never retried automatically.

---

## Safety properties, and what enforces each

| Property | Enforced by |
|---|---|
| The model cannot authorise recovery | `automatic_recovery_allowed` is set by policy only; step 3b cannot touch it |
| The model cannot invent an action | Suggestion must be in `permitted_actions` |
| An unsure model cannot override | `MODEL_ACTION_CHOICE_MIN_CONFIDENCE`, default 0.7 (self-reported, uncalibrated) |
| Amount caps compare like with like | `currency` is `Literal["INR"]`; a non-INR webhook is acknowledged, never run through policy, and written to the audit log as an escalation for a person |
| Demo controls cannot run in production | `/reset` and `run-scheduled?now=` return 403 when `ENVIRONMENT=production` (the default); demo batches use an isolated in-memory store |
| The public browser key cannot wipe state or charge a mandate | `/reset`, `/run-scheduled`, `/audit/export` and live `/process` require the server-only `OPERATOR_API_KEY` (`require_operator`); without it they return 503 outside development |
| Expensive routes cannot be hammered | Per-client sliding-window limits (30/min single event, 5/min batch) and at most 2 concurrent batches, else 429 |
| The webhook authenticates by signature alone | Separate `/webhooks` router without the dashboard key; HMAC-SHA256 over the raw body |
| A replayed event is not executed twice | Key = SHA-256 of event, payment and action (no client attempt number), claimed in the ledger's primary key **before** execution |
| A payment link Razorpay already holds is not reported as a failure | The link's `reference_id` is that key; Razorpay's 400 for a reused reference id becomes `duplicate` (link calls only) |
| A payment cannot pass the cap under new event ids | The ledger reservation counts the payment's claims in the same locked transaction |
| A client cannot lower its own attempt count | Pipeline takes the larger of `attempt_number` and the server's ledger count |
| A cooldown cannot be skipped | Reservation refuses a claim inside the cooldown floor since the payment's last claim |
| A rejected AI suggestion never chooses | Step 3b requires `recommendation_status == constrained` (succeeded, verified cause) |
| "Ask the customer" never becomes "charge the mandate" | Charge actions are filtered out of the menu when the default is a customer action |
| A scheduled job runs once | `claim_job` moves it `pending` → `running` with `WHERE status = 'pending'`; only the worker whose update hit a row executes it |
| A sent link is not reported as a failed retry | A job whose execution succeeded without money moving is `awaiting_capture`, not `failed` |
| A webhook redelivery does not rerun the pipeline | `x-razorpay-event-id` is claimed once; released if processing fails |
| A customer is contacted once per real execution | Outreach only on `success`, which happens at most once per key |
| High-value payments are never auto-retried | Amount cap in policy, **re-checked independently in the executor** |
| The audit log holds no raw customer id | `customer_ref` is HMAC-SHA256 of the id under `AUDIT_HMAC_KEY` (domain-separated from the chain), so it groups repeats but cannot be reversed by hashing every id |
| A failure does not expose internals | 500 responses, the stream's error frame, and every result field that records an unexpected exception (execution, reasoning, recommendation, outreach, audit write, Razorpay check) carry a reference from `app/errors.py`; the exception is logged under it, never returned |
| A hard decline is never retried on the same instrument | `hard_decline` permits only `switch_payment_method` or `trigger_reauthorization`; `test_razorpay_reasons.py` checks every mapped reason |
| Reflow does not retry on top of Razorpay Subscriptions | A subscription invoice failure gets `no_action` until `subscription.halted`; checked end to end through the webhook |
| An inactive mandate is never charged | Expired, paused or cancelled mandates permit `trigger_reauthorization` only |
| No mandate is charged inside the RBI notice period | `MANDATE_PRE_DEBIT_NOTICE_SECONDS` (24h) floors the cooldown and the advisor's minimum for any mandate debit; `test_mandate_floor.py` checks 300 generated cases |
| UPI AutoPay is never scheduled in NPCI peak hours | `next_upi_autopay_slot` moves a UPI mandate charge out of 10:00–13:00 and 17:00–21:30 IST when it is scheduled |
| No unattended debit needs the customer's extra authentication | `AUTO_RECOVERY_AMOUNT_LIMIT` is capped at ₹15,000 (RBI E-mandate Framework 2026 cl. 8(a); NPCI UPI circular cl. 14.13) in config and again in the policy engine |
| A customer is not charged or messaged once per invoice | Ledger reservation counts charges per token (4 / 30 days) and messages per customer (1 / 24h); past either, `needs_review` opens an escalation |
| One customer's explanation is never served to another | The explainer prompt has no amounts, ids or free text, and its cache key hashes the whole prompt with model and prompt version |
| Model text never reaches a customer | Customer messages come from `CUSTOMER_TEMPLATES`; the model's `customer_message` is ignored |
| A malformed model reply changes nothing | Strict `ExplainerOutput` / `AdvisorOutput` schemas; any violation is a fallback, never repaired |
| An explanation cannot credit policy with a choice it did not make | The explainer is told who chose; text naming any other action, or a number not in its input, is rejected deterministically |
| A broken instance is taken out of rotation | `/health/ready` pings both databases, checks the data directory is writable and production secrets are set; 503 otherwise, and Render's health check uses it |
| Untrusted input is never believed | The event's own `failure_category` is ignored; the classifier decides |
| Inputs have a size and a shape | Ids ≤128 chars, error code ≤64, description ≤1024 (webhook text is truncated, not refused), amount ≤ ₹1,000 crore, attempt ≤100, email and E.164 phone patterns, unknown fields refused; bodies over 64 KiB get 413 before parsing |
| The audit trail cannot be quietly edited | Hash chain: each record stores the previous record's hash, keyed with `AUDIT_HMAC_KEY` (HMAC-SHA256) so a rewrite needs the key, not just the file. `GET /audit/verify` recomputes it on demand |
| Audit writes cannot be reversed | The audit module performs `INSERT` only, and `BEFORE UPDATE`/`BEFORE DELETE` triggers make SQLite refuse both |
| A missing integration is not a decline | Executor returns `not_attempted`, distinct from `failed` |

---

`tests/test_properties.py` checks four of these rows over generated inputs
(hundreds of seeded cases each): the per-payment cap through the executor and
through the pipeline, the advisor staying inside policy, and the amount cap.
Each property fails against the code before these guards existed.

## Evaluation

Offline evaluation scores outcomes in a simulated world (`app/evaluation/world.py`)
that is written apart from the policy. The old simulator was one table whose
author also wrote the policy, with every policy default given the higher rate,
and it scored the classifier's guess instead of the real cause.

- Success is drawn from the event's **true cause** (the generator's label), so
  a misclassification costs money.
- Each (cause, action) base rate is swept across [0.05, 0.95] by Latin
  hypercube, one world per seed. No public data gives retry success by cause,
  so no single table is claimed to be right.
- A charge for insufficient funds or a limit only works as time passes
  (half-life swept across 2–48h); customer actions are unaffected by timing.
- Each further attempt decays (0.5–0.95×); an event left alone may self-cure
  (0–30%).
- Hard rules: a charge on a hard decline never succeeds, and an unattended
  debit above ₹15,000 fails.
- Draws are keyed on (world, event, action, delay hour), so every arm faces the
  same luck on the same event.

The `Evaluator` uses realistic capture against a world by default, and its
safety check uses the policy's own limits instead of looser hard-coded ones.

Data: `data/synthetic` (development) and `data/held_out` are generated
separately from disjoint customer, merchant and wording pools, in Razorpay's
error shape, each with a `provenance.json`. Learned rates (`/learned`, and the
evidence the advisor sees) carry a Beta(1,1) posterior mean and a 95% Wilson
interval instead of hiding small samples behind a minimum count, and the A/B
arms read one evidence snapshot frozen before either runs.

Baselines: `python -m app.evaluation.baselines --seeds 30` scores seven arms on
identical events in 30 Latin-hypercube worlds and writes
`evaluation_results/baselines.json` (git-ignored; rerun it, never copy numbers
by hand). B0 no action (self-cure only), B1 retry at +4 and +8 days, B2 retry
twice immediately, B3 rules-only policy, B4 random among permitted actions, B5
the advisor (no live model here, so it equals B3 by construction), B6 an oracle
over permitted actions. Headline: recovered rupees over B0 with a bootstrap 95%
interval over seeds, beside recovered ÷ failed rupees; McNemar tests on paired
per-event outcomes.

What it does not price: B1 and B2 ignore policy, so they charge amounts above
the automatic cap that policy hands to a person, and nothing here counts the
cost of a wrong charge, a dispute or a harassed customer, or what a person
recovers after an escalation. More rupees from a naive arm is therefore not a
case for removing the caps. Charges are also assumed possible on any event
except an abandoned checkout, an overdue invoice or a hard decline; the live
executor refuses an unattended charge without a saved mandate.

Planted signal: `python -m app.evaluation.bandit --batches 20` builds a world
where, for network errors, the scheduled retry really beats policy's immediate
default, and lets a per-cause Thompson sampler choose inside policy's permitted
set, learning only from earlier batches and scored on fresh events. A test
requires it to settle on the better action; the deterministic policy cannot.
The advisor is not in this test, because it needs a live model.

Propensity: every audited action records `action_propensity`. Policy and the
advisor are deterministic, so it is 1.0, which supports no off-policy estimate;
the bandit logs its real propensities. Exploration in production would mean
randomising how customers are treated and is not switched on.

Pitch: every number in `docs/PITCH.md` sits in one generated block written by
`python -m app.evaluation.pitch --write`; `tests/test_pitch.py` regenerates it
and fails on any drift, so CI rejects a hand-edited or stale figure.

LLM eval set: `tests/fixtures/llm_eval_set.json` replays explainer and advisor
replies through the real parsers in CI. They are hand-written, not recorded
from the model; recorded replies can be added once a live run exists.

## Persistence

Raw `sqlite3`, no ORM. Both stores open their connection through `app/db.py`:
WAL journal (polls read beside a writer), a 5 s `busy_timeout`, and
`BEGIN IMMEDIATE` wherever a read decides the write: the ledger reservation
and the audit chain head.

- `audit_log` — append-only. `previous_hash` + `record_hash` form the chain.
- `execution_ledger` — one row per claimed execution, inserted as
  `in_progress` before anything runs and updated with the outcome. The
  primary key is the idempotency key; per-payment counts drive the cap.
- `recovery_attempts` — attempt history, appended after each execution.
- `webhook_deliveries` — Razorpay event ids already handled.
- `scheduled_jobs` — deferred retries with their eligibility time. Status runs
  `pending` → `running` (claimed) → `done`, `awaiting_capture` (link sent or
  debit queued, no money yet), `escalated` (a follow-up handed to a person)
  or `failed`. A job still `running` an hour later lost its worker and is
  marked `stuck` on the next pass, for a person to check against the gateway.

Deployment note: durable state needs a **persistent disk** (a paid Render
plan) or a Postgres port. The free-plan blueprint is ephemeral and suitable
for the mock-executor demo only.

### Known gaps

- **The 0.7 confidence gate is self-reported and uncalibrated.** Replacing it
  with a measured signal is Phase 3 work.
- **Nothing stops the receivables ladder when the invoice is paid.** There is
  no live receivables source yet, so no payment signal cancels the pending
  rungs; a paid invoice would keep getting reminders until a reset.
- **An unidentified customer (`customer_id` "unknown") is not message-capped**,
  since grouping every unknown customer together would block real messages.
- **Peak-hour timing applies to scheduled jobs only.** A UPI mandate charge
  run without a state store (tests, ad-hoc scripts) is not moved; with a
  store every mandate charge is scheduled, because of the 24h floor.
- **The 72-hour re-authorisation check always escalates.** No signal yet says
  the customer re-authorised, so the follow-up hands every request to a
  person after 72 hours unless someone cancels the job.
- **Merchant-run eMandate debits** (no Razorpay invoice) are not held until the
  previous debit's final status is known.
- **Whether a failed subscription charge also fires `payment.failed`** is not
  stated in Razorpay's subscription docs; both paths are handled, untested
  against live traffic.
- **Dropping the newest audit records is not detected.** The chain proves
  each record follows the one before it, so cutting rows off the end leaves a
  valid shorter chain. Catching that needs the latest hash stored somewhere the
  database holder cannot reach.
- **There is no key rotation.** A new `AUDIT_HMAC_KEY` fails verification of
  every earlier record; rotating means starting a new log.
- **A crash mid-execution leaves an `in_progress` ledger row.** Replays of that
  event return `duplicate` and the row counts toward the cap: fail-closed, but
  it needs a person to reconcile against the gateway.
- **An executor without a state store** (unit tests, ad-hoc scripts) only has
  the in-process claim, not the cap or cooldown checks.
- **`payment.captured` does not cancel pending jobs**, and nothing yet moves an
  `awaiting_capture` job to `done` when the customer pays.
- **The scheduler runs in the API process.** A second API instance runs its own
  loop; the atomic claim keeps them from running a job twice, but each instance
  needs the same database for that to hold.
- **The demo key is public by design.** `VITE_API_KEY` ships in the browser
  bundle, so it opens only the demo tier. `/run-ab` stays in that tier and can
  still spend up to 400 live model calls a request, bounded by the batch rate
  limit and the 2-batch cap. Rate limits are in memory and per process; behind
  a proxy uvicorn does not trust, all callers share one budget.

---

## Frontend

React 19 + Vite + TypeScript, no UI library. Custom five-token design system.
Three views: Overview, Cases, Agent.

Batches stream over SSE (`POST /run-batch/stream`, same 1–500 limit as the
plain batch), one frame per case as the pipeline finishes it, with a keep-alive
comment every 15 seconds. When the client disconnects the server stops: events
not yet started are skipped. The client cancels with a button, aborts after 60
seconds of silence, accepts `\r\n`, skips a malformed frame rather than losing
the batch, and falls back to the blocking batch only if the stream never
started, because a fallback after that would run a second, different batch.

Unit tests plus 14 Playwright checks, including WCAG AA contrast sampling of
every visible text node in both themes and layout regression at six viewport
widths.
