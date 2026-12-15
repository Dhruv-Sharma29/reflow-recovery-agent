"""Rolling caps across payments: per card or token, and per customer.

Product values (chosen 2026-12-15, not regulation): at most 4 charges per
instrument per rolling 30 days, at most 1 message per customer per rolling
24 hours. Past either, the action is refused and a person decides.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from app.audit.result import AuditOutcome
from app.audit.store import AuditLogger
from app.classifier.engine import FailureClassifier
from app.escalation.handler import EscalationHandler
from app.escalation.result import EscalationStatus
from app.executor.mock import MockExecutor
from app.executor.result import ExecutionStatus
from app.models.payment_event import FailedTransactionEvent, RazorpayContext
from app.persistence.store import RecoveryStateStore
from app.pipeline.engine import RecoveryPipeline
from app.policy.engine import (
    INSTRUMENT_WINDOW_SECONDS,
    MAX_CHARGES_PER_INSTRUMENT,
    MESSAGE_WINDOW_SECONDS,
    RecoveryPolicyEngine,
)
from app.reasoning.engine import RecoveryReasoner

T0 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)


def _event(n: int, *, code="GATEWAY_ERROR", customer="cust_1", token=None):
    return FailedTransactionEvent(
        event_id=f"evt_roll_{n}", razorpay_payment_id=f"pay_roll_{n}",
        merchant_id="m", customer_id=customer, type="one_time", amount=49_900,
        currency="INR", payment_method="card", error_code=code,
        error_description="x", failure_category="unknown", attempt_number=1,
        mandate_status=None, timestamp=T0,
        razorpay=RazorpayContext(token_id=token) if token else None,
    )


def _execute(executor, event):
    decision = RecoveryPolicyEngine().evaluate(event, FailureClassifier().classify(event))
    return executor.execute(event, decision.model_copy(update={"cooldown_min_seconds": 0}))


def _store(tmp_path):
    return RecoveryStateStore(f"sqlite:///{tmp_path}/ledger.db")


class TestPerInstrument:
    def test_a_fifth_charge_on_one_token_is_refused_for_review(self, tmp_path):
        executor = MockExecutor(state_store=_store(tmp_path))
        results = [
            _execute(executor, _event(n, customer=f"c{n}", token="token_shared"))
            for n in range(MAX_CHARGES_PER_INSTRUMENT + 1)
        ]
        assert [r.executed for r in results] == [True] * MAX_CHARGES_PER_INSTRUMENT + [False]
        assert results[-1].status is ExecutionStatus.REJECTED
        assert results[-1].needs_review is True

    def test_other_tokens_are_unaffected(self, tmp_path):
        executor = MockExecutor(state_store=_store(tmp_path))
        for n in range(MAX_CHARGES_PER_INSTRUMENT):
            _execute(executor, _event(n, customer=f"c{n}", token="token_a"))
        assert _execute(executor, _event(99, customer="c99", token="token_b")).executed

    def test_the_window_rolls(self, tmp_path):
        store = _store(tmp_path)
        for n in range(MAX_CHARGES_PER_INSTRUMENT):
            assert store.reserve_execution(
                idempotency_key=f"k{n}", payment_id=f"p{n}", event_id=f"e{n}",
                action="scheduled_retry", max_executions=2, min_gap_seconds=0,
                now=T0, instrument_id="token_x", max_per_instrument=MAX_CHARGES_PER_INSTRUMENT,
                instrument_window_seconds=INSTRUMENT_WINDOW_SECONDS,
            ) == "reserved"
        args = dict(
            payment_id="p9", event_id="e9", action="scheduled_retry",
            max_executions=2, min_gap_seconds=0, instrument_id="token_x",
            max_per_instrument=MAX_CHARGES_PER_INSTRUMENT,
            instrument_window_seconds=INSTRUMENT_WINDOW_SECONDS,
        )
        assert store.reserve_execution(idempotency_key="k9", now=T0 + timedelta(days=29), **args) == "instrument_cap"
        assert store.reserve_execution(idempotency_key="k10", now=T0 + timedelta(days=31), **args) == "reserved"


class TestPerCustomer:
    def test_a_second_message_inside_24h_is_refused_for_review(self, tmp_path):
        executor = MockExecutor(state_store=_store(tmp_path))
        first = _execute(executor, _event(1, code="CARD_EXPIRED"))
        second = _execute(executor, _event(2, code="CARD_EXPIRED"))
        assert first.executed is True
        assert second.status is ExecutionStatus.REJECTED
        assert second.needs_review is True

    def test_a_charge_does_not_count_as_a_message(self, tmp_path):
        executor = MockExecutor(state_store=_store(tmp_path))
        assert _execute(executor, _event(1, code="GATEWAY_ERROR")).executed
        assert _execute(executor, _event(2, code="CARD_EXPIRED")).executed

    def test_after_24h_the_customer_may_be_messaged_again(self, tmp_path):
        store = _store(tmp_path)
        args = dict(action="trigger_reauthorization", max_executions=2,
                    min_gap_seconds=0, customer_id="cust_1", contact=True,
                    max_messages=1, message_window_seconds=MESSAGE_WINDOW_SECONDS)
        assert store.reserve_execution(idempotency_key="a", payment_id="p1", event_id="e1", now=T0, **args) == "reserved"
        assert store.reserve_execution(idempotency_key="b", payment_id="p2", event_id="e2", now=T0 + timedelta(hours=23), **args) == "message_cap"
        assert store.reserve_execution(idempotency_key="c", payment_id="p3", event_id="e3", now=T0 + timedelta(hours=25), **args) == "reserved"

    def test_unidentified_customers_are_not_grouped(self, tmp_path):
        executor = MockExecutor(state_store=_store(tmp_path))
        assert _execute(executor, _event(1, code="CARD_EXPIRED", customer="unknown")).executed
        assert _execute(executor, _event(2, code="CARD_EXPIRED", customer="unknown")).executed


def test_a_capped_action_reaches_a_person_through_the_pipeline(tmp_path):
    store = _store(tmp_path)
    audit = AuditLogger(database_url=f"sqlite:///{tmp_path}/audit.db")
    pipeline = RecoveryPipeline(
        classifier=FailureClassifier(), policy_engine=RecoveryPolicyEngine(),
        reasoner=RecoveryReasoner(nim_api_key=""),
        executor=MockExecutor(state_store=store),
        escalation_handler=EscalationHandler(), audit_logger=audit,
    )
    pipeline.process(_event(1, code="CARD_EXPIRED"))
    second = pipeline.process(_event(2, code="CARD_EXPIRED"))
    assert second.escalation.status is EscalationStatus.OPEN
    (record,) = [r for r in audit.list_records(limit=None) if r.event_id == "evt_roll_2"]
    assert record.final_outcome is AuditOutcome.ESCALATED


def test_the_per_payment_cap_also_reaches_a_person(tmp_path):
    """Before, a refusal at the payment cap was recorded and nobody was told."""
    executor = MockExecutor(state_store=_store(tmp_path))
    results = []
    for n in range(3):
        event = _event(0, customer=f"c{n}").model_copy(update={"event_id": f"evt_cap_{n}"})
        results.append(_execute(executor, event))
    assert results[-1].status is ExecutionStatus.REJECTED
    assert results[-1].needs_review is True


def test_an_older_ledger_gains_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE execution_ledger (idempotency_key TEXT PRIMARY KEY, "
        "payment_id TEXT NOT NULL, event_id TEXT NOT NULL, action TEXT NOT NULL, "
        "status TEXT NOT NULL, execution_id TEXT, executed INTEGER NOT NULL, "
        "recorded_at TEXT NOT NULL)"
    )
    connection.commit()
    connection.close()
    RecoveryStateStore(f"sqlite:///{path}")
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(execution_ledger)")}
    assert {"customer_id", "instrument_id", "contact"} <= columns
