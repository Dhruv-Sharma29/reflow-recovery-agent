"""Phase A: durable recovery-state store + persistent executor idempotency."""

from __future__ import annotations

from datetime import datetime, timezone

from app.classifier.engine import FailureClassifier
from app.executor.mock import MockExecutor
from app.executor.result import ExecutionStatus
from app.models.payment_event import (
    FailedTransactionEvent,
    FailureCategory,
    PaymentMethod,
    TransactionType,
)
from app.persistence.store import RecoveryStateStore
from app.policy.engine import RecoveryPolicyEngine


def _event() -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id="evt_p1",
        razorpay_payment_id="pay_p1",
        merchant_id="m",
        customer_id="c",
        type=TransactionType.ONE_TIME,
        amount=149900,
        currency="INR",
        payment_method=PaymentMethod.UPI,
        error_code="INSUFFICIENT_FUNDS",
        error_description="insufficient balance",
        failure_category=FailureCategory.INSUFFICIENT_FUNDS,
        attempt_number=1,
        mandate_status=None,
        timestamp=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )


def _url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'state.db'}"


class TestStateStore:
    def test_ledger_persists_across_instances(self, tmp_path):
        url = _url(tmp_path)
        s1 = RecoveryStateStore(url)
        s1.record_execution(
            idempotency_key="k1", payment_id="pay_p1", event_id="evt_p1",
            action="scheduled_retry", status="success", execution_id="ex1", executed=True,
        )
        s1.close()

        s2 = RecoveryStateStore(url)  # simulates a restart
        row = s2.get_execution("k1")
        assert row is not None
        assert row["execution_id"] == "ex1"
        assert row["executed"] is True

    def test_attempt_count_and_next(self, tmp_path):
        store = RecoveryStateStore(_url(tmp_path))
        for i in range(3):
            assert _reserve(store, f"k{i}", max_executions=5) == "reserved"
        assert store.count_attempts("pay_p1") == 3
        assert store.next_attempt_number("pay_p1") == 4
        assert store.count_attempts("pay_other") == 0


def _reserve(store, key, *, payment_id="pay_p1", max_executions=2,
             min_gap_seconds=0, now=None):
    return store.reserve_execution(
        idempotency_key=key, payment_id=payment_id, event_id=f"evt_{key}",
        action="immediate_retry", max_executions=max_executions,
        min_gap_seconds=min_gap_seconds, now=now,
    )


class TestReservation:
    """The ledger claims a key before anything executes."""

    def test_a_key_is_claimed_once(self, tmp_path):
        store = RecoveryStateStore(_url(tmp_path))
        assert _reserve(store, "k") == "reserved"
        assert _reserve(store, "k") == "duplicate"

    def test_the_claim_survives_a_restart(self, tmp_path):
        assert _reserve(RecoveryStateStore(_url(tmp_path)), "k") == "reserved"
        assert _reserve(RecoveryStateStore(_url(tmp_path)), "k") == "duplicate"

    def test_a_payment_cannot_pass_the_cap_under_new_keys(self, tmp_path):
        store = RecoveryStateStore(_url(tmp_path))
        assert _reserve(store, "a") == "reserved"
        assert _reserve(store, "b") == "reserved"
        assert _reserve(store, "c") == "cap"
        assert _reserve(store, "d", payment_id="pay_other") == "reserved"

    def test_a_second_attempt_inside_the_cooldown_is_refused(self, tmp_path):
        from datetime import datetime, timedelta, timezone

        store = RecoveryStateStore(_url(tmp_path))
        t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
        assert _reserve(store, "a", min_gap_seconds=3600, now=t0) == "reserved"
        assert _reserve(store, "b", min_gap_seconds=3600,
                        now=t0 + timedelta(minutes=59)) == "cooldown"
        assert _reserve(store, "c", min_gap_seconds=3600,
                        now=t0 + timedelta(hours=1)) == "reserved"

    def test_finish_records_the_outcome(self, tmp_path):
        store = RecoveryStateStore(_url(tmp_path))
        _reserve(store, "k")
        assert store.get_execution("k")["status"] == "in_progress"
        store.finish_execution(idempotency_key="k", status="success",
                               execution_id="ex1", executed=True)
        row = store.get_execution("k")
        assert (row["status"], row["execution_id"], row["executed"]) == (
            "success", "ex1", True)


class TestDurableExecutorIdempotency:
    def test_duplicate_prevented_across_restart(self, tmp_path):
        url = _url(tmp_path)
        event = _event()
        decision = RecoveryPolicyEngine().evaluate(
            event, FailureClassifier().classify(event)
        )
        assert decision.automatic_recovery_allowed is True

        # First executor executes the action.
        store_a = RecoveryStateStore(url)
        result1 = MockExecutor(state_store=store_a).execute(event, decision)
        assert result1.status == ExecutionStatus.SUCCESS
        store_a.close()

        # A fresh executor + fresh store on the SAME db (simulated restart)
        # must refuse to execute the same action again.
        store_b = RecoveryStateStore(url)
        result2 = MockExecutor(state_store=store_b).execute(event, decision)
        assert result2.status == ExecutionStatus.DUPLICATE
        assert result2.executed is False

    def test_no_store_still_works_in_memory(self):
        event = _event()
        decision = RecoveryPolicyEngine().evaluate(
            event, FailureClassifier().classify(event)
        )
        ex = MockExecutor()  # no durable store
        assert ex.execute(event, decision).status == ExecutionStatus.SUCCESS
        # same instance still dedupes in-memory
        assert ex.execute(event, decision).status == ExecutionStatus.DUPLICATE


class TestExecutionInvariants:
    """Properties that must hold whatever the client puts in the event."""

    @staticmethod
    def _decision(event, **update):
        decision = RecoveryPolicyEngine().evaluate(
            event, FailureClassifier().classify(event)
        )
        return decision.model_copy(update=update)

    def test_concurrent_execute_of_one_event_succeeds_once(self, tmp_path):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        class SlowExecutor(MockExecutor):
            calls = 0
            lock = threading.Lock()

            def _do_execute(self, **kwargs):
                with self.lock:
                    SlowExecutor.calls += 1
                time.sleep(0.05)  # a gateway round trip
                return super()._do_execute(**kwargs)

        event = _event()
        decision = self._decision(event)
        ex = SlowExecutor(state_store=RecoveryStateStore(_url(tmp_path)))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: ex.execute(event, decision), range(8)))

        statuses = [r.status for r in results]
        assert statuses.count(ExecutionStatus.SUCCESS) == 1
        assert statuses.count(ExecutionStatus.DUPLICATE) == 7
        assert SlowExecutor.calls == 1

    def test_new_event_ids_cannot_pass_the_cap(self, tmp_path):
        ex = MockExecutor(state_store=RecoveryStateStore(_url(tmp_path)))
        results = []
        for i in range(5):
            event = _event().model_copy(update={"event_id": f"evt_new_{i}"})
            results.append(ex.execute(event, self._decision(event, cooldown_min_seconds=0)))
        assert sum(r.executed for r in results) == 2
        assert results[-1].status == ExecutionStatus.REJECTED

    def test_a_second_event_inside_the_cooldown_is_refused(self, tmp_path):
        ex = MockExecutor(state_store=RecoveryStateStore(_url(tmp_path)))
        first, second = (
            _event().model_copy(update={"event_id": f"evt_cd_{i}"}) for i in range(2)
        )
        assert ex.execute(first, self._decision(first, cooldown_min_seconds=3600)).executed
        refused = ex.execute(second, self._decision(second, cooldown_min_seconds=3600))
        assert refused.status == ExecutionStatus.REJECTED
        assert "cooldown" in refused.reason

    def test_an_unavailable_ledger_executes_nothing(self, tmp_path):
        store = RecoveryStateStore(_url(tmp_path))
        store.close()
        result = MockExecutor(state_store=store).execute(_event(), self._decision(_event()))
        assert result.status == ExecutionStatus.FAILED
        assert result.executed is False

    def test_resending_attempt_one_does_not_reset_the_count(self, tmp_path):
        from app.audit.store import AuditLogger
        from app.escalation.handler import EscalationHandler
        from app.pipeline.engine import RecoveryPipeline
        from app.reasoning.engine import RecoveryReasoner

        store = RecoveryStateStore(_url(tmp_path))
        pipeline = RecoveryPipeline(
            classifier=FailureClassifier(),
            policy_engine=RecoveryPolicyEngine(),
            reasoner=RecoveryReasoner(nim_api_key=""),
            executor=MockExecutor(state_store=store),
            escalation_handler=EscalationHandler(),
            audit_logger=AuditLogger(database_url="sqlite:///:memory:"),
            state_store=store,
        )
        executed = 0
        for i in range(5):
            # A gateway error retries immediately, so nothing is deferred.
            event = _event().model_copy(update={
                "event_id": f"evt_replay_{i}", "error_code": "GATEWAY_ERROR",
                "error_description": "gateway timeout", "attempt_number": 1,
            })
            result = pipeline.process(event)
            executed += bool(result.execution and result.execution.executed)
        # Network errors allow one retry. The client said attempt 1 every
        # time; the server's count is what the policy saw.
        assert executed == 1
        assert result.policy_decision.automatic_recovery_allowed is False
        assert result.policy_decision.rule_id in {
            "policy.network_error.retry_limit_exhausted",
            "policy.guard.global_attempt_cap",
        }
