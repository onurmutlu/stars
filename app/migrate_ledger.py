"""Offline, idempotent SQLite payment ledger import. Source is never modified."""
import argparse
import sqlite3
from pathlib import Path
from .postgres_ledger import PostgresLedger
import os

def migrate(source, ledger):
    ledger.migrate()
    with sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        count = 0
        for row in db.execute("SELECT * FROM payments ORDER BY created"):
            # Historical payments must not trigger new deliveries.
            with ledger.connect() as pg:
                result = pg.execute("""INSERT INTO commerce_payments
                    (tenant_id,charge,order_id,user_id,stars,created,expires,recurring)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING charge""",
                    (ledger.tenant_id,row["charge"],row["order_id"],row["user"],row["stars"],
                     row["created"],row["expires"],bool(row["recurring"]))).fetchone()
                count += int(result is not None)
        return count

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("tenant")
    args = parser.parse_args()
    print("Imported payments:", migrate(args.source, PostgresLedger(os.environ["DATABASE_URL"], args.tenant)))
