"""Moves an employee from its private files into Postgres, once: a workspace owned by a Google
account, the phone number it answers, the employee, its fields and facts, and its first
published version. Run on the server by ./deploy.sh import-employee, in two steps, because the
files are readable only by root and the database only by the postgres user:

    EMPLOYEES_DIR=/opt/trana/data/employees  venv/bin/python -m dashboard.import_employee export examplesolar \\
      | sudo -u postgres venv/bin/python -m dashboard.import_employee load --owner-email E --number N

export reads EMPLOYEES_DIR/<id>/ (employee.json, its template, facts.json) and prints what a
version freezes (voice_agent/employee_db.py) as JSON. load writes it, in one transaction, as a
superuser (IMPORT_DATABASE_URL, default the local socket). Nothing private is in this file or
in git: the business, its facts, the owner's address and the number come from the files and
the command line.

The owner is found by their email, or made with it: their first "Continue with Google" with
that verified address is linked to them (dashboard/auth.py), and signs them in to this
workspace. A number that is already in the database stops the run, so it is safe to repeat.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid

import psycopg
from psycopg.types.json import Jsonb

from voice_agent.agent_db import e164

EMPLOYEE_NAME = "Enquiry assistant"


def export(employee_id: str) -> dict:
    from voice_agent.employee_db import from_files, greeting_clip_of

    settings, prompt, facts = from_files(employee_id)
    return {"employee_id": employee_id, "settings": settings, "system_prompt": prompt,
            "greeting_clip": greeting_clip_of(employee_id, settings["greeting"]), "facts": [f.as_dict() for f in facts]}


def load(admin_url: str, bundle: dict, *, owner_email: str, number: str, employee_name: str = EMPLOYEE_NAME) -> dict:
    """Writes `bundle` (from export) as a new workspace; returns its ids."""
    s = bundle["settings"]
    with psycopg.connect(admin_url) as conn:
        if conn.execute("SELECT 1 FROM phone_numbers WHERE e164 = %s", (number,)).fetchone():
            raise SystemExit(f"{number} is already in the database: nothing was changed")
        workspace_id = uuid.uuid4()
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),))
        row = conn.execute("SELECT id FROM users WHERE lower(email) = lower(%s)", (owner_email,)).fetchone()
        user_id = row[0] if row else conn.execute("INSERT INTO users (email) VALUES (%s) RETURNING id",
                                                  (owner_email,)).fetchone()[0]
        conn.execute("INSERT INTO workspaces (id, name, city) VALUES (%s, %s, %s)",
                     (workspace_id, s["business"][:120], s.get("city", "")))
        conn.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')",
                     (workspace_id, user_id))
        employee_id = conn.execute(
            "INSERT INTO employees (workspace_id, name, template_key, job_type, direction, languages, voice,"
            " opening_line, status, business_name, service_areas)"
            " VALUES (%s, %s, %s, 'Answer calls', 'inbound', %s, '{}', %s, 'live', %s, %s) RETURNING id",
            (workspace_id, employee_name, s["template"], s["languages"], s["greeting"], s["business"][:80],
             list(s.get("areas") or ())[:40])).fetchone()[0]
        for position, d in enumerate(s["details"]):
            conn.execute("INSERT INTO employee_fields (workspace_id, employee_id, key, label, ask, position)"
                         " VALUES (%s, %s, %s, %s, %s, %s)",
                         (workspace_id, employee_id, d["key"], d["label"], d["ask"], position))
        fact_ids = []
        for position, f in enumerate(bundle["facts"]):
            fact_ids.append(conn.execute(
                "INSERT INTO facts (workspace_id, employee_id, topic, text, keywords, pinned, fact_key, source_note,"
                " position, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (workspace_id, employee_id, f.get("topic", ""), f["text"], f.get("keywords") or [],
                 bool(f.get("pinned")), f.get("id", "")[:40], f.get("source", ""), position, user_id)).fetchone()[0])
        version_id = conn.execute(
            "INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids,"
            " greeting_clip, published_by) VALUES (%s, %s, 1, %s, %s, %s, %s, %s) RETURNING id",
            (workspace_id, employee_id, Jsonb(s), bundle["system_prompt"], fact_ids, bundle["greeting_clip"],
             user_id)).fetchone()[0]
        conn.execute("UPDATE employees SET live_version_id = %s WHERE id = %s", (version_id, employee_id))
        number_id = conn.execute(
            "INSERT INTO phone_numbers (workspace_id, e164, provider, employee_id) VALUES (%s, %s, 'vobiz', %s)"
            " RETURNING id", (workspace_id, number, employee_id)).fetchone()[0]
        conn.execute("INSERT INTO activity_log (workspace_id, user_id, actor, action, target, after)"
                     " VALUES (%s, %s, 'Callvilo', 'employee.imported', %s, %s)",
                     (workspace_id, user_id, employee_name,
                      f"version 1: {len(fact_ids)} facts, {len(s['details'])} details, from {bundle['employee_id']}"))
    return {"workspace_id": workspace_id, "user_id": user_id, "employee_id": employee_id,
            "version_id": version_id, "phone_number_id": number_id, "facts": len(fact_ids)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="step", required=True)
    exp = sub.add_parser("export", help="print an employee's files as a version, in JSON")
    exp.add_argument("employee_id")
    imp = sub.add_parser("load", help="write the JSON on stdin into Postgres")
    imp.add_argument("--owner-email", required=True)
    imp.add_argument("--number", required=True, help="the number it answers, as dialled")
    imp.add_argument("--employee-name", default=EMPLOYEE_NAME)
    args = parser.parse_args()
    if args.step == "export":
        json.dump(export(args.employee_id), sys.stdout, ensure_ascii=False)
        return 0
    email = args.owner_email.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        print("--owner-email: not an email address", file=sys.stderr)
        return 2
    number = e164(args.number)
    if not number:
        print("--number: not a phone number", file=sys.stderr)
        return 2
    ids = load(os.getenv("IMPORT_DATABASE_URL") or "postgresql:///callvilo", json.load(sys.stdin),
               owner_email=email, number=number, employee_name=args.employee_name.strip()[:60] or EMPLOYEE_NAME)
    print(f"  imported: workspace {ids['workspace_id']}, employee {ids['employee_id']}, version 1 with "
          f"{ids['facts']} facts, on its number; owner linked by email")
    return 0


if __name__ == "__main__":
    sys.exit(main())
