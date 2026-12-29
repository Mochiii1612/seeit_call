"""The Actions tab (AI Employee 2.0, phase 3; dashboard/actions.py), over HTTP against a throwaway database. Covered:
- every action an employee may take, each On, Off, Can't run (with why) or Not available yet on this server;
- a phone number, credit, a pause and the price rule moving an action between those;
- what it needs (the line, credit, WhatsApp, Google, Pipeline's Sheet and team updates);
- what went wrong in the last 7 days, with phone numbers masked;
- a viewer sees it all, someone from another business gets a 404.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_actions.py
"""

import tempfile
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import actions  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS  # noqa: E402
from test_knowledge import hire  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def item(text: str, key: str) -> str:
    """One action's <li> on the page."""
    start = text.find(f'id="action-{key}"')
    return "" if start < 0 else text[start:text.find("</li>", start)]


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(**extra):
        flags = {"OUTBOUND": "mock", "CREDITS": "1", **extra}
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   NUMBERS="0", HIRE_V2="1", NUMBER_REQUESTS="0", **flags),
                          sender=sender, fetch=fixture_fetch)

    now = datetime.now(timezone.utc)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000061")
        eid = hire(client, urls)
        page = f"/employees/{eid}"
        tab = f"{page}?tab=actions"
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]

        print("the Actions tab, just published")
        r = client.get(tab)
        text = r.text
        check("opens, between Instructions and Call settings",
              r.status_code == 200 and 'id="act-title"' in text
              and text.find("?tab=instructions") < text.find("?tab=actions") < text.find("?tab=behaviour"), r.status_code)
        keys = ["answer", "message", "book", "callbacks", "reminders", "campaigns", "pipeline", "whatsapp", "prices"]
        check("lists answering, messages, booking, call-backs, reminders, campaigns, Pipeline calls, WhatsApp, prices",
              all(f'id="action-{k}"' in text for k in keys),
              [k for k in keys if f'id="action-{k}"' not in text])
        check("  answering can't run: no phone number", "is-blocked" in item(text, "answer")
              and "No phone number" in item(text, "answer"), item(text, "answer"))
        check("  call-backs off until switched on in Calls out", "act-state is-off" in item(text, "callbacks"))
        check("  prices said as its facts give them, so passing price questions on is off",
              "act-state is-off" in item(text, "prices") and "It talks about prices itself" in item(text, "prices"))
        check("what it needs: no number (amber), credit below ₹50 (red), WhatsApp not linked",
              "No number yet" in text and "act-need is-warn" in text and "calls wait below ₹50" in text
              and "Not linked to this employee" in text)

        print("\na number, call-backs switched on, no credit")
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090061', %s)", ws, eid)
        db(urls, "INSERT INTO callout_settings (workspace_id, callbacks_on, on_since) VALUES (%s, true, now())"
                 " ON CONFLICT (workspace_id) DO UPDATE SET callbacks_on = true, on_since = now()", ws)
        text = client.get(tab).text
        check("answering is on", "act-state is-on" in item(text, "answer"), item(text, "answer"))
        check("call-backs can't run: credit below ₹50", "is-blocked" in item(text, "callbacks")
              and "Credit is below ₹50" in item(text, "callbacks"), item(text, "callbacks"))

        print("\ncredit added, the rule changed to 'the team says prices'")
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note)"
                 " VALUES (%s, 'adjustment', 50000, 'admin', 'test')", ws)
        post(client, f"{page}/prices", {"own": "team", "business": "say"})
        db(urls, "INSERT INTO unanswered_questions (workspace_id, employee_id, question, kind) VALUES"
                 " (%s, %s, 'what is the price', 'price')", ws, eid)
        text = client.get(tab).text
        check("call-backs on", "act-state is-on" in item(text, "callbacks"), item(text, "callbacks"))
        check("price questions passed to the team: on, 1 in the last 7 days",
              "act-state is-on" in item(text, "prices") and "1 in the last 7 days" in item(text, "prices"),
              item(text, "prices"))
        check("credit shown as ₹500.00", "₹500.00" in text)

        print("\nwhat went wrong")
        db(urls, "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts,"
                 " last_try_at, consent_at, result, closed_at) VALUES (%s, %s, '+919812345103', 'callback', 'gave_up',"
                 " %s, 3, %s, %s, 'No answer after 3 tries', %s)", ws, eid, now, now, now, now)
        db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number,"
                 " started_at, failure) VALUES (%s, %s, 'vobiz', gen_random_uuid()::text, 'inbound', '+919876543210',"
                 " %s, 'Sarvam credit exhausted')", ws, eid, now - timedelta(hours=1))
        db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number,"
                 " started_at, failure) VALUES (%s, %s, 'vobiz', gen_random_uuid()::text, 'inbound', '+919876543299',"
                 " %s, 'too old to show')", ws, eid, now - timedelta(days=9))
        text = client.get(tab).text
        check("a call-back that gave up and a call that broke off, newest first",
              "Call-back to" in text and "No answer after 3 tries" in text and "Sarvam credit exhausted" in text
              and text.find("Call-back to") < text.find("Sarvam credit exhausted"))
        check("  phone numbers masked", "+919812345103" not in text and "+919876543210" not in text
              and "103 gave up" in text)
        check("  nothing older than 7 days", "too old to show" not in text)
        check("  call-backs: 1 failed", "1 failed" in item(text, "callbacks"), item(text, "callbacks"))
        check("  answering: 1 in the last 7 days (the 9-day-old call left out)",
              "1 in the last 7 days" in item(text, "answer"), item(text, "answer"))

        print("\npaused")
        db(urls, "UPDATE employees SET status = 'paused' WHERE id = %s", eid)
        text = client.get(tab).text
        check("answering and call-backs can't run: Paused", "Paused" in item(text, "answer")
              and "Paused" in item(text, "callbacks") and "is-blocked" in item(text, "callbacks"))
        db(urls, "UPDATE employees SET status = 'live' WHERE id = %s", eid)

        print("\nthe Pipeline switched off for the business")
        check("before: Team updates in what it needs", "Team updates on WhatsApp" in text)
        db(urls, "UPDATE workspaces SET pipeline = false WHERE id = %s", ws)
        text = client.get(tab).text
        check("no Pipeline calls, no Team updates", 'id="action-pipeline"' not in text
              and "Team updates on WhatsApp" not in text)
        owner = dict(client.cookies)

    print("\ncalls out not on for this server")
    with TestClient(app(OUTBOUND="off", CAMPAIGNS="0"), follow_redirects=False, cookies=owner) as client:
        text = client.get(tab).text
        check("call-backs and reminders: Not available yet; no Campaigns row",
              "act-state is-server" in item(text, "callbacks") and "act-state is-server" in item(text, "reminders")
              and 'id="action-campaigns"' not in text)

    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000062') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer') RETURNING 1", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000062")
        print("\na viewer")
        r = client.get(tab)
        check("sees the Actions tab", r.status_code == 200 and 'id="action-answer"' in r.text, r.status_code)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000063")
        print("\nsomeone from another business")
        post(client, "/hire/new", {"words": WORDS, "website": ""})
        check("gets a 404 for Asha's Actions tab", client.get(tab).status_code == 404)
        check("  and for a made-up id", client.get("/employees/not-an-id?tab=actions").status_code == 404)

    print()
    check("the module says what it is", actions.__doc__ and "Actions" in actions.__doc__)


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
