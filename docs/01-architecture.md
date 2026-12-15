# 01 — Architecture

How an event moves through Reflow, what the model may and may not do, and where state lives.
The rules policy applies are in [02](02-policy-and-rules.md); the properties they add up to, and
what enforces each, are in [03](03-safety-properties.md).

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
| `app/reasoning/` | NIM explainer, its cache, and the deterministic fallback. |
| `app/escalation/` | Hand-over to a person: refusals, caps reached, halted subscriptions. |
| `app/api/` | HTTP routes split by concern: `recovery`, `admin` (operator key), `demo`, `reports`, `webhooks` (signature only); batch maths in `batch.py`. |
| `app/observability.py` | JSON log lines carrying the request id (`X-Request-ID`), and request and pipeline-outcome counters in Prometheus text at the operator-only `/api/dashboard/metrics`. Stdlib only. |
| `app/services.py` | The stores and pipelines, built once and injected with `Depends(get_services)`; tests swap them with `app.dependency_overrides`. |

---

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

The gaps in this design (truncation of the audit tail, no key rotation, a crashed execution left
`in_progress`, the in-process scheduler) are in [07](07-risks.md).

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

Unit tests plus Playwright checks, including WCAG AA contrast sampling of
every visible text node in both themes and layout regression at six viewport
widths.
