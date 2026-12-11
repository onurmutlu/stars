import os
import uuid
import pytest
from app.postgres_ledger import PostgresLedger

@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="PostgreSQL integration DSN required")
def test_tenant_isolation_and_duplicate_charge():
    dsn = os.environ["TEST_DATABASE_URL"]
    a = PostgresLedger(dsn, uuid.uuid4().hex[:16])
    b = PostgresLedger(dsn, uuid.uuid4().hex[:16])
    a.migrate()
    b.migrate()
    charge = uuid.uuid4().hex
    assert a.record(charge, "order", 12345678901, 1, 123.0)
    assert not a.record(charge, "order", 12345678901, 1, 123.0)
    assert b.payment(charge) is None
    assert b.record(charge, "other", 12345678902, 2, 123.0)
    assert a.payment(charge)["stars"] == 1
    assert b.payment(charge)["stars"] == 2
    with a.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM commerce_outbox WHERE tenant_id=%s AND charge=%s", (a.tenant_id,charge)).fetchone()["n"] == 1
