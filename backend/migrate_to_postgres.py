"""
Copy customer data from the local SQLite file (data/app.db) into a PostgreSQL database.

    python backend/migrate_to_postgres.py "postgresql://user:password@host:5432/dbname"

or set DATABASE_URL and run without an argument. The target must be empty (no customers yet);
nothing in the SQLite file is changed. Log-in codes in progress are not copied.
"""

import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

TABLES = {  # copied in this order, so every row's references already exist
    "users": ["id", "name", "email", "phone", "pin_hash", "created", "last_login", "failed_pins", "locked_until",
              "bank_holder", "bank_name", "bank_last4", "balance", "session_epoch"],
    "orders": ["id", "user_id", "amount", "created", "status", "payment_id"],
    "ledger": ["id", "user_id", "at", "kind", "description", "debit", "credit", "balance", "status", "ref"],
    "messages": ["id", "at", "name", "email", "phone", "topic", "body", "user_id", "ip", "handled"],
}
IDENTITY = ["users", "ledger", "messages"]


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DATABASE_URL", "")
    if not target.startswith(("postgres://", "postgresql://")):
        sys.exit("Give the PostgreSQL address as an argument or in DATABASE_URL.")
    source = os.environ.get("DB_PATH") or os.path.join(db.ROOT, "data", "app.db")
    if not os.path.exists(source):
        sys.exit(f"No local database at {source}.")

    os.environ["DATABASE_URL"] = target
    db.init()  # create the tables
    src = sqlite3.connect(source)
    src.row_factory = sqlite3.Row
    con = db.connect()
    with con:
        if con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]:
            sys.exit("The PostgreSQL database already has customers; stopping so nothing is overwritten.")
        for table, cols in TABLES.items():
            have = {r["name"] for r in src.execute(f"PRAGMA table_info({table})")}
            use = [c for c in cols if c in have]
            rows = src.execute(f"SELECT {', '.join(use)} FROM {table} ORDER BY id").fetchall()
            sql = f"INSERT INTO {table}({', '.join(use)}) VALUES({', '.join('?' * len(use))})"
            for r in rows:
                con.execute(sql, tuple(r))
            print(f"{table}: {len(rows)} rows")
        for table in IDENTITY:  # next new id continues after the copied ones
            con.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                        f"(SELECT COALESCE(MAX(id), 0) + 1 FROM {table}), false)")
    # Check: every balance must equal its last statement line.
    con = db.connect()
    with con:
        bad = con.execute("SELECT u.id FROM users u JOIN ledger l ON l.id = (SELECT MAX(id) FROM ledger WHERE user_id=u.id) "
                          "WHERE l.balance <> u.balance").fetchall()
    src.close()
    print("Balances check:", "OK" if not bad else f"MISMATCH for user ids {[r['id'] for r in bad]}")


if __name__ == "__main__":
    main()
