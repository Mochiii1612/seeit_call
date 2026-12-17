"""A throwaway Callvilo database for one test run, in the laptop's Postgres (dev/compose.yaml).

    with throwaway_database() as urls:
        urls.admin       # superuser, inside the new database (row-level security does not apply)
        urls.dashboard   # the callvilo_dashboard role (it does)

Made from scratch with deploy/db_roles.sql and every migration, and dropped afterwards, so a
test never sees the dev database or another run. Exits with instructions if Postgres is not
running here: the dashboard tests are LOCAL_TESTS in deploy.sh, so a push stops on them.
"""

from __future__ import annotations

import json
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


# Facts that answer the go-live checklist's three questions (dashboard/compose.py FACT_TOPICS).
READY_FACTS = (("services", "We install rooftop systems and service them."),
               ("hours", "Open 9 am to 6 pm, Monday to Saturday; closed on Sunday."),
               ("location", "We are at 12 MG Road, opposite the bus stand."))


def ready_to_go_live(admin_url: str, employee_id: str, *, test_call: bool = True) -> None:
    """What a test's employee needs for its first go-live beyond what the test is about: a fact on what
    the business offers, its hours and its address (each only if it has none on that topic), and, with
    `test_call`, one finished test call in which the owner spoke (compose.TEST_CALL_SECONDS)."""
    with psycopg.connect(admin_url, autocommit=True) as conn:
        ws = conn.execute("SELECT workspace_id FROM employees WHERE id = %s", (employee_id,)).fetchone()[0]
        for topic, text in READY_FACTS:
            conn.execute("INSERT INTO facts (workspace_id, employee_id, topic, text) SELECT %s, %s, %s, %s"
                         " WHERE NOT EXISTS (SELECT 1 FROM facts WHERE employee_id = %s AND topic = %s AND enabled)",
                         (ws, employee_id, topic, text, employee_id, topic))
        if test_call:
            conn.execute(
                "INSERT INTO test_calls (workspace_id, employee_id, token_hash, expires_at, claimed_at, max_seconds,"
                " settings, system_prompt, ended_at, seconds, end_reason, transcript)"
                " VALUES (%s, %s, %s, now(), now() - interval '1 minute', 180, '{}', 'test', now(), 40, 'hung up',"
                " %s)", (ws, employee_id, secrets.token_bytes(32), json.dumps(
                    {"turns": [{"caller": "Hello, are you open on Sunday?", "agent": "We are closed on Sunday."}]})))
