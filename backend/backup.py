"""
Backups of all customer data (customers, statements, payment orders, contact messages).

  * Automatic: while the site runs, a backup is made every BACKUP_EVERY_HOURS (default 24) into
    BACKUP_DIR (default data/backups), keeping the newest BACKUP_KEEP (default 14).
  * Checked: every backup is read back and verified (row counts, and every customer's statement adds
    up to their balance) before it counts as good.
  * Encrypted: if BACKUP_KEY is set, files are encrypted (Fernet: AES with a tamper check), so a stolen
    copy is unreadable. Make a key with:
        python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    Keep the key somewhere safe and separate from the backups: without it they can't be restored.
  * Restore into an empty database: python backend/restore_backup.py <file>

The same format works for SQLite and PostgreSQL, so a backup from one restores into the other.
"""

import glob
import gzip
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import db

log = logging.getLogger("dsl.backup")
IST = timezone(timedelta(hours=5, minutes=30))
FORMAT = "dalal-street-backup"
TABLES = {  # restored in this order, so every row's references already exist
    "users": ["id", "name", "email", "phone", "pin_hash", "created", "last_login", "failed_pins", "locked_until",
              "bank_holder", "bank_name", "bank_last4", "balance", "session_epoch"],
    "orders": ["id", "user_id", "amount", "created", "status", "payment_id"],
    "ledger": ["id", "user_id", "at", "kind", "description", "debit", "credit", "balance", "status", "ref"],
    "messages": ["id", "at", "name", "email", "phone", "topic", "body", "user_id", "ip", "handled"],
}
_started, _run_lock = False, threading.Lock()


class BackupError(Exception):
    pass


def backup_dir():
    d = os.environ.get("BACKUP_DIR") or os.path.join(db.ROOT, "data", "backups")
    os.makedirs(d, exist_ok=True)
    return d


def fernet():
    key = os.environ.get("BACKUP_KEY", "").strip()
    if not key:
        return None
    from cryptography.fernet import Fernet
    try:
        return Fernet(key.encode())
    except ValueError:
        raise BackupError("BACKUP_KEY is not a valid key. Make one with the command in backup.py.")


# ------------------------------------------------------------------ export
def export_data():
    """Read every table from one consistent snapshot."""
    con = db.connect()
    try:
        if con.pg:
            con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            con.raw.execute("BEGIN")  # one read snapshot for all tables
        tables = {}
        for t, cols in TABLES.items():
            rows = con.execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY id").fetchall()
            tables[t] = {"columns": cols, "rows": [[r[c] for c in cols] for r in rows]}
        if not con.pg:
            con.raw.execute("COMMIT")
    finally:
        con.close()
    return {"format": FORMAT, "version": 1, "created": datetime.now(IST).isoformat(timespec="seconds"),
            "database": "postgresql" if db.is_pg() else "sqlite", "tables": tables,
            "counts": {t: len(v["rows"]) for t, v in tables.items()}}


def verify(data):
    """Raise BackupError unless the backup is complete and every balance adds up."""
    if data.get("format") != FORMAT:
        raise BackupError("This file is not a Dalal Street Live backup.")
    for t, cols in TABLES.items():
        tab = data["tables"].get(t)
        if not tab or tab["columns"] != cols or len(tab["rows"]) != data["counts"][t]:
            raise BackupError(f"Table {t} is incomplete in this backup.")
    users = {r[0]: r[12] for r in data["tables"]["users"]["rows"]}  # id -> balance
    running = {}
    for _id, uid, _at, _k, _d, debit, credit, balance, *_ in data["tables"]["ledger"]["rows"]:
        running[uid] = running.get(uid, 0) + credit - debit
        if running[uid] != balance:
            raise BackupError(f"Statement for customer {uid} doesn't add up at line {_id}.")
    for uid, bal in users.items():
        if running.get(uid, 0) != bal:
            raise BackupError(f"Customer {uid}'s balance doesn't match their statement.")
    return data["counts"]


def pack(data):
    blob = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 9)
    f = fernet()
    return (f.encrypt(blob), True) if f else (blob, False)


def unpack(blob):
    if blob[:2] != b"\x1f\x8b":  # not plain gzip: must be encrypted
        f = fernet()
        if not f:
            raise BackupError("This backup is encrypted. Set BACKUP_KEY to the key it was made with.")
        from cryptography.fernet import InvalidToken
        try:
            blob = f.decrypt(blob)
        except InvalidToken:
            raise BackupError("BACKUP_KEY doesn't match this backup (or the file is damaged).")
    return json.loads(gzip.decompress(blob))


# ------------------------------------------------------------- backup files
def make_backup():
    """Write a verified backup file and remove old ones. Returns (path, counts)."""
    with _run_lock:
        data = export_data()
        verify(data)
        blob, encrypted = pack(data)
        counts = verify(unpack(blob))  # read back what will be stored
        name = f"backup-{datetime.now(IST):%Y%m%d-%H%M%S}.json.gz" + (".enc" if encrypted else "")
        path = os.path.join(backup_dir(), name)
        tmp = path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)  # never leave a half-written backup under a real name
        keep = int(os.environ.get("BACKUP_KEEP", 14))
        for old in existing()[keep:]:
            os.remove(old)
        log.info("backup saved %s (%s bytes, encrypted=%s) %s", name, len(blob), encrypted, counts)
        return path, counts


def existing():
    """Backup files, newest first."""
    files = glob.glob(os.path.join(backup_dir(), "backup-*.json.gz*"))
    return sorted((f for f in files if not f.endswith(".part")), key=os.path.getmtime, reverse=True)


def last_backup_age_hours():
    files = existing()
    return (time.time() - os.path.getmtime(files[0])) / 3600 if files else None


# --------------------------------------------------------------- restore
def restore(data, target=None):
    """Insert a verified backup into an empty database (the current one unless target is a URL)."""
    verify(data)
    if target:
        os.environ["DATABASE_URL"] = target
    db.init()
    con = db.connect()
    with con:
        if con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]:
            raise BackupError("The target database already has customers; stopping so nothing is overwritten.")
        for t in TABLES:
            tab = data["tables"][t]
            sql = f"INSERT INTO {t}({', '.join(tab['columns'])}) VALUES({', '.join('?' * len(tab['columns']))})"
            for row in tab["rows"]:
                con.execute(sql, tuple(row))
        if con.pg:
            for t in ("users", "ledger", "messages"):
                con.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), (SELECT COALESCE(MAX(id), 0) + 1 FROM {t}), false)")
    return data["counts"]


# ------------------------------------------------------------- scheduling
def start_scheduler():
    """Background thread: make a backup whenever the newest one is older than BACKUP_EVERY_HOURS."""
    global _started
    hours = float(os.environ.get("BACKUP_EVERY_HOURS", 24) or 0)
    if _started or hours <= 0:
        return
    _started = True

    def loop():
        time.sleep(60)  # let the site finish starting
        while True:
            try:
                age = last_backup_age_hours()
                if age is None or age >= hours:
                    make_backup()
            except Exception:
                log.exception("automatic backup FAILED")
            time.sleep(600)

    threading.Thread(target=loop, name="backups", daemon=True).start()
    log.info("automatic backups every %sh into %s", hours, backup_dir())
