"""The Pipeline, part 6 (26 Dec 2026, the MayInKrish pilot): the pilot checklist on the Overview.

Against a throwaway database (nothing sent anywhere): a new Pipeline workspace's Overview opens the checklist with
what is still to do (test numbers, the AI employee, the instructions, batches, WhatsApp, the Meta messages); each
item turns ready as it's done (a live Placement employee with a number, saved instructions, batches, a connected
WhatsApp number, the eight messages approved); sample batches and brochures are only notes; a rule switched off is
named; low credit is a to-do when credits are on; with everything done the card says ready and is folded.

    python test_pipeline_pilot.py
"""

import asyncio
import sys
import warnings

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline_pilot as pp, pipeline_train, pipeline_whatsapp  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import SECRET, sign_in  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def items(urls, ws, user, **flags):
    from dashboard.auth import Session
    from dashboard.db import Database

    async def go():
        d = Database(urls.dashboard)
        await d.open()
        try:
            session = Session(id=user, user_id=user, phone=None, name="Owner", workspace_id=ws, role="owner")
            return await pp.checklist(d, session, pp.Flags(**{"credits_on": False, "whatsapp_on": True,
                                                               "outbound_on": True, "google_on": False, **flags}))
        finally:
            await d.close()
    return {i.label: i for i in asyncio.run(go())}


def flow(urls) -> None:
    sender = FakeSender()
    config = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": urls.dashboard,
                                      "CALLVILO_SECRET": SECRET, "OTP_SENDER": "dev", "WHATSAPP": "mock",
                                      "OUTBOUND": "mock"})
    with TestClient(create_app(config, sender=sender, watch_pipeline=False, watch_whatsapp=False,
                               watch_notices=False, sync_calendars=False), follow_redirects=False) as owner:
        sign_in(owner, sender, "9800000096")
        ws, user = admin(urls, "SELECT m.workspace_id, u.id FROM memberships m JOIN users u ON u.id = m.user_id"
                               " WHERE u.phone = '+919800000096'")[0]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now()"
                    " WHERE id = %s", ws)

        print("a new Pipeline workspace")
        page = owner.get("/pipeline").text
        check("the Overview shows the checklist, open", "Pilot checklist" in page and "<details class=\"pl-checklist\" open"
              in page, page[:300])
        got = items(urls, ws, user)
        for label in ("Test numbers", "AI employee on the phone", "Your instructions", "Courses and batches",
                      "WhatsApp number", "Messages approved by Meta"):
            check(f"  to do: {label}", got[label].state == "todo", got.get(label))
        check("  sample brochures are only a note", got["Brochures"].state == "note", got["Brochures"])
        check("  all seven rules on", got["Automatic calls"].state == "ok", got["Automatic calls"])
        check("  credit isn't listed while credits are off", "Credit for calls" not in got)
        check("  nor the sheet while Google isn't set up", "Google Sheet" not in got)
        check("  no owner email: a note", got["Morning summary email"].state == "note", got["Morning summary email"])

        print("\ndone one by one")
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{+919800000601,+919800000602}' WHERE id = %s", ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, job_type, status) VALUES (%s, 'Swathi', %s,"
                          " 'paused') RETURNING id", ws, pipeline_train.PLACEMENT_JOB)[0][0]
        got = items(urls, ws, user)
        check("2 test numbers", got["Test numbers"].state == "ok" and "2 test numbers" in got["Test numbers"].detail)
        check("a paused Placement employee: still to do, and why", got["AI employee on the phone"].state == "todo"
              and "paused" in got["AI employee on the phone"].detail, got["AI employee on the phone"])
        admin(urls, "UPDATE employees SET status = 'live', instructions = 'Speak for MayInKrish.' WHERE id = %s", emp)
        got = items(urls, ws, user)
        check("  live with no number: still to do", "no phone number" in got["AI employee on the phone"].detail)
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918000000077', %s)",
              ws, emp)
        admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, sample) VALUES"
                    " (%s, 'CAD', current_date + 10, true), (%s, 'Java', current_date - 3, false)", ws, ws)
        got = items(urls, ws, user)
        check("live with a number: ready, named", got["AI employee on the phone"].state == "ok"
              and "Swathi" in got["AI employee on the phone"].detail and "+91" in got["AI employee on the phone"].detail,
              got["AI employee on the phone"])
        check("the instructions saved", got["Your instructions"].state == "ok")
        check("batches with a sample: a note saying so", got["Courses and batches"].state == "note"
              and "1 marked SAMPLE" in got["Courses and batches"].detail and "1 still to start"
              in got["Courses and batches"].detail, got["Courses and batches"])
        num = admin(urls, "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, verified_name, token,"
                          " connected_via) VALUES (%s, '1234567', '7654321', 'MayInKrish', '\\x00', 'admin')"
                          " RETURNING id", ws)[0][0]
        for t in pipeline_whatsapp.TEMPLATES[:3]:
            admin(urls, "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, status, base)"
                        " VALUES (%s, %s, %s, %s, 'APPROVED', %s)", ws, num, t.name, pipeline_whatsapp.LANGUAGE, t.name)
        admin(urls, "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, status, base)"
                    " VALUES (%s, %s, %s, 'te', 'APPROVED', %s)", ws, num, pipeline_whatsapp.TEMPLATES[3].name,
              pipeline_whatsapp.TEMPLATES[3].name)
        got = items(urls, ws, user)
        check("WhatsApp connected, by its name", got["WhatsApp number"].state == "ok"
              and got["WhatsApp number"].detail == "MayInKrish", got["WhatsApp number"])
        check("3 of 8 approved (another language doesn't count)", got["Messages approved by Meta"].state == "todo"
              and "3 of 8" in got["Messages approved by Meta"].detail, got["Messages approved by Meta"])
        for t in pipeline_whatsapp.TEMPLATES[3:]:
            admin(urls, "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, status, base)"
                        " VALUES (%s, %s, %s, %s, 'APPROVED', %s)", ws, num, t.name, pipeline_whatsapp.LANGUAGE, t.name)
        admin(urls, "UPDATE workspaces SET pipeline_rules = '{\"feedback\": false}' WHERE id = %s", ws)
        got = items(urls, ws, user)
        check("all 5 approved", got["Messages approved by Meta"].state == "ok")
        check("a rule switched off: named", got["Automatic calls"].state == "note"
              and "Feedback call" in got["Automatic calls"].detail, got["Automatic calls"])

        print("\nthe server's switches")
        got = items(urls, ws, user, credits_on=True, outbound_on=False, whatsapp_on=False, google_on=True)
        check("credits on, ₹0: add credit", got["Credit for calls"].state == "todo" and "₹0.00" in got["Credit for calls"].detail,
              got["Credit for calls"])
        check("calls out off on the server: to do", got["Automatic calls"].state == "todo")
        check("WhatsApp off on the server: one to-do, no template items", got["WhatsApp"].state == "todo"
              and "Messages approved by Meta" not in got)
        check("Google set up, no sheet: optional", got["Google Sheet"].state == "note"
              and "optional" in got["Google Sheet"].detail)

        print("\neverything done")
        admin(urls, "UPDATE pipeline_batches SET sample = false WHERE workspace_id = %s", ws)
        admin(urls, "UPDATE workspaces SET pipeline_rules = '{}' WHERE id = %s", ws)
        admin(urls, "UPDATE users SET email = 'owner@example.com' WHERE id = %s", user)
        got = items(urls, ws, user)
        left = [i.label for i in got.values() if i.state == "todo"]
        check("nothing left to do", not left, left)
        check("the owner's email named", "owner@example.com" in got["Morning summary email"].detail)
        page = owner.get("/pipeline").text
        check("the Overview says ready, folded", "Ready for the test calls" in page
              and "<details class=\"pl-checklist\">" in page, page[page.find("checklist"):][:300])


def main() -> int:
    with throwaway_database() as urls:
        flow(urls)
    print("\nall passed" if not failures else f"\n{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
