"""Puts a phone number on a workspace's live employee, so calls to it reach that employee once
routing is on (ROUTING=db, voice_agent/routing.py). Run on the server by ./deploy.sh
assign-number, as the postgres user, with what it needs on stdin, never on a command line:

    printf '%s\\n' owner@example.com | sudo -u postgres venv/bin/python -m dashboard.assign_number list
    printf '%s\\n' owner@example.com Arjun '+91 80000 00000' \\
      | sudo -u postgres venv/bin/python -m dashboard.assign_number assign

list prints the employees of the workspaces that address owns. assign attaches the number to one
of them, named by its name or the start of its id, in one transaction, and logs it in the
workspace's Activity. It refuses, changing nothing, when:
  * the address owns no workspace, or no employee (or more than one) goes by that name;
  * the employee is not live (it has no published version, or it is paused), or its workspace is paused;
  * the number is already attached elsewhere: to another workspace, or to another employee.
Attaching it again to the same employee changes nothing and says so. A number the workspace has
with no employee on it is attached. ASSIGN_DATABASE_URL, default the local socket, is a superuser.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

import psycopg
from psycopg.rows import dict_row

from voice_agent.agent_db import e164


class Refused(Exception):
    """Nothing was changed; the message says why."""


def pretty(number: str) -> str:
    return f"+91 {number[3:8]} {number[8:]}" if number.startswith("+91") and len(number) == 13 else number


def owned_employees(conn, email: str) -> list[dict]:
    """The employees of every workspace `email` owns, with their live version and number."""
    return conn.execute(
        "SELECT w.id AS workspace_id, w.name AS workspace, w.status AS workspace_status, e.id, e.name, e.status,"
        " v.n AS live_n, (SELECT string_agg(p.e164, ', ') FROM phone_numbers p WHERE p.employee_id = e.id"
        "   AND p.status = 'active') AS numbers"
        " FROM users u JOIN memberships m ON m.user_id = u.id AND m.role = 'owner'"
        " JOIN workspaces w ON w.id = m.workspace_id"
        " JOIN employees e ON e.workspace_id = w.id"
        " LEFT JOIN employee_versions v ON v.id = e.live_version_id"
        " WHERE lower(u.email) = lower(%s) ORDER BY w.created_at, e.created_at", (email,)).fetchall()


def pick(employees: list[dict], ref: str) -> dict:
    """The one employee `ref` names: its whole id, the start of it (8+ characters), or its name."""
    ref = ref.strip()
    if not ref:
        raise Refused("no employee given")
    found = [e for e in employees if str(e["id"]).startswith(ref.lower())] if re.fullmatch(r"[0-9a-fA-F-]{8,36}", ref) else []
    found = found or [e for e in employees if e["name"].strip().lower() == ref.lower()]
    if not found:
        names = ", ".join(f"{e['name']} ({str(e['id'])[:8]})" for e in employees) or "none"
        raise Refused(f"no employee {ref!r} in this owner's workspaces (they have: {names})")
    if len(found) > 1:
        raise Refused(f"{len(found)} employees go by {ref!r}: give the start of its id instead "
                      f"({', '.join(str(e['id'])[:8] for e in found)})")
    return found[0]


def assign(admin_url: str, email: str, employee_ref: str, raw_number: str) -> dict:
    """Attaches the number; returns what was done. Refused, changing nothing, if it can't."""
    number = e164(raw_number)
    if not number:
        raise Refused(f"{raw_number!r} is not a phone number")
    with psycopg.connect(admin_url, row_factory=dict_row) as conn:
        employees = owned_employees(conn, email)
        if not employees:
            raise Refused("that address owns no workspace with an employee in it")
        employee = pick(employees, employee_ref)
        if employee["live_n"] is None:
            raise Refused(f"{employee['name']} has never gone live: Go live on its page first")
        if employee["status"] != "live":
            raise Refused(f"{employee['name']} is paused: resume it on its page first")
        if employee["workspace_status"] != "active":
            raise Refused(f"its workspace, {employee['workspace']}, is paused")
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(employee["workspace_id"]),))
        held = conn.execute("SELECT p.id, p.workspace_id, p.employee_id, p.status, e.name AS employee"
                            " FROM phone_numbers p LEFT JOIN employees e ON e.id = p.employee_id"
                            " WHERE p.e164 = %s FOR UPDATE OF p", (number,)).fetchone()
        if held is not None:
            if held["workspace_id"] != employee["workspace_id"]:
                raise Refused(f"{pretty(number)} is already attached to another workspace: nothing was changed")
            if held["employee_id"] == employee["id"] and held["status"] == "active":
                return {"changed": False, "number": number, "employee": employee["name"],
                        "workspace": employee["workspace"], "version": employee["live_n"]}
            if held["employee_id"] is not None:
                raise Refused(f"{pretty(number)} is already attached to {held['employee']}: nothing was changed")
            if held["status"] != "active":
                raise Refused(f"{pretty(number)} is {held['status']} in this workspace: nothing was changed")
            conn.execute("UPDATE phone_numbers SET employee_id = %s WHERE id = %s", (employee["id"], held["id"]))
        else:
            try:
                conn.execute("INSERT INTO phone_numbers (workspace_id, e164, provider, employee_id)"
                             " VALUES (%s, %s, 'vobiz', %s)", (employee["workspace_id"], number, employee["id"]))
            except psycopg.errors.UniqueViolation:  # attached by someone else just now
                raise Refused(f"{pretty(number)} was attached elsewhere just now: nothing was changed") from None
        conn.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                     " VALUES (%s, 'Callvilo', 'number.assigned', %s, %s)",
                     (employee["workspace_id"], employee["name"], f"answers {pretty(number)}"))
        # The owner's "Ask us to connect a number", if they asked: done by the trigger (migrations/0022).
        closed = conn.execute("SELECT count(*) AS n FROM number_requests WHERE employee_id = %s AND status = 'done'"
                              " AND closed_at = now()", (employee["id"],)).fetchone()["n"]
    return {"changed": True, "number": number, "employee": employee["name"], "workspace": employee["workspace"],
            "version": employee["live_n"], "request_closed": bool(closed)}


def read_lines(n: int) -> list[str]:
    lines = [sys.stdin.readline().strip() for _ in range(n)]
    if not all(lines):
        raise Refused(f"expected {n} line(s) on stdin")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("list", "assign"))
    args = parser.parse_args()
    url = os.getenv("ASSIGN_DATABASE_URL") or "postgresql:///callvilo"
    try:
        if args.step == "list":
            (email,) = read_lines(1)
            with psycopg.connect(url, row_factory=dict_row) as conn:
                employees = owned_employees(conn, email)
            if not employees:
                raise Refused("that address owns no workspace with an employee in it")
            for e in employees:
                live = (f"live, version {e['live_n']}" if e["status"] == "live" and e["live_n"] is not None
                        else "paused" if e["status"] == "paused" else "not live yet")
                print(f"    {e['name']:<20} {str(e['id'])[:8]}  {live:<20} "
                      f"{', '.join(pretty(n) for n in (e['numbers'] or '').split(', ') if n) or 'no number'}"
                      f"   ({e['workspace']})")
            return 0
        email, ref, number = read_lines(3)
        done = assign(url, email, ref, number)
    except Refused as exc:
        print(f"  refused: {exc}", file=sys.stderr)
        return 1
    if done["changed"]:
        print(f"  {pretty(done['number'])} now reaches {done['employee']} (version {done['version']}, "
              f"{done['workspace']}) once routing is on (./deploy.sh routing on)"
              + ("; their request for a number is done" if done.get("request_closed") else ""))
    else:
        print(f"  {pretty(done['number'])} was already on {done['employee']}: nothing changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
