"""A throwaway Callvilo database for one test run, in the laptop's Postgres (dev/compose.yaml).

    with throwaway_database() as urls:
        urls.admin       # superuser, inside the new database (row-level security does not apply)
        urls.dashboard   # the callvilo_dashboard role (it does)

Made from scratch with deploy/db_roles.sql and every migration, and dropped afterwards, so a
test never sees the dev database or another run. Exits with instructions if Postgres is not
running here: the dashboard tests are LOCAL_TESTS in deploy.sh, so a push stops on them.
"""

from __future__ import annotations

import os
import secrets
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg

from dashboard.migrate import migrate

ROOT = Path(__file__).resolve().parent.parent
SERVER = os.getenv("TEST_POSTGRES", "postgresql://postgres@127.0.0.1:55432")


@dataclass(frozen=True)
class Urls:
    admin: str
    dashboard: str
    agent: str
    name: str


@contextmanager
def throwaway_database():
    name = f"callvilo_test_{secrets.token_hex(4)}"
    try:
        admin = psycopg.connect(f"{SERVER}/postgres", autocommit=True, connect_timeout=3)
    except psycopg.OperationalError:
        print("No Postgres on 127.0.0.1:55432. Start the laptop's one first:\n"
              "    docker compose -f dev/compose.yaml up -d --wait", file=sys.stderr)
        sys.exit(1)
    with admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(f"{SERVER}/{name}", autocommit=True) as conn:
            conn.execute((ROOT / "deploy" / "db_roles.sql").read_text(encoding="utf-8"))
        migrate(f"{SERVER}/{name}", log=lambda *_: None)
        base = SERVER.split("://", 1)[1].split("@", 1)[-1]
        yield Urls(admin=f"{SERVER}/{name}", dashboard=f"postgresql://callvilo_dashboard@{base}/{name}",
                   agent=f"postgresql://callvilo_agent@{base}/{name}", name=name)
    finally:
        with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
