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
   1. Classifier          deterministic rules on the error code.
        │                 The event's self-reported failure_category is
        │                 never trusted as input.
        │
   2. Recommender  (NIM)  advisory. Sees the classification, redacted
        │                 customer history, the permitted-action menu, and
        │                 measured outcomes. Returns a suggestion.
        │
   3. Policy engine       decides. Amount cap, retry limits, global attempt
        │                 cap, cooldown. Publishes permitted_actions.
        │
   3b. Bounded choice     the advisor's suggestion becomes the action ONLY if
        │                 it is already inside permitted_actions, recovery is
        │                 authorised, and confidence ≥ threshold.
        │
   4b. Bounded timing     the advisor may move the cooldown inside a published
        │                 window (0.5×–3× the default). Outside it is
        │                 discarded, never clamped.
        │
   5. Executor            only policy-authorised actions. Durable idempotency
        │                 ledger. Deferred retries are scheduled, not executed.
        │
   6. Outreach            customer contact, only for actions that warrant it.
        │                 A silent rail retry is not contact.
        │
   7. Audit               append-only, hash-chained. (Outreach currently runs after it; see Known gaps.)
```

`action_source` and `delay_source` record whether policy or the model chose,
so the audit trail says who decided what.

---

## Modules

| Path | Responsibility |
|---|---|
| `app/classifier/` | Error code → failure category. Deterministic. |
| `app/recommendation/` | NIM advisory: cause, action, risk, retry timing. |
| `app/policy/` | The authority. Rules, caps, permitted actions, cooldown windows. |
| `app/pipeline/` | Orchestration and the bounded-choice gates. |
| `app/executor/` | Simulated and real execution behind one contract. |
| `app/razorpay/` | Live sandbox executor, webhook ingestion, credential check. |
| `app/outreach/` | Customer contact dispatch. |
| `app/scheduler/` | Deferred retries whose cooldown has elapsed. |
| `app/persistence/` | Idempotency ledger, attempt history, scheduled jobs. |
| `app/audit/` | Append-only hash-chained log, plus outcome aggregation. |
| `app/evaluation/` | Harness: funnel stages, policy-isolation checks. |
| `app/ingestion/` | Seeded synthetic event generation. |

---

## Policy rules

| Cause | Action | Retries | Cooldown | Alternatives |
|---|---|---|---|---|
| `insufficient_funds` | `scheduled_retry` | 2 | 24h | — |
| `expired_card` | `trigger_reauthorization` | 1 | — | — |
| `network_error` | `immediate_retry` | 1 | — | `scheduled_retry` |
| `bank_decline` | `switch_payment_method` | 1 | — | `scheduled_retry` |
| `authentication_failure` | `resend_auth_prompt` | 1 | — | `scheduled_retry` |
| `checkout_abandoned` | `send_checkout_link` | 2 | 1h | `send_payment_reminder` |
| `overdue_receivable` | `send_payment_reminder` | 3 | 72h | — |
| `unknown` | `no_action` | 0 | — | — |

Only three causes offer the advisor a genuine choice. Everywhere else policy is
decisive and there is nothing to decide — which is why the A/B reports its
opportunity ceiling alongside its result.

Above these sit a global attempt cap and an amount limit
(`AUTO_RECOVERY_AMOUNT_LIMIT`, default ₹5,000). Anything above the cap is
escalated for manual handling and never retried automatically.

---

## Safety properties, and what enforces each

| Property | Enforced by |
|---|---|
| The model cannot authorise recovery | `automatic_recovery_allowed` is set by policy only; step 3b cannot touch it |
| The model cannot invent an action | Suggestion must be in `permitted_actions` |
| An unsure model cannot override | `MODEL_ACTION_CHOICE_MIN_CONFIDENCE`, default 0.7 (self-reported, uncalibrated) |
| Amount caps compare like with like | `currency` is `Literal["INR"]`; a non-INR webhook is acknowledged and not acted on |
| Demo controls cannot run in production | `/reset` and `run-scheduled?now=` return 403 when `ENVIRONMENT=production` (the default); demo batches use an isolated in-memory store |
| The webhook authenticates by signature alone | Separate `/webhooks` router without the dashboard key; HMAC-SHA256 over the raw body |
| A replayed event is not executed twice | SHA-256 idempotency key, in-memory cache plus durable ledger. **Not yet race-safe or server-keyed; see Known gaps** |
| High-value payments are never auto-retried | Amount cap in policy, **re-checked independently in the executor** |
| Untrusted input is never believed | The event's own `failure_category` is ignored; the classifier decides |
| The audit trail cannot be quietly edited | Hash chain: each record stores the previous record's hash |
| Audit writes cannot be reversed | The audit module performs `INSERT` only — it has no update or delete path |
| A missing integration is not a decline | Executor returns `not_attempted`, distinct from `failed` |

---

## Persistence

Raw `sqlite3`, no ORM.

- `audit_log` — append-only. `previous_hash` + `record_hash` form the chain.
- `execution_ledger` — idempotency key → outcome. Survives restarts. The key
  still includes client-supplied fields and is written after execution, so
  this does not yet make double-charging impossible (see Known gaps).
- `recovery_attempts` — attempt history. Policy does **not** read it yet: the
  retry cap uses the event's `attempt_number` (see Known gaps).
- `scheduled_jobs` — deferred retries with their eligibility time.

Deployment note: durable state needs a **persistent disk** (a paid Render
plan) or a Postgres port. The free-plan blueprint is ephemeral and suitable
for the mock-executor demo only.

### Known gaps

These guarantees are not yet structural, and are the next work item:

- **Attempt count is client-supplied.** Policy reads `attempt_number` from the
  request; the webhook hard-codes 1, so caps never trigger on live traffic.
  Fix: count from `recovery_attempts` server-side.
- **Idempotency is client-keyed and racy.** `event_id` and `attempt_number`
  are in the key, and the ledger row is written after execution, so two
  concurrent calls can both execute. Fix: server-derived key, UNIQUE
  constraint, reserve-before-execute.
- **Cooldowns are published, not enforced** by policy against the last
  attempt time.
- **Webhook redeliveries rerun the pipeline**: there is no dedup on
  `x-razorpay-event-id`, and `payment.captured` does not cancel pending jobs.
- **Outreach runs after the audit write** and on non-success outcomes.
- **One public credential.** `VITE_API_KEY` ships in the browser bundle and
  equals `API_SECRET_KEY`, which also unlocks `/process` and `/run-ab`.

---

## Frontend

React 19 + Vite + TypeScript, no UI library. Custom five-token design system.
Three views: Overview, Cases, Agent.

Batches stream over SSE (`/run-batch/stream`), one frame per case as the
pipeline finishes it, so a run with live reasoning reads as work in progress
rather than a long silence.

200 unit tests plus 14 Playwright checks, including WCAG AA contrast sampling
of every visible text node in both themes and layout regression at six
viewport widths.
