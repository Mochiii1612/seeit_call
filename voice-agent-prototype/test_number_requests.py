"""Getting an employee a phone number from the dashboard (hire flow v2, part 7d), over HTTP against a
throwaway database: the Phone number card's three cases, (a) a free number of the workspace's
("Answer calls on +91 ..."), (b) buying (NUMBERS: "Get a number", this employee chosen), (c) asking
us (NUMBER_REQUESTS: "Ask us to connect a number", kept, alerted); one open request per employee;
the request done by itself once the employee has a number, however it got it; viewers; the flag
off; and the admin's list of open requests.

No network, no paid request: the stand-in assistant and greeting clips. Needs the laptop's
Postgres (dev/compose.yaml).

    python test_number_requests.py
"""

import logging
import re
import sys
import tempfile
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import numbers_admin  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402

failures = 0
WHO = {"name": "Asha", "business_name": "Example Solar", "city": "Sampletown", "opening_line":
       "Namaskaram, Example Solar nundi Asha. Meeku ela help cheyagalanu?", "voice": "priya", "lang_te": "1",
       "lang_en": "1", "primary": "te", "unknown_action": "message"}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


class Alerts(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def hire(client: TestClient, urls, name: str = "Asha") -> str:
    """A drafted employee on its review, with what its first go-live needs besides (testdb.ready_to_go_live)."""
    r = post(client, "/hire/new", {"words": WORDS, "website": ""})
    eid = r.headers["location"].split("/")[2]
    wait_for_review(client, eid)
    ready_to_go_live(urls.admin, eid)
    post(client, f"/hire/{eid}/review", {**WHO, "name": name, "action": "save"})
    return eid


def main() -> None:
    alerts = Alerts()
    logging.getLogger().addHandler(alerts)
    sender = FakeSender()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        def app(**extra):
            return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=tmp, GREETING_CLIPS="fake",
                                       **{"NUMBERS": "0", "HIRE_V2": "1", "NUMBER_REQUESTS": "1", **extra}),
                              sender=sender, fetch=fixture_fetch)

        with TestClient(app(), follow_redirects=False) as client:
            sign_in(client, sender, "9800000061")
            owner = dict(client.cookies)
            eid = hire(client, urls)
            ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
            review = f"/hire/{eid}/review"

            print("(c) asking us, from the hiring's Phone number step (a draft)")
            step = f"/hire/{eid}/number"
            post(client, f"/hire/{eid}/advance", {"to": "number"})
            text = client.get(step).text
            check("the step offers Request a new number, with an optional note",
                  'value="request" id="opt-request"' in text and 'name="note"' in text and "Request a new number" in text)
            r = post(client, step, {"option": "request", "note": "  a Hyderabad   number "})
            check("asked: on to Publish", r.status_code == 303
                  and r.headers["location"] == f"/hire/{eid}/publish", r.headers.get("location"))
            check("  the request kept: open, its note tidied, who asked",
                  db(urls, "SELECT status, note, requested_by IS NOT NULL FROM number_requests WHERE employee_id = %s",
                     eid) == [("open", "a Hyderabad number", True)])
            check("  in Activity", db(urls, "SELECT action, target, after FROM activity_log WHERE workspace_id = %s"
                                            " AND action LIKE 'number.%%'", ws)
                  == [("number.requested", "Asha", "a Hyderabad number")])
            check("  and we are alerted in the journal, with the note and what to run", any(
                  line.startswith("numbers alert:") and "asked for a phone number for Asha" in line
                  and '"a Hyderabad number"' in line and "./deploy.sh assign-number" in line for line in alerts.lines),
                  alerts.lines[-3:])
            text = client.get(step).text
            check("the step shows it: requested, the note, a way to cancel; no second note box",
                  "Requested: “a Hyderabad number”" in text and "Cancel the request" in text and 'name="note"' not in text
                  and "Requested <span class=\"pb-soft\">" in client.get(f"/hire/{eid}/publish").text)
            r = post(client, step, {"option": "request"})
            check("asking again from the step: no second request", len(db(
                  urls, "SELECT 1 FROM number_requests WHERE employee_id = %s", eid)) == 1)
            r = post(client, f"/employees/{eid}/number/request", {"back": "number"})
            check("asking twice: refused", "error=" in r.headers["location"]
                  and "already+requested" in r.headers["location"].replace("%20", "+"), r.headers["location"])

            print("\nhired with the request open")
            r = post(client, f"/hire/{eid}/publish", {})
            page = f"/employees/{eid}"
            text = client.get(r.headers["location"]).text
            check("Overview: ready, a number requested", "one is requested" in text and "Number requested" in text
                  and "Ready: needs a phone number" in text)
            check("  the employee list and Home say 'Number requested'", "Number requested" in client.get("/employees").text
                  and "Number requested" in client.get("/").text)
            r = post(client, f"/employees/{eid}/number/cancel", {"back": "overview"})
            check("cancelled, from Overview", r.headers["location"].startswith(f"{page}?tab=overview")
                  and db(urls, "SELECT status, closed_at IS NOT NULL FROM number_requests WHERE employee_id = %s", eid)
                  == [("cancelled", True)])
            r = post(client, f"/employees/{eid}/number/request", {"back": "phone", "note": ""})
            check("asked again, from the Phone number tab: a new open request beside the cancelled one",
                  r.headers["location"].startswith(f"{page}?tab=behaviour") and "requested=1" in r.headers["location"]
                  and sorted(db(urls, "SELECT status FROM number_requests WHERE employee_id = %s", eid))
                  == [("cancelled",), ("open",)], r.headers["location"])

            print("\nthe admin's list")
            requests = numbers_admin.number_requests.open_requests
            import asyncio
            from dashboard.db import Database

            async def listed():
                admin = Database(urls.admin, min_size=1, max_size=1)
                await admin.open()
                try:
                    return await requests(admin)
                finally:
                    await admin.close()
            rows = asyncio.run(listed())
            check("one open request: workspace, employee, hired", len(rows) == 1 and rows[0]["employee"] == "Asha"
                  and rows[0]["hired"] is True, rows)
            import contextlib
            import io
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                numbers_admin.print_requests(rows, datetime.now(timezone.utc) + timedelta(hours=3))
            check("  printed with how long it has waited and what to run", "1 open request(s)" in out.getvalue()
                  and "Asha" in out.getvalue() and "waiting 3 h" in out.getvalue()
                  and "./deploy.sh assign-number" in out.getvalue(), out.getvalue())

            print("\n(a) a free number of the workspace's")
            db(urls, "INSERT INTO phone_numbers (workspace_id, e164) VALUES (%s, '+918000000071')", ws)
            text = client.get(f"{page}?tab=phone").text
            check("the card: the open request first (asked for, so it says so)", "Number requested" in text)
            db(urls, "UPDATE number_requests SET status = 'cancelled', closed_at = now() WHERE status = 'open'")
            text = client.get(f"{page}?tab=phone").text
            check("with no request: Answer calls on +91 80000 00071", "Answer calls on +91 80000 00071" in text
                  and "Ask us to connect a number</button>" not in text)
            other = db(urls, "INSERT INTO workspaces (name, city) VALUES ('Example Other', 'X') RETURNING id")[0][0]
            db(urls, "INSERT INTO phone_numbers (workspace_id, e164) VALUES (%s, '+918000000072')", other)
            r = post(client, f"{page}/number/attach", {"back": "phone", "number": "+918000000072"})
            check("another workspace's number: refused", "isn%27t+one+of+this+workspace" in r.headers["location"]
                  .replace("%20", "+"), r.headers["location"])
            r = post(client, f"/employees/{eid}/number/request", {"back": "phone"})
            post_request = db(urls, "SELECT count(*) FROM number_requests WHERE employee_id = %s AND status = 'open'", eid)
            r = post(client, f"{page}/number/attach", {"back": "phone", "number": "080 0000 0071"})
            check("attached, however the number is written: back to the tab, saying so",
                  r.headers["location"].startswith(f"{page}?tab=behaviour") and "attached=1" in r.headers["location"]
                  and r.headers["location"].endswith("#phone-number"),
                  r.headers["location"])
            check("  the number is Asha's", db(urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 ="
                                                     " '+918000000071'") == [(eid,)])
            check("  the request made meanwhile is done by itself", post_request == [(1,)] and db(
                  urls, "SELECT count(*) FROM number_requests WHERE employee_id = %s AND status = 'open'", eid)
                  == [(0,)])
            text = client.get(f"{page}?tab=phone&attached=1").text
            check("  live now, and the page says so", "now answers calls to +91 80000 00071" in text
                  and "chip-live" in text)
            check("  in Activity", ("number.assigned", "Asha", "answers +91 80000 00071") in db(
                  urls, "SELECT action, target, after FROM activity_log WHERE workspace_id = %s", ws))
            r = post(client, f"{page}/number/request", {"back": "phone"})
            check("asking for one when it has one: refused", "already+has+a+phone+number" in r.headers["location"]
                  .replace("%20", "+"), r.headers["location"])

            print("\n(a) on the Phone number step: answered once published")
            db(urls, "INSERT INTO phone_numbers (workspace_id, e164) VALUES (%s, '+918000000073')", ws)
            second = hire(client, urls, "Meera")
            post(client, f"/hire/{second}/advance", {"to": "number"})
            text = client.get(f"/hire/{second}/number").text
            check("the free number offered first, picked", 'value="attach" id="opt-attach" checked' in text
                  and re.search(r'<input type="radio" name="number" value="\+918000000073" checked>', text) is not None)
            r = post(client, f"/employees/{second}/number/attach", {"number": "+918000000073"})
            check("  putting it on the draft first: refused, finish hiring first",
                  "Finish+hiring" in r.headers["location"].replace("%20", "+"), r.headers["location"])
            r = post(client, f"/hire/{second}/number", {"option": "attach", "number": "+918000000073"})
            check("  kept for publishing, not on the draft yet", r.headers["location"] == f"/hire/{second}/publish"
                  and db(urls, "SELECT employee_id FROM phone_numbers WHERE e164 = '+918000000073'") == [(None,)]
                  and "+91 80000 00073" in client.get(f"/hire/{second}/publish").text)
            r = post(client, f"/hire/{second}/publish", {})
            check("  Publish and go live: live, answering it", "error" not in r.headers["location"] and db(
                  urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 = '+918000000073'") == [(second,)]
                  and "chip-live" in client.get(r.headers["location"]).text, r.headers["location"])

            print("\n(a2) a number another employee answers: moved here, only when ticked")
            third = hire(client, urls, "Kiran")
            post(client, f"/hire/{third}/advance", {"to": "number"})
            text = client.get(f"/hire/{third}/number").text
            check("the step offers the workspace's numbers to move, saying who answers them, the box unticked",
                  'value="move" id="opt-move" checked' in text and "Answered by Meera" in text and "Answered by Asha" in text
                  and '<input type="checkbox" name="confirm" value="1" >' in text, text[text.find("nb-sec-move"):][:600])
            r = post(client, f"/hire/{third}/number", {"option": "move", "move_number": "+918000000073"})
            check("  not ticked: refused, nothing kept", "error=" in r.headers["location"]
                  and db(urls, "SELECT hire_number FROM employees WHERE id = %s", third) == [("",)])
            post(client, f"/hire/{third}/number", {"option": "move", "move_number": "+918000000073", "confirm": "1"})
            check("  ticked: Meera still answers it until Kiran is published", db(
                  urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 = '+918000000073'") == [(second,)])
            r = post(client, f"/hire/{third}/publish", {})
            moved = db(urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 = '+918000000073'")
            check("  Publish and go live: Kiran answers it, Meera no longer", "error" not in r.headers["location"]
                  and moved == [(third,)], (r.headers["location"], moved))
            text = client.get(r.headers["location"]).text
            check("  the notice bottom-left: Kiran answers it now, Meera is off, with Undo",
                  f"moved_from={second}" in r.headers["location"] and "data-move-toast" in text
                  and "Kiran is now answering +91 80000 00073" in text and "Meera is off: no number now." in text
                  and f'action="/employees/{second}/number/attach" class="move-toast-undo"' in text
                  and "now answers calls to" not in text, r.headers["location"])
            check("  a moved_from that isn't one of the workspace's employees: no notice", "data-move-toast" not in client.get(
                  f"/employees/{third}?tab=overview&moved_from=00000000-0000-0000-0000-000000000000").text)
            check("  logged in Activity: from Meera to Kiran", db(
                  urls, "SELECT target, before, after FROM activity_log WHERE action = 'number.moved'")
                  == [("Kiran", "+91 80000 00073 answered by Meera", "answers +91 80000 00073")])
            text = client.get(f"/employees/{second}?tab=phone").text
            check("Meera's phone tab: move it back, with a box to tick that Kiran stops answering it",
                  'name="move" value="1"' in text and "Kiran stops answering +91 80000 00073" in text
                  and "Move +91 80000 00073 here" in text, text[:0])
            r = post(client, f"/employees/{second}/number/attach", {"back": "phone", "number": "+918000000073", "move": "1"})
            check("  not ticked: refused, the number stays with Kiran", "error=" in r.headers["location"] and db(
                  urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 = '+918000000073'") == [(third,)])
            r = post(client, f"/employees/{second}/number/attach", {"back": "phone", "number": "+918000000073"})
            check("  nor without saying move: 'already answers for Kiran'", "Kiran" in r.headers["location"]
                  and "already" in r.headers["location"], r.headers["location"])
            r = post(client, f"/employees/{second}/number/attach", {"back": "phone", "number": "+918000000073",
                                                                    "move": "1", "confirm": "1"})
            check("  ticked (as Undo does): back on Meera", "error" not in r.headers["location"] and db(
                  urls, "SELECT employee_id::text FROM phone_numbers WHERE e164 = '+918000000073'") == [(second,)],
                  r.headers["location"])
            text = client.get(r.headers["location"]).text
            check("  and the notice says so: Meera answers it, Kiran is off", "Meera is now answering +91 80000 00073" in text
                  and "Kiran is off: no number now." in text and f"moved_from={third}" in r.headers["location"])

            print("\n(b) buying (NUMBERS on)")
            db(urls, "UPDATE phone_numbers SET employee_id = NULL, status = 'released' WHERE e164 = '+918000000073'")
        with TestClient(app(NUMBERS="1"), follow_redirects=False) as client:
            client.cookies.update(owner)
            text = client.get(f"/employees/{second}?tab=phone").text
            check("Get a number, this employee chosen", f'href="/numbers?for={second}"' in text, text[:0])
            listing = client.get(f"/numbers?for={second}")
            check("  the numbers page keeps it on its links", listing.status_code == 200
                  and f"type=mobile&amp;for={second}" in listing.text.replace("&for=", "&amp;for="), listing.status_code)
            check("  an employee that isn't this workspace's is dropped", "for=00000000" not in client.get(
                  "/numbers?for=00000000-0000-0000-0000-000000000000").text)

        print("\nwho may, and the flag off")
        with TestClient(app(NUMBER_REQUESTS="0"), follow_redirects=False) as client:
            client.cookies.update(owner)
            text = client.get(f"/employees/{second}?tab=phone").text
            check("off: Get a number (coming soon), nothing to ask", "Get a number (coming soon)" in text
                  and "Ask us to connect a number" not in text)
            r = post(client, f"/employees/{second}/number/request", {"back": "phone"})
            check("  and asking is refused", "isn%27t+open+yet" in r.headers["location"].replace("%20", "+"),
                  r.headers["location"])
        with TestClient(app(), follow_redirects=False) as client:
            client.cookies.update(owner)
            db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
            text = client.get(f"/employees/{second}?tab=phone").text
            check("a viewer: told to ask the owner or a manager, no form", "Ask the workspace's owner or a manager"
                  in text and "number/request" not in text)
            r = post(client, f"/employees/{second}/number/request", {"back": "phone"})
            check("  and refused if it posts anyway", r.status_code in (303, 403) and not db(
                  urls, "SELECT 1 FROM number_requests WHERE employee_id = %s", second), r.status_code)
            db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)

        print("\nthe trigger, whatever the route")
        third = db(urls, "INSERT INTO employees (workspace_id, name, job_type) VALUES (%s, 'Divya', 'receptionist')"
                         " RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO number_requests (workspace_id, employee_id) VALUES (%s, %s)", ws, third)
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id, status) VALUES (%s, '+918000000074', %s,"
                 " 'paused')", ws, third)
        check("a paused number doesn't close it", db(urls, "SELECT status FROM number_requests WHERE employee_id = %s",
                                                     third) == [("open",)])
        db(urls, "UPDATE phone_numbers SET status = 'active' WHERE e164 = '+918000000074'")
        check("  made active (as a purchase does): done", db(
              urls, "SELECT status FROM number_requests WHERE employee_id = %s", third) == [("done",)])
        db(urls, "DELETE FROM employees WHERE id = %s", third)
        check("an employee deleted takes its requests with it", not db(
              urls, "SELECT 1 FROM number_requests WHERE employee_id = %s", third))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
