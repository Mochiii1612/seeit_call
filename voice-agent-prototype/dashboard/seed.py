"""The Example Solar workspace, for trying the dashboard on a laptop (dev/run_dashboard.sh).
Never run on the server: there, workspaces are made by their owners signing up. Safe to run again.

    MIGRATE_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/callvilo \
        venv/bin/python -m dashboard.seed [--owner +919800000000] [--owner-email you@example.com]

--owner makes that mobile number the workspace's owner, so it can sign in with a code and see
it. --owner-email does the same for an email address: "Continue with Google" with that
(verified) address is linked to this user the first time. Runs as
a superuser (like migrate.py), because no workspace exists yet for row-level security to
admit it to. Made-up data only: no real business's details belong in tracked files.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid

import psycopg

from dashboard.auth import normalize_phone

EXAMPLE_WORKSPACE_ID = uuid.UUID("5e1a7000-0000-4000-8000-000000000001")
EXAMPLE_NAME = "Example Solar"
EXAMPLE_CITY = "Sampletown"


def seed(admin_url: str, owner_phone: str | None = None, owner_email: str | None = None) -> uuid.UUID:
    with psycopg.connect(admin_url) as conn:
        conn.execute("INSERT INTO workspaces (id, name, city) VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
                     (EXAMPLE_WORKSPACE_ID, EXAMPLE_NAME, EXAMPLE_CITY))
        if owner_phone:
            user_id = conn.execute("INSERT INTO users (phone) VALUES (%s) ON CONFLICT (phone) "
                                   "DO UPDATE SET phone = excluded.phone RETURNING id", (owner_phone,)).fetchone()[0]
            conn.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner') "
                         "ON CONFLICT (workspace_id, user_id) DO NOTHING", (EXAMPLE_WORKSPACE_ID, user_id))
        if owner_email:
            row = conn.execute("SELECT id FROM users WHERE lower(email) = lower(%s)", (owner_email,)).fetchone()
            user_id = row[0] if row else conn.execute("INSERT INTO users (email) VALUES (%s) RETURNING id",
                                                      (owner_email,)).fetchone()[0]
            conn.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner') "
                         "ON CONFLICT (workspace_id, user_id) DO NOTHING", (EXAMPLE_WORKSPACE_ID, user_id))
    return EXAMPLE_WORKSPACE_ID


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--owner", help="a mobile number to make the owner")
    parser.add_argument("--owner-email", help="an email address to make the owner (for Google sign-in)")
    args = parser.parse_args()
    url = os.getenv("MIGRATE_DATABASE_URL")
    if not url:
        print("set MIGRATE_DATABASE_URL to a superuser connection to the callvilo database", file=sys.stderr)
        return 2
    owner = None
    if args.owner:
        owner = normalize_phone(args.owner)
        if owner is None:
            print("--owner: not an Indian mobile number", file=sys.stderr)
            return 2
    email = (args.owner_email or "").strip() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        print("--owner-email: not an email address", file=sys.stderr)
        return 2
    seed(url, owner, email)
    owners = " and ".join(x for x in ("that number" if owner else "", "that email" if email else "") if x)
    print(f"  {EXAMPLE_NAME} is in the database" + (f" with {owners} as its owner" if owners else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
