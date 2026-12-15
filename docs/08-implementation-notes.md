# 08 — Implementation notes

Where building Reflow needed a product decision rather than an engineering one, and what was
left out on purpose. Decisions are dated; the reasoning is kept so a later change can argue with
it rather than rediscover it.

## Product decisions (2026-12-15)

| Question | Decision | Why |
|---|---|---|
| Rolling caps | 4 charges per card or token in 30 days; 1 message per customer in 24 hours | Caps on the instrument and the person, not only the transaction, so a customer with several failed invoices is not hammered. Product values, not regulation ([02](02-policy-and-rules.md)) |
| Receivables | Full ladder anchored to `due_date`: T-3, T0, +7, +15, +30 days, then a person; reminders exempt from the charge caps | Reminders ask rather than debit. Missed rungs are skipped, so a late invoice gets one reminder, not a burst |
| Checkout abandonment | A nudge after one hour, a second 24 hours after the first | Keeps the second nudge inside the one-message-per-day cap rather than having it refused |
| Baselines | B0–B6 over 30 Latin-hypercube worlds | Enough worlds for a bootstrap interval; every arm on identical events ([05](05-evaluation.md)) |
| Advisor in evaluation | Run without NIM | No live-model cost or key in CI. Consequence: B5 equals B3 and the advisor's value is unmeasured ([07](07-risks.md) R3) |
| Pitch | Safety plus honest evidence | Lead with what is enforced and tested; show the simulation, including the arms that beat policy |
| Observability | Standard library only | JSON logs with a request id and Prometheus-text counters need no new dependency |
| README numbers | CI badge, no typed test counts | Counts go stale when a test is added; CI shows them per job |

## Skipped on purpose

| Item | Reason |
|---|---|
| Matching `payment.captured` to a scheduled job | The job stores the failed payment's id, not the created link or debit; needs that id persisted and live test-mode traffic to verify ([07](07-risks.md) R6) |
| Cancelling receivable reminders on payment | No live receivables source to listen to |
| Holding merchant-run eMandate debits for the previous debit's status | eMandate is not a modelled payment method (UPI, card and netbanking only) |
| Calibrating the 0.7 confidence gate | Needs live-model outcomes |
| A planted-signal test for the advisor, recorded LLM replies | Both need a live model |
| Exploration in production | Randomising how customers are treated is a product and ethics decision, not a default |
| Switching the live demo executor to the `World` | The demo shows the pipeline running; every evaluation number already comes from the `World` |
| A different amount distribution | No source for real failed-payment amounts; uniform ₹50–₹25,000 stays and its effect is stated ([04](04-dataset-card.md)) |
| Operator override buttons | A person executing past policy would undo the guarantee |
| TanStack Query in the frontend | No new dependency; the stream client already handles cancel, timeouts and fallback |
| ESLint | New frontend dependencies, not approved |
| Digest-pinning the Docker base image | Without automation to refresh it, a pin freezes security patches; Dependabot updates the tag instead |
| A demo batch keeping its pending retries | By design: demo batches use a throwaway store, and the UI says so |

## Where the build departed from the first plan

- **Classification moved from the error code to `error_reason`.** Razorpay's error code is only one
  of three values; its docs say to branch on reason and source. The synthetic data was regenerated
  in that shape.
- **The simulator was replaced.** The first one was a single table written by the policy's author,
  with every policy default given the higher rate, scored against the classifier's guess rather
  than the true cause. The `World` model replaced it, and the old "69%" A/B claim was removed from
  the pitch.
- **Attempt counts moved to the server.** The request's `attempt_number` is no longer trusted; the
  pipeline takes the larger of it and the ledger's count.
- **The held-out slice was regenerated from disjoint pools** after a split of one list was found to
  share most customers and every merchant with the development set.
