# Reflow: notes for coding agents

Read [docs/README.md](docs/README.md) before changing architecture. The design record is the
numbered docs in `docs/`; [docs/01-architecture.md](docs/01-architecture.md) has the request path
and [docs/03-safety-properties.md](docs/03-safety-properties.md) what enforces each guarantee.

## The model boundary

The deterministic policy engine (`backend/app/policy/`) is the sole authority on whether money
moves. Nemotron (NVIDIA NIM) may choose between actions policy has already permitted, and move a
delay inside the window policy publishes. It must never:

- authorise a payment action, or add one policy did not permit
- raise a retry count, an amount cap or a rolling cap
- shorten or skip a cooldown, including the 24-hour mandate notice
- suppress or overturn an escalation
- write text a customer reads (customer copy comes from approved templates)

## Safety

- Unknown failures never auto-recover; they escalate.
- Every stop and escalation is written to the audit log.
- Every automated action stays inside policy limits, re-checked in the executor.
- A rule taken from RBI, NPCI or Razorpay cites its source; anything else is a product value
  ([docs/02-policy-and-rules.md](docs/02-policy-and-rules.md)).

## Testing

- Every policy rule and every stopping rule has a test.
- Failure paths matter as much as success paths.
- No hand-typed numbers in the docs: `docs/PITCH.md` is generated and drift-tested.

## Git

- Never commit to `main` directly; use a feature branch and a pull request.
- Never commit secrets. `.env` files are ignored; `backend/.env.example` documents every setting.
