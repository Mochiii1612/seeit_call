"""A made-up business with two weeks of calls, for looking at the dashboard on a laptop.

    venv/bin/python dev/demo_data.py            # adds "Sunrise Solar (demo)" to the local Postgres
    venv/bin/python dev/demo_data.py --reset    # deletes it and adds it again

then dev/run_dashboard.sh and open http://127.0.0.1:8090. The demo workspace is made through the
dashboard itself (a hire with the stand-in assistant, published), then filled straight in Postgres:
calls with transcripts, leads at every stage, call-backs on the calendar, questions it couldn't
answer, queued call-backs, credit, and a campaign with its list and script.

Every local account that signs in with Google (users with an email) is made an owner of it, first
in their list, so signing in lands there. Local only: refuses any database not on 127.0.0.1.
Made-up names and numbers (98000 xxxxx); no real business or person.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import uuid
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import call_fakes  # noqa: E402,F401  (fake keys: nothing here may reach a paid service)
import psycopg  # noqa: E402

warnings.filterwarnings("ignore")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard.otp import FakeSender  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402

ADMIN = "postgresql://postgres@127.0.0.1:55432/callvilo"
DASHBOARD = "postgresql://callvilo_dashboard@127.0.0.1:55432/callvilo"
NAME = "Sunrise Solar (demo)"
DEMO_PHONE = "9800000077"
IST = ZoneInfo("Asia/Kolkata")
LINE = "+918000000001"

PEOPLE = ["Ravi Kumar", "Lakshmi Devi", "Suresh Reddy", "Anitha Rao", "Mahesh Babu", "Padma Priya", "Kiran Goud",
          "Sowmya", "Venkat Naidu", "Harika", "Prakash", "Divya Sree", "Naresh", "Swapna", "Ramesh Chary", "Keerthi",
          "Srinivas", "Bhavani", "Arjun", "Meena", "Gopal", "Sirisha", "Raju", "Pavani", "Chandu", "Latha"]
AREAS = ["Kukatpally", "Miyapur", "Gachibowli", "Kondapur", "LB Nagar", "Uppal", "Dilsukhnagar", "Madhapur",
         "Ameerpet", "Secunderabad", "Kompally", "Manikonda"]
# What each caller wanted: shown as a lead's detail, and in its summary as "Asked about <about>".
NEEDS = [("3 kW rooftop for a house", "a 3 kW rooftop system for a house"),
         ("5 kW for a duplex", "a 5 kW system for a duplex"),
         ("Subsidy", "the solar subsidy"),
         ("Panel cleaning", "panel cleaning"),
         ("Inverter not charging", "an inverter that isn't charging"),
         ("2 kW for a small shop", "a 2 kW system for a small shop"),
         ("Comparing quotes", "prices, comparing quotes"),
         ("10 kW for an apartment block", "a 10 kW system for an apartment block")]
OUTCOMES = ["booked", "booked", "call_back", "call_back", "just_asking", "just_asking", "not_interested",
            "wrong_number", ""]
SUMMARIES = {
    "booked": "Asked about {need}; agreed to a site survey.",
    "call_back": "Asked about {need}; wants the team to call back with details.",
    "just_asking": "Asked about {need}; only gathering information for now.",
    "not_interested": "Asked about {need}; decided not to go ahead.",
    "wrong_number": "Called the wrong number.",
    "": "The call was cut before they said what they needed.",
}
TURNS = [
    ("agent", "నమస్కారం, Sunrise Solar నుండి Swathi. చెప్పండి, ఎలా help చేయగలను?"),
    ("caller", "Hi, I want solar for my house. My bill is around two thousand rupees."),
    ("agent", "Sure. Which area is your house in?"),
    ("caller", "{area}."),
    ("agent", "Thank you. For a bill like that, a 3 kW system usually fits. May I know your name?"),
    ("caller", "{name}."),
    ("agent", "Thanks, {first}. Our team can visit for a free site survey. Is tomorrow at 11 AM okay?"),
    ("caller", "Yes, that works."),
    ("agent", "Done. The team will come tomorrow at 11 AM. Anything else?"),
    ("caller", "No, thank you."),
]
QUESTIONS = ["Do you give EMI on the panels?", "How long is the warranty on the inverter?",
             "Can you install on a tin roof?", "Do you service panels you didn't install?",
             "What is the net metering process?"]


def local_only(url: str) -> None:
    if "@127.0.0.1:" not in url:
        raise SystemExit("demo data goes only into the laptop's Postgres (127.0.0.1)")


def number(i: int) -> str:
    return f"+9198000{10000 + i:05d}"


def make_workspace(clips: Path) -> uuid.UUID:
    """The workspace and its employee, made as an owner would: signed in, hired, published."""
    with psycopg.connect(ADMIN, autocommit=True) as a:  # its last code may be under 30 s old: a new one at once
        a.execute("DELETE FROM otp_challenges WHERE phone = %s", (f"+91{DEMO_PHONE}",))
    sender = FakeSender()
    app = create_app(settings(DASHBOARD, ASSISTANT="fake", CLIPS_DIR=str(clips), GREETING_CLIPS="fake",
                              **{"NUMBERS": "0", "HIRE_V2": "1", "NUMBER_REQUESTS": "0", "CAMPAIGNS": "1"}),
                     sender=sender, fetch=fixture_fetch)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, DEMO_PHONE)
        with psycopg.connect(ADMIN, autocommit=True) as a:
            ws = a.execute("SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                           " WHERE u.phone = %s ORDER BY m.created_at LIMIT 1", (f"+91{DEMO_PHONE}",)).fetchone()[0]
            a.execute("UPDATE workspaces SET name = %s, city = 'Hyderabad' WHERE id = %s", (NAME, ws))
            a.execute("UPDATE users SET name = 'Demo owner' WHERE phone = %s", (f"+91{DEMO_PHONE}",))
        r = post(client, "/hire/new", {"words": WORDS, "website": ""})
        eid = r.headers["location"].split("/")[2]
        wait_for_review(client, eid)
        post(client, f"/hire/{eid}/review", {
            "name": "Swathi", "business_name": "Sunrise Solar", "city": "Hyderabad",
            "opening_line": "Namaskaram, Sunrise Solar nundi Swathi. Meeku ela help cheyagalanu?", "voice": "priya",
            "lang_te": "1", "lang_en": "1", "lang_hi": "1", "primary": "te", "unknown_action": "message",
            "action": "live"})
        r = post(client, "/calls-out/campaigns", {"name": "December enquiries", "kind": "follow_up", "declare": "1",
                                                  "list_source": "enquiries", "employee_id": eid})
        cid = r.headers["location"].rsplit("/", 1)[-1]
        today = datetime.now(IST).date()
        rows = "\n".join(f"{n},{number(200 + i)[3:]},{(today - timedelta(days=i % 10)).strftime('%d/%m/%Y')},{AREAS[i % 12]}"
                         for i, n in enumerate(PEOPLE[:14]))
        body = f"Name,Mobile,Enquiry date,Area\n{rows}\n9800,12345,,\n".encode()
        boundary = "----demo"
        data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{client.cookies.get('cv_csrf')}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"december.csv\"\r\n\r\n"
                ).encode() + body + f"\r\n--{boundary}--\r\n".encode()
        client.post(f"/calls-out/campaigns/{cid}/upload", content=data, headers={
            "content-type": f"multipart/form-data; boundary={boundary}", "origin": "http://testserver"})
        post(client, f"/calls-out/campaigns/{cid}/script", {
            "action": "save", "employee_id": eid, "close": "book", "offer": "rooftop solar for homes, with a free site visit",
            "opening": "You asked us about {offer}. Is now a good time?", "question_0": "Is it for your own home?",
            "question_1": "Roughly what is your monthly electricity bill?", "if_0": "Too costly",
            "say_0": "The team can explain the options at the visit.", "if_1": "I'm busy",
            "say_1": "No problem. When is a better time to call?", "rule_0": "Never promise a subsidy amount.",
            "max_minutes": "5", "language": "en"})
        post(client, "/calls-out/campaigns", {"name": "Service reminders", "kind": "reminder", "declare": "1",
                                              "list_source": "customers", "employee_id": eid})
    return ws


def fill(ws: uuid.UUID) -> None:
    rng = random.Random(7)
    now = datetime.now(IST)
    with psycopg.connect(ADMIN, autocommit=True) as a:
        eid = a.execute("SELECT id FROM employees WHERE workspace_id = %s", (ws,)).fetchone()[0]
        keys = [k for (k,) in a.execute("SELECT key FROM employee_fields WHERE employee_id = %s ORDER BY position", (eid,))]
        a.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor) VALUES (%s, 'topup', 150000,"
                  " 'Demo credit', 'admin')", (ws,))
        for i in range(34):
            name, area, (need, about) = PEOPLE[i % len(PEOPLE)], AREAS[i % len(AREAS)], NEEDS[i % len(NEEDS)]
            outcome = OUTCOMES[rng.randrange(len(OUTCOMES))] if i > 3 else ["booked", "call_back", "booked", "just_asking"][i]
            started = now - timedelta(days=rng.randint(0, 13) if i > 3 else 0, hours=rng.randint(0, 9),
                                      minutes=rng.randint(0, 59))
            seconds = rng.randint(25, 290) if outcome else rng.randint(4, 20)
            caller = number(i)
            call = a.execute(
                "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number, to_number,"
                " started_at, ended_at, duration_s, language, languages, end_reason, summary, outcome)"
                " VALUES (%s, %s, 'vobiz', %s, 'inbound', %s, %s, %s, %s, %s, %s, %s, 'caller hung up', %s, %s) RETURNING id",
                (ws, eid, f"demo-{uuid.uuid4().hex}", caller, LINE, started, started + timedelta(seconds=seconds), seconds,
                 "te-IN" if i % 3 else "en-IN", ["te-IN", "en-IN"] if i % 3 else ["en-IN"],
                 SUMMARIES[outcome].format(need=about), outcome)).fetchone()[0]
            first = name.split()[0]
            turns = TURNS if outcome else TURNS[:2]
            for n, (who, text) in enumerate(turns):
                a.execute("INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text, at_ms) VALUES"
                          " (%s, %s, %s, %s, %s, %s)", (ws, call, n, who, text.format(area=area, name=name, first=first),
                                                         n * 6500))
            if outcome in ("booked", "call_back", "just_asking", "not_interested"):
                values = {"name": name, "locality": area, "area": area, "need": need, "requirement": need,
                          "monthly_bill": f"{rng.choice([1200, 1800, 2500, 3400, 5200]):,} rupees"}
                fields = {k: values[k] for k in keys if k in values} or {"name": name, "need": need}
                when = (now + timedelta(days=rng.randint(0, 6))).replace(hour=rng.choice([10, 11, 12, 15, 16]), minute=0,
                                                                         second=0, microsecond=0)
                a.execute("INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome,"
                          " callback_at, done, done_at, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                          (ws, call, eid, caller, json.dumps(fields), outcome,
                           when if outcome in ("booked", "call_back") else None, i % 5 == 4,
                           started + timedelta(days=1) if i % 5 == 4 else None, started))
            if i % 6 == 2:
                a.execute("INSERT INTO unanswered_questions (workspace_id, employee_id, call_id, turn_n, question, language,"
                          " created_at) VALUES (%s, %s, %s, 3, %s, 'en', %s)",
                          (ws, eid, call, QUESTIONS[(i // 6) % len(QUESTIONS)], started))
        for i, (status, hours) in enumerate((("queued", 2), ("queued", 5), ("done", -20), ("gave_up", -30))):
            a.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts,"
                      " consent_at, consent_said, result, closed_at) VALUES (%s, %s, %s, 'callback', %s, %s, %s, %s,"
                      " 'Please call me back tomorrow', %s, %s)",
                      (ws, eid, number(100 + i), status, now + timedelta(hours=hours), 0 if status == "queued" else 3,
                       now - timedelta(days=1), "" if status == "queued" else
                       ("Spoke to them" if status == "done" else "No answer after 3 tries"),
                       None if status == "queued" else now + timedelta(hours=hours)))
        # Signing in with Google on this laptop lands in the demo first.
        a.execute("INSERT INTO memberships (workspace_id, user_id, role, created_at) SELECT %s, u.id, 'owner',"
                  " '2000-01-01' FROM users u WHERE u.email IS NOT NULL ON CONFLICT (workspace_id, user_id) DO NOTHING",
                  (ws,))


def remove() -> None:
    with psycopg.connect(ADMIN, autocommit=True) as a:
        for (ws,) in a.execute("SELECT id FROM workspaces WHERE name = %s", (NAME,)).fetchall():
            a.execute("SET session_replication_role = replica")  # past the triggers that guard history
            for table in ("transcript_turns", "unanswered_questions", "leads", "outbound_calls", "credit_ledger",
                          "calls", "test_calls", "campaign_contacts", "campaigns", "facts", "knowledge_sources",
                          "employee_fields", "employee_versions", "activity_log", "usage_log", "sessions"):
                try:
                    a.execute(f"DELETE FROM {table} WHERE workspace_id = %s", (ws,))
                except psycopg.errors.UndefinedColumn:
                    pass
            a.execute("DELETE FROM employees WHERE workspace_id = %s", (ws,))
            a.execute("DELETE FROM memberships WHERE workspace_id = %s", (ws,))
            a.execute("DELETE FROM workspaces WHERE id = %s", (ws,))
            a.execute("SET session_replication_role = origin")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="delete the demo workspace first")
    args = parser.parse_args()
    local_only(ADMIN)
    with psycopg.connect(ADMIN) as a:
        exists = a.execute("SELECT 1 FROM workspaces WHERE name = %s", (NAME,)).fetchone()
    if exists and not args.reset:
        print(f"{NAME} is already here (--reset to make it again)")
        return 0
    if exists:
        remove()
    with tempfile.TemporaryDirectory() as clips:
        ws = make_workspace(Path(clips))
    fill(ws)
    print(f"{NAME} made. dev/run_dashboard.sh, then http://127.0.0.1:8090: sign in with Google, or with"
          f" {DEMO_PHONE} (the code is printed in the dashboard's terminal)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
