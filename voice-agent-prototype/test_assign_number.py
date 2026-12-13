"""Putting a phone number on a live dashboard employee (dashboard/assign_number.py, run by
./deploy.sh assign-number): the number reaches that employee through number_route(), exactly
as the agent asks it, and every case that must change nothing changes nothing. Also the
command itself, with its input on stdin. Needs the laptop's Postgres (dev/compose.yaml); makes
and drops its own database. Made-up businesses and numbers; no network, no paid request.

    python test_assign_number.py
"""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

from dashboard import assign_number, import_employee  # noqa: E402
from dashboard.assign_number import Refused  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import agent_db  # noqa: E402
from voice_agent.call_records import route_of  # noqa: E402

OWNER, OTHER = "owner@example.com", "someone-else@example.com"
NUMBER = "+91 80000 00055"  # as the owner would type it
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def refused(urls, email: str, ref: str, number: str) -> str:
    try:
        assign_number.assign(urls.admin, email, ref, number)
        return ""
    except Refused as exc:
        return str(exc)


def rows(urls, sql: str, *args) -> list:
    """The rows a query returns; [] for a statement that returns none."""
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def snapshot(urls) -> list:
    return rows(urls, "SELECT e164, workspace_id, employee_id, status FROM phone_numbers ORDER BY e164")


async def routed(urls, number: str):
    conn = await agent_db.connect(urls.agent)
    try:
        return await route_of(conn, agent_db.e164(number))
    finally:
        await conn.close()


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        bundle = import_employee.export("examplesolar")
        # Two workspaces, each with a live employee: the owner's (its import number taken off, as a
        # dashboard hire has none), and someone else's, on +918000000002.
        mine = import_employee.load(urls.admin, bundle, owner_email=OWNER, number="+918000000001",
                                    employee_name="Arjun")
        theirs = import_employee.load(urls.admin, bundle, owner_email=OTHER, number="+918000000002",
                                      employee_name="Meera")
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            conn.execute("DELETE FROM phone_numbers WHERE id = %s", (mine["phone_number_id"],))
            conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(mine["workspace_id"]),))
            draft = conn.execute("INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Kiran', 'draft')"
                                 " RETURNING id", (mine["workspace_id"],)).fetchone()[0]

        print("refused, nothing changed")
        before = snapshot(urls)
        for label, args, words in [
            ("an address that owns nothing", ("nobody@example.com", "Arjun", NUMBER), "owns no workspace"),
            ("an employee they don't have (their names listed)", (OWNER, "Meera", NUMBER), "they have: Arjun"),
            ("someone else's employee, by its id", (OWNER, str(theirs["employee_id"])[:8], NUMBER), "no employee"),
            ("an employee that never went live", (OWNER, "Kiran", NUMBER), "never gone live"),
            ("not a phone number", (OWNER, "Arjun", "12ab"), "not a phone number"),
            ("a number attached to another workspace", (OWNER, "Arjun", "+918000000002"), "another workspace"),
        ]:
            message = refused(urls, *args)
            check(f"{label}: {words!r}", words in message, message)
        check("  and the numbers are as they were", snapshot(urls) == before)
        rows(urls, "UPDATE employees SET status = 'paused' WHERE id = %s", mine["employee_id"])
        check("a paused employee", "paused" in refused(urls, OWNER, "Arjun", NUMBER))
        rows(urls, "UPDATE employees SET status = 'live' WHERE id = %s", mine["employee_id"])
        rows(urls, "UPDATE workspaces SET status = 'paused' WHERE id = %s", mine["workspace_id"])
        check("a paused workspace", "workspace" in refused(urls, OWNER, "Arjun", NUMBER))
        rows(urls, "UPDATE workspaces SET status = 'active' WHERE id = %s", mine["workspace_id"])
        check("  still nothing changed", snapshot(urls) == before)

        print("\nattached")
        rows(urls, "INSERT INTO number_requests (workspace_id, employee_id, note) VALUES (%s, %s, 'a Bengaluru number')",
             mine["workspace_id"], mine["employee_id"])  # the owner's "Ask us to connect a number" (part 7d)
        done = assign_number.assign(urls.admin, OWNER.upper(), "arjun", NUMBER)
        check("their request for a number is done by it, and the command says so", done.get("request_closed") is True
              and rows(urls, "SELECT status FROM number_requests WHERE employee_id = %s", mine["employee_id"])
              == [("done",)], done)
        check("to the owner's live employee, the address and name in any case",
              done["changed"] and done["number"] == "+918000000055" and done["employee"] == "Arjun", done)
        got = rows(urls, "SELECT workspace_id, employee_id, provider, status FROM phone_numbers WHERE e164 = '+918000000055'")
        check("  one number row: their workspace, Arjun, Vobiz, active",
              got == [(mine["workspace_id"], mine["employee_id"], "vobiz", "active")], got)
        route = asyncio.run(routed(urls, "918000000055"))  # as a provider may write it
        check("  the agent's lookup (number_route) now finds Arjun's live version, however it is written",
              route is not None and (route.workspace_id, route.employee_id, route.version_id)
              == (mine["workspace_id"], mine["employee_id"], mine["version_id"]), route)
        log = rows(urls, "SELECT action, target, after FROM activity_log WHERE workspace_id = %s"
                         " AND action = 'number.assigned'", mine["workspace_id"])
        check("  and it is in their Activity", log == [("number.assigned", "Arjun", "answers +91 80000 00055")], log)
        again = assign_number.assign(urls.admin, OWNER, str(mine["employee_id"])[:8], "08000000055")
        check("again, by the start of its id and another way of writing the number: nothing changed",
              not again["changed"] and len(snapshot(urls)) == len(before) + 1, again)
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(mine["workspace_id"]),))
            conn.execute("UPDATE employees SET status = 'live', live_version_id = %s WHERE id = %s",
                         (mine["version_id"], draft))  # Kiran live too, on the same version
        check("the same number for another of their employees: refused, naming who has it",
              "already attached to Arjun" in refused(urls, OWNER, "Kiran", NUMBER))
        rows(urls, "INSERT INTO phone_numbers (workspace_id, e164) VALUES (%s, '+918000000066')", mine["workspace_id"])
        done = assign_number.assign(urls.admin, OWNER, "Kiran", "+918000000066")
        check("a number their workspace has with no employee on it: attached", done["changed"] and rows(
              urls, "SELECT employee_id FROM phone_numbers WHERE e164 = '+918000000066'") == [(draft,)])
        rows(urls, "UPDATE employees SET name = 'Arjun' WHERE id = %s", draft)
        check("two employees by one name: refused, asking for the id", "give the start of its id" in refused(
              urls, OWNER, "Arjun", "+918000000077"))

        print("\nthe command (what ./deploy.sh assign-number runs on the server)")
        env = {**os.environ, "ASSIGN_DATABASE_URL": urls.admin}
        r = subprocess.run([sys.executable, "-m", "dashboard.assign_number", "list"], input=f"{OWNER}\n",
                           capture_output=True, text=True, env=env, timeout=60)
        check("list: their employees, live or not, with their numbers; the address read from stdin",
              r.returncode == 0 and "+91 80000 00055" in r.stdout and "live, version 1" in r.stdout
              and "Meera" not in r.stdout, r.stdout + r.stderr)
        r = subprocess.run([sys.executable, "-m", "dashboard.assign_number", "assign"],
                           input=f"{OTHER}\nMeera\n{NUMBER}\n", capture_output=True, text=True, env=env, timeout=60)
        check("assign someone else's number: refused, exit 1, nothing changed",
              r.returncode == 1 and "another workspace" in r.stderr
              and rows(urls, "SELECT employee_id FROM phone_numbers WHERE e164 = '+918000000055'")
              == [(mine["employee_id"],)], r.stderr)
        r = subprocess.run([sys.executable, "-m", "dashboard.assign_number", "assign"],
                           input=f"{OTHER}\nMeera\n+91 80000 00088\n", capture_output=True, text=True, env=env,
                           timeout=60)
        check("assign: says what it did and that routing must be on", r.returncode == 0
              and "now reaches Meera" in r.stdout and "routing on" in r.stdout, r.stdout + r.stderr)
        r = subprocess.run([sys.executable, "-m", "dashboard.assign_number", "assign"], input=f"{OWNER}\n",
                           capture_output=True, text=True, env=env, timeout=60)
        check("missing input: refused", r.returncode == 1 and "expected 3" in r.stderr, r.stderr)
        deploy = (Path(__file__).parent / "deploy.sh").read_text()
        start = deploy.index("\n  assign-number)")
        block = deploy[start:deploy.index("\n  calls-to-pg|", start)]  # the agent flags' case comes next
        check("deploy.sh sends the address, employee and number over SSH on stdin, never as arguments",
              "read -r -p" in block and "| ssh" in block and "--owner-email" not in block
              and '"$owner_email"' not in block.split("| ssh")[-1])
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
