# 02 — Policy and rules

The policy engine (`backend/app/policy/`) is the sole authority on whether money moves. This doc
is what it decides: the default action per cause, the rules that sit in front of the table, and
the caps above both. Where a rule comes from RBI, NPCI or Razorpay, the source is cited; where it
is Reflow's own choice, it is marked as a product value.

## The action table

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

Five rules sit in front of the table:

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

## Sources

| Rule | Source |
|---|---|
| Classify on `error_reason`, not the error code | Razorpay error-reasons documentation (the code is only `BAD_REQUEST_ERROR`, `GATEWAY_ERROR` or `SERVER_ERROR`); the mapped table and the date it was read are in `backend/app/classifier/engine.py` |
| Subscription failures left to Razorpay until `subscription.halted` | Razorpay Subscriptions documentation (T+1, T+2, T+3 retries) |
| 24-hour pre-debit notice before a mandate debit | RBI E-mandate Framework 2026, clause 6(a) |
| A mandate-debit `payment_declined` is the customer's opt-out | RBI E-mandate Framework 2026, clause 6(c) |
| No unattended debit above ₹15,000 | RBI E-mandate Framework 2026, clause 8(a); NPCI UPI Consolidated Circular, clause 14.13 |
| UPI AutoPay outside 10:00–13:00 and 17:00–21:30 IST | NPCI/UPI/CC/01 v1.0 (18 Sep 2026), clause 12.8 row 5 |
| 2 automated charges per payment, 4 per token in 30 days, 1 message per customer in 24 hours | Product values |
| Receivables ladder T-3, T0, +7, +15, +30 days | Product value, chosen 2026-12-15 |
| ₹5,000 default automatic limit | Product value (`AUTO_RECOVERY_AMOUNT_LIMIT`), capped at the ₹15,000 above |
