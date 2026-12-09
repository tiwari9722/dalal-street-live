"""
Restore a backup into an EMPTY database.

    python backend/restore_backup.py data/backups/backup-20261210-020000.json.gz.enc
    python backend/restore_backup.py <file> --to "postgresql://user:password@host:5432/dbname"
    python backend/restore_backup.py <file> --check      (only verify the file, change nothing)

Without --to it restores into the database the site uses (DATABASE_URL, or data/app.db).
Encrypted backups need BACKUP_KEY (read from .env). It refuses to touch a database that already has
customers: to replace one, rename data/app.db (or use a new PostgreSQL database) first.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accounts  # noqa: E402  (for load_env)
import backup  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file")
    p.add_argument("--to", help="PostgreSQL address to restore into")
    p.add_argument("--check", action="store_true", help="only verify the backup")
    a = p.parse_args()
    accounts.load_env()
    try:
        with open(a.file, "rb") as fh:
            data = backup.unpack(fh.read())
        counts = backup.verify(data)
        print(f"Backup from {data['created']} ({data['database']}) is complete and balances add up: {counts}")
        if a.check:
            return
        counts = backup.restore(data, a.to)
        print(f"Restored: {counts}")
    except backup.BackupError as e:
        sys.exit(f"Stopped: {e}")


if __name__ == "__main__":
    main()
