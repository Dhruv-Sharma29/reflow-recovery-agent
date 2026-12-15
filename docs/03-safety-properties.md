# 03 — Safety properties

Each row is a property Reflow claims and the mechanism that enforces it. A property without a
mechanism is not on this list; one that holds only partly says so here or in [07](07-risks.md).
Step numbers refer to the request path in [01](01-architecture.md).

## Properties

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

## Property tests

`backend/tests/test_properties.py` checks four of these rows over generated inputs
(hundreds of seeded cases each): the per-payment cap through the executor and
through the pipeline, the advisor staying inside policy, and the amount cap.
Each property fails against the code before these guards existed.
