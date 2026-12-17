"""Getting an employee a phone number from the dashboard (hire flow v2, part 7d).

The Phone number card shows the first of these that the workspace can do:

  (a) a number of its own that no employee answers: "Answer calls on +91 ..." puts it on this
      employee at once (attach), logged in Activity; calls reach it within a minute (the agent's
      routing cache, voice_agent/routing.py)
  (b) number buying (NUMBERS, dashboard/number_buy.py): "Get a number", this employee chosen
  (a2) a number of its own that another employee answers (17 Dec 2026): "Move +91 ... here", never
      ticked for the owner; the other employee stops answering it (attach with move=True), logged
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
    """What the card needs: the employee's open request, the workspace's free numbers, and its numbers
    another employee answers (to move here): [{"e164", "name"}]."""
    request = await q.one("SELECT id, note, created_at FROM number_requests WHERE workspace_id = %(ws)s"
                          " AND employee_id = %(id)s AND status = 'open'", id=eid)
    free = await q.all("SELECT e164 FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id IS NULL"
                       " AND status = 'active' ORDER BY created_at LIMIT %(n)s", n=FREE_SHOWN)
    taken = await q.all("SELECT p.e164, e.name FROM phone_numbers p JOIN employees e ON e.workspace_id = p.workspace_id"
                        " AND e.id = p.employee_id WHERE p.workspace_id = %(ws)s AND p.employee_id <> %(id)s"
                        " AND p.status = 'active' ORDER BY p.created_at LIMIT %(n)s", id=eid, n=FREE_SHOWN)
    return {"number_request": request, "free_numbers": [r["e164"] for r in free],
            "taken_numbers": [{"e164": r["e164"], "name": r["name"]} for r in taken]}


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


async def attach(db: Database, session: Session, employee_id: str, raw_number: str, ip: str | None, *,
                 move: bool = False) -> tuple[str, str | None]:
    """Puts one of the workspace's free numbers on the employee; returns (the number, the id of the
    employee it was moved from, or None). With `move`, a
    number another of its employees answers too: that one stops answering it (it keeps its versions,
    and shows as needing a number). Refused if the employee hasn't gone live (a number on a draft is
    answered by no one: the closed line) or is paused, or the number is not this workspace's, or is
    taken and not moved."""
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
        before = None
        if held["employee_id"] is not None:
            before = await q.one("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND id = %(e)s",
                                 e=held["employee_id"])
            if not move:
                raise employees.Refused(f"{pretty(number)} already answers for {before['name'] if before else 'another employee'}.")
        await q.execute("UPDATE phone_numbers SET employee_id = %(id)s WHERE workspace_id = %(ws)s AND id = %(p)s",
                        id=eid, p=held["id"])
        if before is not None:
            await activity.add(q, session, "number.moved", target=employee["name"],
                               before=f"{pretty(number)} answered by {before['name']}", after=f"answers {pretty(number)}",
                               ip=ip)
        else:
            await activity.add(q, session, "number.assigned", target=employee["name"],
                               after=f"answers {pretty(number)}", ip=ip)
    return number, (str(before["id"]) if before is not None else None)


async def moved_from(db: Database, session: Session, employee_id: str, from_id: str) -> dict | None:
    """For the notice after a move (templates/employee.html): the employee `from_id` the number came
    from, {"id", "name", "has_number"}; None if it isn't another employee of this workspace."""
    eid, other = employees._uuid(employee_id), employees._uuid(from_id)
    if eid is None or other is None or eid == other:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return await q.one("SELECT e.id, e.name, EXISTS (SELECT 1 FROM phone_numbers p WHERE p.workspace_id = e.workspace_id"
                           " AND p.employee_id = e.id AND p.status = 'active') AS has_number"
                           " FROM employees e WHERE e.workspace_id = %(ws)s AND e.id = %(id)s", id=other)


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
