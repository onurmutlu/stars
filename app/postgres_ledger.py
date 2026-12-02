"""Opt-in PostgreSQL payment ledger foundation; not a replacement for Store."""
from contextlib import contextmanager
import re

class PostgresLedger:
    def __init__(self, dsn: str, tenant_id: str):
        import psycopg
        from psycopg.rows import dict_row
        if not re.fullmatch(r"[a-f0-9]{16}", tenant_id):
            raise ValueError("Invalid tenant identifier")
        self.dsn, self.tenant_id = dsn, tenant_id
        self.connect = lambda: psycopg.connect(dsn, row_factory=dict_row)

    def migrate(self):
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(78123901)")
            db.execute("""CREATE TABLE IF NOT EXISTS commerce_schema_versions(
                version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())""")
            db.execute("""CREATE TABLE IF NOT EXISTS commerce_payments(
                tenant_id TEXT NOT NULL, charge TEXT NOT NULL, order_id TEXT NOT NULL,
                user_id BIGINT NOT NULL, stars BIGINT NOT NULL CHECK(stars >= 0),
                created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION,
                recurring BOOLEAN NOT NULL, PRIMARY KEY(tenant_id, charge))""")
            db.execute("""CREATE TABLE IF NOT EXISTS commerce_outbox(
                tenant_id TEXT NOT NULL, charge TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, available_at TIMESTAMPTZ DEFAULT now(),
                processed_at TIMESTAMPTZ, PRIMARY KEY(tenant_id, charge),
                FOREIGN KEY(tenant_id, charge) REFERENCES commerce_payments(tenant_id, charge))""")
            db.execute("INSERT INTO commerce_schema_versions(version) VALUES(1) ON CONFLICT DO NOTHING")

    def record(self, charge, order_id, user_id, stars, created, expires=None, recurring=False):
        with self.connect() as db:
            row = db.execute("""INSERT INTO commerce_payments
                (tenant_id,charge,order_id,user_id,stars,created,expires,recurring)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING RETURNING charge""",
                (self.tenant_id,charge,order_id,user_id,stars,created,expires,recurring)).fetchone()
            if row is None:
                return False
            db.execute("INSERT INTO commerce_outbox(tenant_id,charge) VALUES(%s,%s)",
                       (self.tenant_id,charge))
            return True

    def payment(self, charge):
        with self.connect() as db:
            return db.execute("SELECT * FROM commerce_payments WHERE tenant_id=%s AND charge=%s",
                              (self.tenant_id,charge)).fetchone()
