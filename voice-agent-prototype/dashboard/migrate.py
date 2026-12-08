"""Applies dashboard/migrations/NNNN_*.sql to the Callvilo database, oldest first, once each.

    MIGRATE_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/callvilo  venv/bin/python -m dashboard.migrate

It connects as a superuser (on the server: the postgres user over the local socket, run by
./deploy.sh push) and works as callvilo_owner, so every table belongs to that role. Each file
runs in its own transaction and is recorded in schema_migrations with its SHA-256; a file
changed after it was applied stops the run, because the database no longer matches it.

The agent keeps running while a push migrates, so a migration must only add: new tables,
new nullable or defaulted columns, new indexes. Renames and drops wait until no running code
uses the old name.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import psycopg

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
LOCK_KEY = 7_316_042  # pg_advisory_lock: one migrator at a time


class MigrationError(RuntimeError):
    pass


def files() -> list[Path]:
    found = sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    numbers = [p.name[:4] for p in found]
    if len(set(numbers)) != len(numbers):
        raise MigrationError(f"two migrations share a number: {numbers}")
    return found


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def migrate(admin_url: str, *, log=print) -> list[str]:
    """Apply what is missing; returns the names applied (none when up to date)."""
    applied_now = []
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            conn.execute("SET ROLE callvilo_owner")
            conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, "
                         "sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            done = dict(conn.execute("SELECT name, sha256 FROM schema_migrations").fetchall())
            for path in files():
                if path.name in done:
                    if done[path.name] != checksum(path):
                        raise MigrationError(f"{path.name} was changed after it was applied; "
                                             "add a new migration instead")
                    continue
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)",
                                 (path.name, checksum(path)))
                log(f"  applied {path.name}")
                applied_now.append(path.name)
        finally:
            conn.execute("RESET ROLE")
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    return applied_now


def main() -> int:
    url = os.getenv("MIGRATE_DATABASE_URL")
    if not url:
        print("set MIGRATE_DATABASE_URL to a superuser connection to the callvilo database", file=sys.stderr)
        return 2
    try:
        applied = migrate(url)
    except (MigrationError, psycopg.Error) as exc:
        print(f"  migration FAILED, nothing after it was applied: {exc}", file=sys.stderr)
        return 1
    print(f"  database schema up to date ({len(applied)} migration(s) applied now)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
