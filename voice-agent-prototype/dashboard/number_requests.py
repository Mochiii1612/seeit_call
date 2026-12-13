"""Getting an employee a phone number from the dashboard (hire flow v2, part 7d).

The Phone number card shows the first of these that the workspace can do:

  (a) a number of its own that no employee answers: "Answer calls on +91 ..." puts it on this
      employee at once (attach), logged in Activity; calls reach it within a minute (the agent's
      routing cache, voice_agent/routing.py)
  (b) number buying (NUMBERS, dashboard/number_buy.py): "Get a number", this employee chosen
  (c) neither (NUMBER_REQUESTS): "Ask us to connect a number", with a note. The request is kept
      (migrations/0022) and we are alerted; ./deploy.sh numbers-admin requests lists the open ones,
      and ./deploy.sh assign-number fulfils one

A request is done by itself once its employee has an active number, however it got it (a trigger,
migrations/0022). One open request per employee. Only the owner or a manager may ask, cancel or
attach; anyone in the workspace sees where things stand.
"""

from __future__ import annotations

import psycopg

from dashboard import activity, employees
from dashboard.auth import Session
from dashboard.db import Database, Scoped
from voice_agent.agent_db import e164 as to_e164

NOTE_CHARS = 300
FREE_SHOWN = 3  # a workspace's free numbers offered on the card, at most


def pretty(number: str) -> str:
    return f"+91 {number[3:8]} {number[8:]}" if number.startswith("+91") and len(number) == 13 else number


async def standing(q: Scoped, eid) -> dict:
    """What the card needs: the employee's open request, and the workspace's free numbers."""
    request = await q.one("SELECT id, note, created_at FROM number_requests WHERE workspace_id = %(ws)s"
                          " AND employee_id = %(id)s AND status = 'open'", id=eid)
    free = await q.all("SELECT e164 FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id IS NULL"
                       " AND status = 'active' ORDER BY created_at LIMIT %(n)s", n=FREE_SHOWN)
    return {"number_request": request, "free_numbers": [r["e164"] for r in free]}


async def _target(q: Scoped, eid) -> dict:
    employee = await q.one("SELECT e.id, e.name, e.status, e.live_version_id,"
                           " EXISTS (SELECT 1 FROM phone_numbers p WHERE p.workspace_id = %(ws)s"
                           "         AND p.employee_id = e.id AND p.status = 'active') AS has_number"
                           " FROM employees e WHERE e.workspace_id = %(ws)s AND e.id = %(id)s FOR UPDATE OF e", id=eid)
    if employee is None:
        raise employees.Refused("No such employee in this workspace.")
    if employee["has_number"]:
        raise employees.Refused(f"{employee['name']} already has a phone number.")
    return employee


async def ask(db: Database, session: Session, employee_id: str, note: str, ip: str | None) -> str:
    """Asks Callvilo to connect a number to the employee (a draft too: the number can be ready by
    the time it is hired). Returns the employee's name. Refused if it has a number or a request."""
    eid = employees._editable(session, employee_id)
    note = " ".join(note.split())[:NOTE_CHARS]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _target(q, eid)
        try:
            async with q.conn.transaction():  # a savepoint: the one-open-request index says no
                await q.execute("INSERT INTO number_requests (workspace_id, employee_id, requested_by, note)"
                                " VALUES (%(ws)s, %(id)s, %(user)s, %(note)s)", id=eid, user=session.user_id, note=note)
        except psycopg.errors.UniqueViolation:
            raise employees.Refused(f"A number is already requested for {employee['name']}.") from None
        await activity.add(q, session, "number.requested", target=employee["name"], after=note, ip=ip)
    return employee["name"]


async def cancel(db: Database, session: Session, employee_id: str, ip: str | None) -> None:
    eid = employees._editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("UPDATE number_requests r SET status = 'cancelled', closed_at = now() FROM employees e"
                          " WHERE r.workspace_id = %(ws)s AND r.employee_id = %(id)s AND r.status = 'open'"
                          " AND e.workspace_id = r.workspace_id AND e.id = r.employee_id RETURNING e.name", id=eid)
        if row is not None:
            await activity.add(q, session, "number.request_cancelled", target=row["name"], ip=ip)


async def attach(db: Database, session: Session, employee_id: str, raw_number: str, ip: str | None) -> str:
    """Puts one of the workspace's free numbers on the employee; returns the number. Refused if the
    employee hasn't gone live (a number on a draft would reach the fallback employee) or is paused,
    or the number is not this workspace's, or is taken."""
    eid = employees._editable(session, employee_id)
    number = to_e164(raw_number or "")
    if not number:
        raise employees.Refused("That isn't a phone number.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _target(q, eid)
        if employee["live_version_id"] is None:
            raise employees.Refused(f"Finish hiring {employee['name']} first, then put the number on it.")
        if employee["status"] != "live":
            raise employees.Refused(f"{employee['name']} is paused: resume it first, then put the number on it.")
        held = await q.one("SELECT id, employee_id, status FROM phone_numbers WHERE workspace_id = %(ws)s"
                           " AND e164 = %(n)s FOR UPDATE", n=number)
        if held is None or held["status"] != "active":
            raise employees.Refused(f"{pretty(number)} isn't one of this workspace's numbers.")
        if held["employee_id"] is not None:
            raise employees.Refused(f"{pretty(number)} already answers for another employee.")
        await q.execute("UPDATE phone_numbers SET employee_id = %(id)s WHERE workspace_id = %(ws)s AND id = %(p)s",
                        id=eid, p=held["id"])
        await activity.add(q, session, "number.assigned", target=employee["name"], after=f"answers {pretty(number)}",
                           ip=ip)
    return number


async def open_requests(db: Database) -> list[dict]:
    """Every open request, oldest first, with the workspace's owner (for ./deploy.sh assign-number).
    For the admin terminal only: reads every workspace (db.identity, as the postgres user)."""
    async with db.identity() as q:
        return await q.all(
            "SELECT r.id, r.note, r.created_at, w.name AS workspace, e.id AS employee_id, e.name AS employee,"
            " e.live_version_id IS NOT NULL AS hired, e.status,"
            " (SELECT u.email FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.workspace_id = w.id"
            "    AND m.role = 'owner' ORDER BY m.created_at LIMIT 1) AS owner_email"
            " FROM number_requests r JOIN workspaces w ON w.id = r.workspace_id"
            " JOIN employees e ON e.workspace_id = r.workspace_id AND e.id = r.employee_id"
            " WHERE r.status = 'open' ORDER BY r.created_at")
