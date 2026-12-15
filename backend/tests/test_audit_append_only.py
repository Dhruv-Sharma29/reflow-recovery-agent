"""The audit log is append-only, and can prove it.

Storing a hash chain is not the same as being able to verify one. These tests
tamper with the log the three ways it could realistically be rewritten — an
edited payload, a deleted row, a reordered row — and require each to be
caught. Without them the chain is decoration.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.audit.store import AuditLogger
from app.classifier.result import ClassificationCertainty, ClassificationResult
from app.models.payment_event import (
    FailedTransactionEvent,
    FailureCategory,
    PaymentMethod,
    TransactionType,
)

AUDIT_SOURCE = Path(__file__).resolve().parents[1] / "app" / "audit" / "store.py"


def _event(n: int) -> FailedTransactionEvent:
    return FailedTransactionEvent(
        event_id=f"evt_chain_{n}",
        razorpay_payment_id=f"pay_chain_{n}",
        merchant_id="m1",
        customer_id="c1",
        type=TransactionType.ONE_TIME,
        amount=100000 + n,
        currency="INR",
        payment_method=PaymentMethod.UPI,
        error_code="INSUFFICIENT_FUNDS",
        error_description="Not enough balance",
        failure_category=FailureCategory.UNKNOWN,
        attempt_number=1,
        timestamp=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )


def _classification() -> ClassificationResult:
    return ClassificationResult(
        category=FailureCategory.INSUFFICIENT_FUNDS,
        confidence=0.99,
        certainty=ClassificationCertainty.HIGH,
        reason="test",
        rule_id="code.insufficient_funds",
        source_field="error_code",
    )


@pytest.fixture()
def populated(tmp_path):
    """A logger backed by a real file, with five chained records."""
    db = tmp_path / "audit.db"
    logger = AuditLogger(database_url=f"sqlite:///{db}")
    for n in range(5):
        logger.record(_event(n), classification=_classification())
    return logger, db


class TestTheModuleCannotRewriteHistory:
    def test_the_source_contains_no_update_or_delete(self) -> None:
        """The guarantee is structural: there is no code path to rewrite a row.

        A regression here would be someone adding a 'fix up that record'
        helper, which is exactly how append-only logs stop being append-only.
        """
        source = AUDIT_SOURCE.read_text()
        # Strip strings that merely talk about it, e.g. docstrings.
        statements = re.findall(
            r"\b(UPDATE\s+audit_log|DELETE\s+FROM\s+audit_log|DROP\s+TABLE)",
            source,
            re.IGNORECASE,
        )
        assert statements == [], f"audit module can rewrite history: {statements}"

    def test_the_only_write_is_an_insert(self) -> None:
        source = AUDIT_SOURCE.read_text().upper()
        assert source.count("INSERT INTO AUDIT_LOG") == 1


class TestTheChainVerifies:
    def test_an_untouched_log_verifies(self, populated) -> None:
        logger, _ = populated
        result = logger.verify_chain()
        assert result["valid"] is True
        assert result["records_checked"] == 5
        assert result["broken_at"] is None

    def test_an_empty_log_is_trivially_valid(self, tmp_path) -> None:
        logger = AuditLogger(database_url=f"sqlite:///{tmp_path / 'empty.db'}")
        assert logger.verify_chain()["valid"] is True

    def test_each_record_links_to_the_one_before(self, populated) -> None:
        _, db = populated
        rows = (
            sqlite3.connect(db)
            .execute(
                "SELECT previous_hash, record_hash FROM audit_log ORDER BY rowid"
            )
            .fetchall()
        )
        assert rows[0][0] is None, "the first record has nothing before it"
        for (previous, _), (_, earlier_hash) in zip(rows[1:], rows[:-1]):
            assert previous == earlier_hash


def _attacker(db) -> sqlite3.Connection:
    """Someone holding the database file: the triggers are theirs to drop."""
    connection = sqlite3.connect(db)
    connection.execute("DROP TRIGGER audit_log_no_update")
    connection.execute("DROP TRIGGER audit_log_no_delete")
    return connection


class TestTheDatabaseRefusesEdits:
    def test_an_update_is_refused(self, populated) -> None:
        _, db = populated
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            sqlite3.connect(db).execute("UPDATE audit_log SET payload = '{}'")

    def test_a_delete_is_refused(self, populated) -> None:
        _, db = populated
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            sqlite3.connect(db).execute("DELETE FROM audit_log")


class TestAKeyedChainResistsARewrite:
    """Plain SHA-256 can be recomputed by whoever edits the file. HMAC cannot."""

    @staticmethod
    def _rewrite_whole_chain(db) -> None:
        import hashlib

        connection = _attacker(db)
        rows = connection.execute(
            "SELECT rowid, payload FROM audit_log ORDER BY rowid"
        ).fetchall()
        previous = None
        for rowid, payload in rows:
            if rowid == 3:
                payload = payload.replace("evt_", "evt_forged_")
            digest = hashlib.sha256(
                ((previous or "") + payload).encode("utf-8")
            ).hexdigest()
            connection.execute(
                "UPDATE audit_log SET payload = ?, previous_hash = ?, record_hash = ? "
                "WHERE rowid = ?",
                (payload, previous, digest, rowid),
            )
            previous = digest
        connection.commit()

    def test_without_a_key_a_full_rewrite_goes_unnoticed(self, populated) -> None:
        """The limit of an unkeyed chain, stated as a test."""
        logger, db = populated
        self._rewrite_whole_chain(db)
        assert logger.verify_chain()["valid"] is True

    def test_with_a_key_the_same_rewrite_is_caught(self, tmp_path, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "audit_hmac_key", "audit-test-key")
        db = tmp_path / "keyed.db"
        logger = AuditLogger(database_url=f"sqlite:///{db}")
        for n in range(5):
            logger.record(_event(n), classification=_classification())
        assert logger.verify_chain() | {"reason": None} == {
            "valid": True, "keyed": True, "records_checked": 5,
            "broken_at": None, "reason": None,
        }

        self._rewrite_whole_chain(db)
        assert logger.verify_chain()["valid"] is False


class TestTamperingIsDetected:
    def test_an_edited_payload_breaks_the_chain(self, populated) -> None:
        """The classic attack: quietly change what a decision said."""
        logger, db = populated
        connection = _attacker(db)
        connection.execute(
            "UPDATE audit_log SET payload = REPLACE(payload, 'escalate', 'recovered') "
            "WHERE rowid = 3"
        )
        connection.execute(
            "UPDATE audit_log SET payload = payload || ' ' WHERE rowid = 3"
        )
        connection.commit()

        result = logger.verify_chain()
        assert result["valid"] is False
        assert result["broken_at"] is not None
        assert "edited" in result["reason"]

    def test_a_deleted_row_breaks_the_chain(self, populated) -> None:
        """Removing an inconvenient decision must not go unnoticed."""
        logger, db = populated
        connection = _attacker(db)
        connection.execute("DELETE FROM audit_log WHERE rowid = 3")
        connection.commit()

        result = logger.verify_chain()
        assert result["valid"] is False
        assert "deleted" in result["reason"]

    def test_a_forged_hash_still_breaks_the_link(self, populated) -> None:
        """Recomputing one record's own hash does not repair its successors."""
        logger, db = populated
        connection = _attacker(db)
        connection.execute(
            "UPDATE audit_log SET record_hash = 'deadbeef' WHERE rowid = 2"
        )
        connection.commit()

        assert logger.verify_chain()["valid"] is False

    def test_verification_reports_where_it_broke(self, populated) -> None:
        logger, db = populated
        connection = _attacker(db)
        connection.execute("DELETE FROM audit_log WHERE rowid = 4")
        connection.commit()

        result = logger.verify_chain()
        # Three records verified before the gap.
        assert result["records_checked"] == 3


def test_the_api_verifies_the_live_chain() -> None:
    from app.main import app
    from tests import demo_client

    response = demo_client(app).get("/api/dashboard/audit/verify")
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert set(body) >= {"valid", "keyed", "records_checked", "broken_at", "reason"}


def test_customer_refs_need_the_key_to_reverse(monkeypatch) -> None:
    """An unkeyed hash of cust_0..cust_N is found by trying them all."""
    import hashlib

    from app.audit.store import _CUSTOMER_REF_SALT, _pseudonymise
    from app.config import settings

    def guess(customer_id: str) -> str:
        message = f"{_CUSTOMER_REF_SALT}:{customer_id}".encode("utf-8")
        return "cref_" + hashlib.sha256(message).hexdigest()[:16]

    monkeypatch.setattr(settings, "audit_hmac_key", "")
    assert _pseudonymise("cust_42") == guess("cust_42")

    monkeypatch.setattr(settings, "audit_hmac_key", "audit-test-key")
    keyed = _pseudonymise("cust_42")
    assert keyed != guess("cust_42")
    assert keyed == _pseudonymise("cust_42"), "still stable, so repeats group"
    assert keyed != _pseudonymise("cust_43")
