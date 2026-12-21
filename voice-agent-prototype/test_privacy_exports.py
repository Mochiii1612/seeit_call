"""Phone numbers in downloads (21 Dec 2026): the Leads, Conversations and Calendar-day spreadsheets are
masked for everyone, and full numbers are one explicit, owner-only, confirmed, logged request.

  - GET /leads.csv, /conversations.csv, /calendar/day.csv: masked for an owner, a manager and a viewer,
    whatever the address says (?numbers=full and the like are ignored); not just the Phone column but any
    number said in a call's summary or typed into a detail; never cached; the file is otherwise as it was
    (columns, filters, a formula-looking value made harmless);
  - POST /leads-full.csv, /conversations-full.csv, /calendar/day-full.csv: the owner, with the tick,
    the page's CSRF token and the site's own origin gets every number in full, as its own file, with the
    page's filters; nobody else does (manager, viewer 403); no tick 400; no token or another site's origin
    403; signed out to sign-in; and each download is in Activity first (who, what, how many) while a refused
    one leaves nothing;
  - another workspace's owner gets only their own data, and the log entry is theirs;
  - the pages: the Full numbers button for the owner alone; the plain Download CSV link stays the masked one.

Needs the laptop's Postgres (dev/compose.yaml).

    python test_privacy_exports.py
"""

import csv
import io
import json
import re
import sys
import warnings
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import leads  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import ORIGIN, post, settings, sign_in  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")
FULL = re.compile(r"\+91\d{10}")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def unmasked(text: str) -> list[str]:
    """Any mobile number in `text` that is not masked (the masks hold bullets, so no digit run is left)."""
    return [m.group(0) for m in leads.PHONE_IN_TEXT.finditer(text)]


def pure() -> None:
    print("masking a number inside text")
    check("a summary's number, in each way it is written",
          leads.mask_in_text("call 98765 43210, or +91 98765-43210, or 919876543210, or 9876543210 today")
          == "call +91 98••• ••210, or +91 98••• ••210, or +91 98••• ••210, or +91 98••• ••210 today")
    check("  not the digits of something longer, nor an amount or a date",
          leads.mask_in_text("order 12345678901234 for 1,90,000 rupees on 2026-12-21, 5 kW") == "order 12345678901234 for 1,90,000 rupees on 2026-12-21, 5 kW")
    check("  empty and missing text", leads.mask_in_text("") == "" and leads.mask_in_text(None) == "")


def pages(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "1"}), sender=sender, watch_notices=False)
    today = datetime.now(IST).date()
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000096")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id WHERE u.phone = '+919800000096'")[0][0]
        db(urls, "UPDATE workspaces SET timezone = 'Asia/Kolkata' WHERE id = %s", ws)
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        for pos, (key, label) in enumerate((("name", "Name"), ("alt", "Alternate number"))):
            db(urls, "INSERT INTO employee_fields (workspace_id, employee_id, key, label, position) VALUES (%s, %s, %s, %s, %s)", ws, emp, key, label, pos)

        def make(ws_, emp_, name, number, direction, at, summary, outcome, fields):
            call = db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number, to_number, started_at,"
                            " duration_s, summary) VALUES (%s, %s, 'vobiz', %s, %s, %s, '+918047090091', %s, 60, %s) RETURNING id",
                      ws_, emp_, f"px-{name}-{number}", direction, number, at, summary)[0][0]
            if outcome:
                db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome) VALUES (%s, %s, %s, %s, %s, %s)",
                   ws_, call, emp_, number, json.dumps(fields), outcome)

        noon = datetime.combine(today, time(12, 0), IST)
        make(ws, emp, "Anil", "+919811200001", "inbound", noon, "Asked about panels; call him on 98765 43210 after 5.", "booked",
             {"name": "Anil Rao", "alt": "+91 98765 43211"})
        make(ws, emp, "Meena", "+919811200002", "outbound", noon + timedelta(minutes=5), "Wants a call back, number 9811200002.", "call_back",
             {"name": "=SUM(1+1)", "alt": ""})
        make(ws, emp, "Ravi", "+919811200003", "inbound", noon + timedelta(minutes=10), "Just asking.", "just_asking", {"name": "Ravi"})
        make(ws, emp, "Nobody", "+919811200004", "inbound", noon + timedelta(minutes=15), "Hung up.", None, {})
        mine = [f"+91981120000{n}" for n in range(1, 5)]

        # another workspace, with numbers of its own
        owner_cookies = dict(client.cookies)
        client.cookies.clear()
        sign_in(client, sender, "9800000097")
        ws2 = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id WHERE u.phone = '+919800000097'")[0][0]
        db(urls, "UPDATE workspaces SET timezone = 'Asia/Kolkata' WHERE id = %s", ws2)
        emp2 = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Asha', 'live') RETURNING id", ws2)[0][0]
        make(ws2, emp2, "Other", "+919822200001", "inbound", noon, "Belongs to the other workspace.", "booked", {"name": "Other"})
        other_cookies = dict(client.cookies)
        client.cookies.clear()
        client.cookies.update(owner_cookies)

        exports = {
            "leads": ("/leads.csv", "/leads-full.csv", "leads.exported_full", "/leads"),
            "conversations": ("/conversations.csv", "/conversations-full.csv", "conversations.exported_full", "/conversations"),
            "calendar day": (f"/calendar/day.csv?d={today.isoformat()}", f"/calendar/day-full.csv?d={today.isoformat()}", "calendar.exported_full",
                             f"/calendar/day?d={today.isoformat()}"),
        }
        logged = lambda action, w=ws: db(urls, "SELECT count(*) FROM activity_log WHERE action = %s AND workspace_id = %s", action, w)[0][0]  # noqa: E731
        no_token = lambda url, body: client.post(url, data=body, headers={"origin": ORIGIN})  # noqa: E731

        print("\nthe plain downloads: masked for every role")
        for role in ("owner", "manager", "viewer"):
            db(urls, "UPDATE memberships SET role = %s WHERE workspace_id = %s", role, ws)
            for name, (get_url, _, _, _) in exports.items():
                for suffix in ("", "&numbers=full&full=1&full_numbers=1&confirm=1" if "?" in get_url else "?numbers=full&full=1&full_numbers=1&confirm=1"):
                    r = client.get(get_url + suffix)
                    body = r.text
                    check(f"{role}, {name}{' (with options in the address)' if suffix else ''}: masked, no number in full, none said in a summary or a detail",
                          r.status_code == 200 and FULL.search(body) is None and unmasked(body) == [] and "+91 98••• ••" in body
                          and r.headers.get("cache-control") == "no-store" and "full-numbers" not in r.headers.get("content-disposition", ""),
                          (r.status_code, unmasked(body)[:3], body[:200]))
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)

        print("\nthe files are otherwise as they were")
        rows = list(csv.reader(io.StringIO(client.get("/leads.csv").text)))
        check("leads: its columns, one row for each of the three leads, a formula-looking name made harmless, the phone column masked",
              rows[0] == ["When", "Phone", "Name", "Alternate number", "Check this", "Outcome", "Summary", "Done"] and len(rows) == 4
              and any(r[2] == "'=SUM(1+1)" for r in rows) and all(r[1].startswith("+91 98••• ••") for r in rows[1:]), rows[:2])
        anil = next(r for r in rows if "Anil" in r[2])
        check("  the number typed into a detail and the one in the summary, masked in place (a value starting + keeps its quote, as ever)",
              anil[3] == "'+91 98••• ••211" and "+91 98••• ••210" in anil[6], anil)
        calls = list(csv.reader(io.StringIO(client.get("/conversations.csv").text)))
        check("conversations: its columns, 4 calls, the direction kept", calls[0][:3] == ["When", "Phone", "Name"] and calls[0][-1] == "Direction" and len(calls) == 5
              and {r[-1] for r in calls[1:]} == {"Incoming", "Outgoing"})
        check("  and its filter still works (outgoing only)", len(list(csv.reader(io.StringIO(client.get("/conversations.csv?dir=out").text)))) == 2)
        check("  the calendar day: the same 4 calls", len(list(csv.reader(io.StringIO(client.get(exports["calendar day"][0]).text)))) == 5)

        print("\nthe owner's full-number request")
        for name, (get_url, post_url, action, _) in exports.items():
            before = logged(action)
            r = post(client, post_url, {})
            check(f"{name}, no tick: refused (400), nothing handed over, nothing logged", r.status_code == 400 and FULL.search(r.text) is None and logged(action) == before)
            r = post(client, post_url, {"confirm": "0"})
            check("  a tick that isn't one: the same", r.status_code == 400 and logged(action) == before)
            r = no_token(post_url, {"confirm": "1"})
            check("  without the page's token: refused (403)", r.status_code == 403 and FULL.search(r.text) is None and logged(action) == before, r.status_code)
            r = client.post(post_url, data={"confirm": "1", "csrf": client.cookies.get("cv_csrf")}, headers={"origin": "https://evil.example"})
            check("  from another site: refused (403)", r.status_code == 403 and FULL.search(r.text) is None and logged(action) == before, r.status_code)
            r = post(client, post_url, {"confirm": "1"})
            body = r.text
            check("  the owner, ticked, with the token: every number in full, as its own file, never cached",
                  r.status_code == 200 and all(n in body for n in (mine[:3] if name == "leads" else mine)) and "98765 43210" in body
                  and "full-numbers.csv" in r.headers.get("content-disposition", "")
                  and r.headers.get("cache-control") == "no-store" and r.headers["content-type"].startswith("text/csv"), (r.status_code, body[:200]))
            check("  none of the other workspace's numbers in it", "+919822200001" not in body and "Belongs to the other" not in body)
            row = db(urls, "SELECT after, target FROM activity_log WHERE action = %s AND workspace_id = %s ORDER BY at DESC LIMIT 1", action, ws)
            expected = 3 if name == "leads" else 4
            check(f"  and it is logged first: who, what, how many ({expected})", logged(action) == before + 1 and row and f"{expected} rows" in row[0][0], row)
            check("  as many rows as the masked file", len(list(csv.reader(io.StringIO(body)))) == len(list(csv.reader(io.StringIO(client.get(get_url).text)))))
        r = post(client, "/leads-full.csv?outcome=booked", {"confirm": "1"})
        check("the page's filter travels with the request (leads, booked only: one row)", len(list(csv.reader(io.StringIO(r.text)))) == 2 and "+919811200001" in r.text and "+919811200003" not in r.text)
        r = post(client, "/conversations-full.csv?dir=out", {"confirm": "1"})
        check("  conversations, outgoing only", len(list(csv.reader(io.StringIO(r.text)))) == 2 and "+919811200002" in r.text)
        kept = dict(client.cookies)
        client.cookies.clear()
        for name, (_, post_url, action, _) in exports.items():
            before = logged(action)
            r = client.post(post_url, data={"confirm": "1"}, headers={"origin": ORIGIN})
            check(f"signed out, {name}: sent to sign in, nothing given, nothing logged", r.status_code == 303 and "/login" in r.headers["location"] and logged(action) == before)
            check("  and the plain download too", client.get(exports[name][0]).status_code == 303)
        client.cookies.update(kept)

        print("\nmanager and viewer ask anyway")
        for role in ("manager", "viewer"):
            db(urls, "UPDATE memberships SET role = %s WHERE workspace_id = %s", role, ws)
            for name, (_, post_url, action, _) in exports.items():
                before = logged(action)
                r = post(client, post_url, {"confirm": "1"})
                check(f"{role}, {name}: refused (403), no number, nothing logged", r.status_code == 403 and FULL.search(r.text) is None and logged(action) == before, r.status_code)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)

        print("\nanother workspace")
        client.cookies.clear()
        client.cookies.update(other_cookies)
        for name, (get_url, post_url, action, _) in exports.items():
            masked = client.get(get_url).text
            before_mine, before_theirs = logged(action), logged(action, ws2)
            r = post(client, post_url, {"confirm": "1"})
            body = r.text
            check(f"{name}: their own owner gets their own numbers in full, and none of the first workspace's",
                  r.status_code == 200 and "+919822200001" in body and not any(n in body for n in mine) and "Anil" not in body and "Belongs to the other" in body, body[:200])
            check("  logged in their workspace, not the other", logged(action, ws2) == before_theirs + 1 and logged(action) == before_mine)
            check("  and their plain download is masked and has only theirs", FULL.search(masked) is None and "Anil" not in masked and "+91 98••• ••001" in masked)
        client.cookies.clear()
        client.cookies.update(owner_cookies)

        print("\nthe pages")
        for role in ("owner", "manager", "viewer"):
            db(urls, "UPDATE memberships SET role = %s WHERE workspace_id = %s", role, ws)
            for name, (get_url, post_url, _, page) in exports.items():
                html = client.get(page).text
                check(f"{role}, {name} page: the plain Download CSV is the masked link; the Full numbers request is the owner's alone",
                      get_url.split("?")[0] in html.replace("&amp;", "&") and ("Full numbers…" in html) == (role == "owner")
                      and (post_url.split("?")[0] in html.replace("&amp;", "&")) == (role == "owner") and "Phone numbers are masked in this file" in html, (page, role))
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
        html = client.get("/leads").text
        check("the owner's box warns, asks for the tick and carries the token",
              "This file will contain your customers" in html and 'name="confirm"' in html and "recorded in Activity" in html and 'name="csrf"' in html)


def main() -> None:
    pure()
    with throwaway_database() as urls:
        pages(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
