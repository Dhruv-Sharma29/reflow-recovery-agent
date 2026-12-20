# 06 — Operations

Everything needed to call, configure and deploy Reflow. For a first local run, the
[root README](../README.md) is shorter.

## API

`GET /health/live` (also `/health`) and `GET /health/ready` are public; readiness returns 503 when a database, the data directory or a production secret is missing. All `/api/dashboard/*` routes require an `X-API-Key`
header, with access refused if `API_SECRET_KEY` is empty. Only an explicit `ALLOW_UNAUTHENTICATED_DEVELOPMENT=true` together with `ENVIRONMENT=development` permits a local unauthenticated demo.

Keys come in two tiers, because the frontend's key is public:

- **`API_SECRET_KEY`** (the browser's `VITE_API_KEY`) opens the read routes, synthetic batches, the A/B run, the golden path and `/process` with the mock executor.
- **`OPERATOR_API_KEY`** is server-only. It is the only key for `/reset`, `/run-scheduled`, `/audit/export` and `/process` with `EXECUTOR_MODE=razorpay_test`. Without it those routes return 503, except in development, where `API_SECRET_KEY` stands in.
- The Razorpay webhook uses its signature, not a key.

`/process` and `/golden-path` allow 30 calls a minute per client, the batch routes 5, and at most 2 batches run at once. Past that the API answers 429.

### Recovery

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/dashboard/process` | Process one validated payment event |
| `POST` | `/api/dashboard/run-batch` | Process N fresh synthetic failures and report measured recovery |
| `POST` | `/api/dashboard/run-batch/stream` | The same batch as server-sent events, one frame per case; same 1–500 limit, stops when the client leaves |
| `POST` | `/api/dashboard/golden-path` | Run a fixed below-cap insufficient-funds event |
| `POST` | `/api/dashboard/run-scheduled` | Execute deferred retries whose cooldown has elapsed (`?now=` skips the wait outside production only) |
| `GET` | `/api/dashboard/scheduled` | List scheduled retry jobs |
| `POST` | `/api/dashboard/reset` | Clear recovery state for a clean demo. Never clears audit history. 403 in production |

### Evidence

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/dashboard/run-ab` | Run the same batch twice — with and without the advisor choosing the action — and report the difference |
| `GET` | `/api/dashboard/learned` | Recovery rates measured from the audit log, and fed back to the advisor |
| `GET` | `/api/dashboard/risk` | Revenue-at-risk rollups by merchant, repeat customer, and subscription |
| `GET` | `/api/dashboard/telemetry` | Recovery, fallback, cache, and latency metrics |
| `GET` | `/api/dashboard/audit` | Read the append-only audit records |
| `GET` | `/api/dashboard/metrics` | Request and outcome counters, Prometheus text (operator key) |
| `GET` | `/api/dashboard/audit/verify` | Recompute the audit hash chain now and report where it breaks, if anywhere |
| `GET` | `/api/dashboard/audit/export` | Export the audit log as CSV |

### Integration

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/dashboard/provider` | NIM provider/model status, without exposing the key |
| `GET` | `/api/dashboard/razorpay-check` | Whether a real recovery call would reach Razorpay right now |
| `POST` | `/webhooks/razorpay` | Ingest `payment.failed` and `subscription.*` notifications (`subscription.halted` opens an escalation). Authenticated by HMAC signature, not `X-API-Key` |

Amounts are in the smallest currency unit — paise for INR. A minimal request:

```json
{
  "event_id": "evt_demo_001",
  "razorpay_payment_id": "pay_test_demo_001",
  "merchant_id": "merch_01",
  "customer_id": "cust_001",
  "type": "one_time",
  "amount": 149900,
  "currency": "INR",
  "payment_method": "upi",
  "error_code": "INSUFFICIENT_FUNDS",
  "error_description": "Payment failed due to insufficient funds",
  "failure_category": "unknown",
  "attempt_number": 1,
  "mandate_status": null,
  "timestamp": "2026-09-02T10:00:00Z"
}
```

The submitted `failure_category` is part of the schema but is **never trusted**:
`FailureClassifier` derives the effective category independently. It reads
Razorpay's `error_reason` first: Razorpay's error code is only one of
`BAD_REQUEST_ERROR`, `GATEWAY_ERROR` or `SERVER_ERROR`, and its docs say to
branch on reason and source. An unrecognised reason is `unknown` and escalated.
Events without a reason (the synthetic dataset, manual entry) fall back to the
error code and then the description.

`run-batch` accepts `count` from 1 to 500, `seed=` for a reproducible batch,
`run_scheduler=true` to complete deferred retries before measuring, and
`explain=true` to make live NIM calls per event. Reasoning is advisory and does
not change the metrics, so it is off by default.

`GET /api/dashboard/audit` pages with `?limit=&offset=` and filters with
`?outcome=recovered`; the response carries `count` (this page) and `total`.

## Real Razorpay

A failed payment is terminal at Razorpay: there is no retry endpoint, and
`capture` applies only to already-authorised payments. So every recovery is a
*new* attempt, and the policy action decides which kind:

| Policy action | Razorpay call | Customer |
| --- | --- | --- |
| `scheduled_retry`, `immediate_retry` | `POST /orders` then `POST /payments/create/recurring` | absent |
| reminder, switch method, reauth, resend auth | `POST /payment_links` with `notify` | present |

```dotenv
RAZORPAY_KEY_ID=rzp_test_xxxxxxxx
RAZORPAY_KEY_SECRET=xxxxxxxx
EXECUTOR_MODE=razorpay_test
```

The executor refuses any key id not starting with `rzp_test_`, and re-checks
the amount cap before any request. Supply per-event identifiers through
**Agent → Manual entry → Razorpay identifiers**: charging a mandate needs
`customer_id`, `token_id`, `email` and `contact`; a payment link needs only an
email *or* a phone. Without them the executor reports `not_attempted` rather
than a declined payment — a gap in the integration must never look like a
customer who refused.

Check the wiring with `GET /api/dashboard/razorpay-check`, which distinguishes
missing credentials, a refused live key, rejected credentials, an unreachable
API, and valid-but-still-simulated.

For webhooks, set `RAZORPAY_WEBHOOK_SECRET` (a different value from
`RAZORPAY_KEY_SECRET`) and point the dashboard at
`POST /webhooks/razorpay`. Left empty, the endpoint refuses every request
rather than trusting unsigned input, and a production deployment refuses to start.

## Configuration

Copy `backend/.env.example` to `backend/.env`. It documents every setting;
the ones that change behaviour most:

| Variable | Effect |
| --- | --- |
| `EXECUTOR_MODE` | `mock` (default, offline) or `razorpay_test` |
| `AUTO_RECOVERY_AMOUNT_LIMIT` | Paise. Above this, escalate — never auto-retry. Default `500000` (₹5,000); refused above `1500000` (₹15,000), the RBI/NPCI limit for debits without extra authentication |
| `MODEL_ACTION_CHOICE_MIN_CONFIDENCE` | How sure the advisor must be to beat the policy default. Default `0.7`; raise toward 1.0 for pure deterministic policy |
| `API_SECRET_KEY` | Required for dashboard access; blank keys refuse access by default |
| `OPERATOR_API_KEY` | Server-only key for reset, the scheduler, audit export and live `/process`; unset switches them off outside development |
| `RATE_LIMIT_ENABLED` | Default `true`; per-client limits on `/process`, `/golden-path` and batches |
| `SCHEDULER_INTERVAL_SECONDS` | Default `60`; how often the API runs due scheduled retries. `0` leaves only `/run-scheduled` |
| `ALLOW_UNAUTHENTICATED_DEVELOPMENT` | Default `false`; local opt-in only when `ENVIRONMENT=development` |
| `CORS_ALLOW_ORIGINS` | Exact origins, comma-separated, never a wildcard |
| `NIM_API_KEY` | Optional; without it, reasoning uses the deterministic fallback |
| `RAZORPAY_WEBHOOK_SECRET` | Required for webhook ingestion; empty means refuse everything |
| `AUDIT_HMAC_KEY` | Keys the audit hash chain; required in production. Changing it fails verification of earlier records |

Do not commit `.env` files or credentials. The audit logger recursively redacts
credential-like fields before persistence.

## Deployment

The frontend and API deploy separately, deliberately.

**Frontend → Vercel.** New Project → import the repo → set **Root Directory**
to `frontend`; `frontend/vercel.json` supplies the rest. Add `VITE_API_BASE`
(no trailing slash) and `VITE_API_KEY` **before** building — Vite inlines them
at build time, so changing them later does nothing without a redeploy.

**API → a long-lived container**, *not* Vercel serverless. The audit log and
idempotency ledger are SQLite files, so durable state needs a mounted disk.

`backend/render.yaml` deploys to Render's **free** plan as a native Python
service; `backend/Dockerfile` is for other container hosts and CI's smoke test.
Free services cannot attach a disk and have an ephemeral filesystem
([Render docs](https://render.com/docs/free)), so state is wiped on every
restart and redeploy. That is fine for the mock-executor demo and not for real
money; the blueprint's header explains the paid-disk and Postgres options.

1. New → Blueprint → point at `backend/render.yaml`
2. Set `API_SECRET_KEY` and `RAZORPAY_WEBHOOK_SECRET` (the API will not start in
   production without them; the blueprint generates `AUDIT_HMAC_KEY`, the third
   required value) and optionally `NIM_API_KEY`
3. Set `CORS_ALLOW_ORIGINS` to your Vercel URL

`ENVIRONMENT=production` is set by the blueprint (and is also the default), so
Reset and the scheduler clock override are disabled there. Each Vercel preview
deployment is a **separate origin** and will fail CORS unless added. Render
spins a free service down after 15 minutes idle and documents roughly a minute
to wake, which exceeds the frontend's request timeout, so warm it before demoing.

| Where | Variable | Purpose |
| --- | --- | --- |
| Vercel | `VITE_API_BASE` | Deployed API origin, no trailing slash |
| Vercel | `VITE_API_KEY` | Must match `API_SECRET_KEY`; public, not a secret |
| API | `DATABASE_URL` | `sqlite:////tmp/recovery.db` (ephemeral) on free; a mounted disk path on paid |
| API | `ENVIRONMENT` | `production` (default), `development` or `test` |
| API | `RAZORPAY_WEBHOOK_SECRET` | Required in production |
| API | `AUDIT_HMAC_KEY` | Required in production; the blueprint generates it |
| API | `CORS_ALLOW_ORIGINS` | Comma-separated allowlist |
| API | `API_SECRET_KEY` | Demo tier: protects every dashboard route |
| API | `OPERATOR_API_KEY` | Optional, server-only: operator routes |
| API | `NIM_API_KEY` | Optional |

Any host running a container with a mounted volume works the same way. For true
serverless, `app/audit/store.py` and `app/persistence/store.py` are raw
`sqlite3` and would need porting to Postgres first.
