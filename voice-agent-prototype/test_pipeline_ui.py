"""The Pipeline redesign (27 Dec 2026): phase 1, the shared header and the bell; phase 2, the Overview; phase 3, People.

Against a throwaway database (nothing sent anywhere): every Pipeline page (the six tabs and a person's page) has the
breadcrumb, the search (to People), the bell and the six tabs with the right one marked; the bell lists calls, WhatsApp
messages and resumes of the last 7 days and the team's late to-dos, newest first, never the team's own changes, the
AI's planning notes, older events or another workspace's; it counts what is new to each person; "Mark all as read"
(CSRF checked) clears the count for that person only, back on the page it was pressed on; something newer counts again. The Overview: the four cards (total, +new in 7 days, calls today, interested,
enrolled, each linking to its list), the funnel for 7 days, 30 days or all time, what is up next for the AI (rule calls
and WhatsApp messages), the lists, quick actions and the test numbers saying nobody is messaged or called while there are none.
Phase 3, People: the cards, the eight columns (owner = who does the next step), the filters (type, stage, last activity,
resume, WhatsApp allowed, contact stopped) alone and together, search by number with spaces or +91, pages of 25 keeping
the filters, a row's Mark no back to the same list (never to another site), Add a person refused for a number off the
test list with the form open again; a person's page: contact, AI summary, a recorded call's player, the timeline's
filter, the latest WhatsApp messages, the resume, the actions by kind, and none for someone who can't change things.

    python test_pipeline_ui.py
"""

import sys
import warnings

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import ORIGIN, SECRET, sign_in  # noqa: E402

failures = 0
TABS = ("/pipeline", "/pipeline/people", "/pipeline/todo", "/pipeline/calls", "/pipeline/whatsapp", "/pipeline/train")
LABELS = ("Overview", "People", "To-do", "Calls", "WhatsApp", "Train the AI")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def bell_count(html: str) -> int:
    start = html.find('class="plx-bell-dot">')
    if start < 0:
        return 0
    return int(html[start + len('class="plx-bell-dot">'):].split("<", 1)[0].replace("+", ""))


def kpi(html: str, label: str) -> tuple[str, str, str]:
    """One coloured card: (where it links, its number, its note)."""
    part = html.split(f'<span class="plx-kpi-label">{label}</span>', 1)[1]
    head = html.split(f'<span class="plx-kpi-label">{label}</span>', 1)[0].rsplit('<a class="plx-kpi', 1)[1]
    value = part.split('<span class="plx-kpi-value">', 1)[1].split("<", 1)[0].strip()
    note = part.split('<span class="plx-kpi-note">', 1)[1].split("<", 1)[0].strip()
    return head.split('href="', 1)[1].split('"', 1)[0], value, note


def funnel(html: str) -> list[str]:
    block = html.split('<ol class="plx-funnel">', 1)[1].split("</ol>", 1)[0]
    return [b.split("</strong>", 1)[0] for b in block.split("<strong>")[1:]]


def rows(html: str) -> dict[str, str]:
    """People's table: each row's HTML by the name shown."""
    if '<tbody>' not in html:
        return {}
    body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return {r.split("<strong>", 1)[1].split("</strong>", 1)[0]: r for r in body.split("<tr>")[1:]}


def act(client, path: str, what: str, referer: str, back: str = "list"):
    token = client.cookies.get("cv_csrf")
    return client.post(path, data={"csrf": token, "what": what, "back": back}, headers={"origin": ORIGIN, "referer": referer})


def seen(client, referer: str = ""):
    """Mark all as read, pressed on a page (its address in the referer)."""
    token = client.cookies.get("cv_csrf")
    return client.post("/pipeline/notifications/seen", data={"csrf": token},
                       headers={"origin": ORIGIN, **({"referer": referer} if referer else {})})


def flow(urls) -> None:
    sender = FakeSender()
    config = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": urls.dashboard,
                                      "CALLVILO_SECRET": SECRET, "OTP_SENDER": "dev"})

    def app():
        return create_app(config, sender=sender, watch_pipeline=False, watch_whatsapp=False, watch_notices=False,
                          sync_calendars=False)

    with TestClient(app(), follow_redirects=False) as owner, TestClient(app(), follow_redirects=False) as manager, \
            TestClient(app(), follow_redirects=False) as other:
        sign_in(owner, sender, "9800000097")
        ws, me = admin(urls, "SELECT m.workspace_id, u.id FROM memberships m JOIN users u ON u.id = m.user_id"
                             " WHERE u.phone = '+919800000097'")[0]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now()"
                    " WHERE id = %s", ws)
        mgr = admin(urls, "INSERT INTO users (phone) VALUES ('+919800000098') RETURNING id")[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'manager')", ws, mgr)
        sign_in(manager, sender, "9800000098")
        sign_in(other, sender, "9800000099")
        ws2 = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000099'")[0][0]
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now() WHERE id = %s", ws2)

        def person(w, phone, name):
            return admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, segment) VALUES (%s, %s, %s,"
                               " 'interested') RETURNING id", w, phone, name)[0][0]

        ravi, priya = person(ws, "+919800000701", "Ravi"), person(ws, "+919800000702", "")
        stranger = person(ws2, "+919800000703", "Elsewhere")
        ev = ("INSERT INTO pipeline_events (workspace_id, person_id, at, kind, summary)"
              " VALUES (%s, %s, now() - %s::interval, %s, %s)")
        admin(urls, ev, ws, ravi, "3 hours", "call", "Talked for 2 min about Java.")
        admin(urls, ev, ws, ravi, "2 hours", "whatsapp", "Tapped YES.")
        admin(urls, ev, ws, priya, "1 hour", "resume", "resume.pdf received.")
        admin(urls, ev, ws, ravi, "30 minutes", "team", "Marked enrolled by the owner.")
        admin(urls, ev, ws, ravi, "20 minutes", "rule", "AI call planned.")
        admin(urls, ev, ws, ravi, "8 days", "call", "An old call.")
        admin(urls, ev, ws2, stranger, "1 hour", "call", "Another workspace's call.")
        task = ("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at)"
                " VALUES (%s, %s, %s, %s, %s, now() + %s::interval)")
        admin(urls, task, ws, ravi, "price_asked", "Call back: price asked", "team", "-90 minutes")
        admin(urls, task, ws, priya, "review_resume", "Review resume", "team", "4 hours")
        admin(urls, task, ws, priya, "ai_call", "AI call due", "ai", "-1 hour")

        print("the header on every Pipeline page")
        for path, label in zip(TABS, LABELS):
            html = owner.get(path).text
            check(f"{path}: breadcrumb, search, bell, six tabs, {label} marked", 'class="plx-crumb"' in html
                  and 'action="/pipeline/people" role="search"' in html and 'class="plx-bell"' in html
                  and all(f'href="{p}"' in html for p in TABS)
                  and f'class="is-on" aria-current="page">' in html
                  and html.split('class="is-on" aria-current="page">', 1)[-1].split("</a>", 1)[0].endswith(f"<span>{label}</span>"),
                  html[:200])
        html = owner.get(f"/pipeline/people/{ravi}").text
        check("a person's page: the header, People marked, the person's name as title",
              "<h1>Ravi</h1>" in html and html.split('class="is-on" aria-current="page">', 1)[-1].split("</a>", 1)[0]
              .endswith("<span>People</span>") and 'class="plx-person-meta"' in html)
        check("the search goes to People and finds by name", "Ravi" in owner.get("/pipeline/people?q=Ravi").text)

        print("\nthe bell")
        html = owner.get("/pipeline").text
        menu = html.split('class="plx-bell-menu"', 1)[1].split("</details>", 1)[0]
        check("4 new: the call, the WhatsApp tap, the resume, the late to-do", bell_count(html) == 4, bell_count(html))
        check("  newest first, with who and what", menu.index("No name yet · Resume received") < menu.index("Ravi · Overdue")
              < menu.index("Ravi · WhatsApp") < menu.index("Ravi · Call"), menu[:600])
        check("  each links to the person", f'href="/pipeline/people/{ravi}"' in menu and f'href="/pipeline/people/{priya}"' in menu)
        check("  the late to-do marked late", 'is-new is-late' in menu)
        check("  not the team's own change, the AI's plan, an AI to-do, a to-do not yet due, an old event or another"
              " workspace's", not any(t in menu for t in ("Marked enrolled", "AI call planned", "AI call due",
                                                           "Review resume", "An old call", "Another workspace")))
        check("the manager sees the same 4", bell_count(manager.get("/pipeline").text) == 4)
        check("another workspace's bell has only its own call", bell_count(other.get("/pipeline").text) == 1)

        print("\nmark all as read")
        r = owner.post("/pipeline/notifications/seen", data={"csrf": "wrong"})
        check("a wrong CSRF token refused", r.status_code == 403, r.status_code)
        r = seen(owner, "http://127.0.0.1:8090/pipeline/todo")
        check("back to the page it was pressed on", r.status_code == 303 and r.headers["location"] == "/pipeline/todo",
              (r.status_code, r.headers.get("location")))
        r = seen(owner, "https://evil.example/x")
        check("  never to another site", r.headers["location"] == "/pipeline")
        html = owner.get("/pipeline").text
        check("the owner's count is 0, the list still there", bell_count(html) == 0 and "Ravi · Call" in html
              and "Mark all as read" not in html)
        check("  the manager's still 4", bell_count(manager.get("/pipeline").text) == 4)
        admin(urls, ev, ws, priya, "0 minutes", "whatsapp", "Tapped NO.")
        check("something newer counts again: 1", bell_count(owner.get("/pipeline").text) == 1)

        print("\nthe Overview")
        anil = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, segment, created_at) VALUES"
                           " (%s, '+919800000704', 'Anil', 'enrolled', now() - interval '10 days') RETURNING id", ws)[0][0]
        old_one = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, segment, created_at) VALUES"
                              " (%s, '+919800000705', 'Old', 'no', now() - interval '20 days') RETURNING id", ws)[0][0]
        admin(urls, ev, ws, anil, "2 days", "call", "Joined the CAD batch.")
        admin(urls, ev, ws, old_one, "9 days", "call", "Said no.")
        admin(urls, ev, ws, ravi, "1 minute", "call", "Called again today.")
        admin(urls, task, ws, anil, "batch_reminder", "Batch reminder call", "ai", "20 hours")
        admin(urls, task, ws, anil, "wa_batch_reminder", "Batch reminder on WhatsApp", "ai", "20 hours")
        html = owner.get("/pipeline").text
        check("the cards: total 4 (+2 in 7 days) to People", kpi(html, "Total people")
              == ("/pipeline/people", "4", "+2 in the last 7 days"), kpi(html, "Total people"))
        today_calls = admin(urls, "SELECT count(*) FROM pipeline_events WHERE workspace_id = %s AND kind = 'call'"
                                  " AND at >= date_trunc('day', now() AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'Asia/Kolkata'",
                            ws)[0][0]
        check("  calls today, to Calls", kpi(html, "Calls today")[:2] == ("/pipeline/calls", str(today_calls)),
              (kpi(html, "Calls today"), today_calls))
        check("  interested 2, to that list", kpi(html, "Interested")[:2] == ("/pipeline/people?list=interested", "2"))
        check("  enrolled 1, to that list", kpi(html, "Enrolled")[:2] == ("/pipeline/people?list=enrolled", "1"))
        check("the funnel, 7 days: 2 on calls, 2 interested, 1 enrolled", funnel(html) == ["2", "2", "1"], funnel(html))
        check("  all time: the old caller too, 3", funnel(owner.get("/pipeline?range=all").text) == ["3", "2", "1"])
        check("  an unknown period: 7 days", funnel(owner.get("/pipeline?range=bogus").text) == ["2", "2", "1"]
              and 'href="/pipeline?range=7" class="is-on"' in owner.get("/pipeline?range=bogus").text)
        upcoming = html.split('id="upcoming-heading"', 1)[1].split("</section>", 1)[0]
        check("up next for the AI: the batch reminder call (scheduled) and the WhatsApp one; the team's not",
              "Batch reminder" in upcoming and "Scheduled" in upcoming and "Batch reminder on WhatsApp" in upcoming
              and ">WhatsApp</span>" in upcoming and "Review resume" not in upcoming, upcoming[:500])
        lists = html.split('id="lists-heading"', 1)[1].split("</section>", 1)[0]
        check("the lists link to People", 'href="/pipeline/people?list=interested"' in lists
              and 'href="/pipeline/people?list=hod_meeting"' in lists)
        check("quick actions: add, brochure, sheet, reports", all(h in html for h in (
            'href="/pipeline/people#add"', 'href="/pipeline/whatsapp#brochures"', 'href="/performance"')))
        check("test numbers: with none, nobody is messaged or called", "With none, nobody is messaged or called" in html
              and 'action="/pipeline/pilot"' in html)
        check("how calls are sorted, folded", '<details class="plx-card plx-how">' in html and "Under 30 seconds" in html)

        print("\nPeople")
        html = owner.get("/pipeline/people").text
        check("the cards: total 4 (4 students, 0 HODs), interested 2, waiting 0, enrolled 1", kpi(html, "Total people")
              == ("/pipeline/people", "4", "4 students · 0 HODs") and kpi(html, "Interested")[1] == "2"
              and kpi(html, "Waiting for reply")[:2] == ("/pipeline/people?list=waiting_reply", "0")
              and kpi(html, "Enrolled")[1] == "1", (kpi(html, "Total people"), kpi(html, "Interested")))
        heads = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        check("the columns: person, type, college, contact, stage, owner, last activity, next action",
              all(f'<th scope="col">{c}</th>' in heads for c in ("Person", "Type", "College", "Contact", "Stage", "Owner",
                                                                  "Last activity", "Next action")))
        table = rows(html)
        check("everyone, the latest activity first: Priya (her NO just now), then Ravi (a minute ago)",
              list(table)[:2] == ["No name yet", "Ravi"]
              and set(table) == {"Ravi", "No name yet", "Anil", "Old"}, list(table))
        check("  owner: whoever does the next step (Ravi: the team's price call; Priya: the AI's call; Old: nobody)",
              "</svg>Team</span>" in table["Ravi"] and "</svg>AI</span>" in table["No name yet"]
              and 'class="pl-muted">—</span>' in table["Old"])
        check("  last activity and the next action with its time", "1 min ago" in table["Ravi"]
              and "Call back: price asked" in table["Ravi"] and "Nothing planned" in table["Old"])
        check("  numbers masked", "+919800000701" not in html and "+91 98" in table["Ravi"])
        check("  each row opens the person, and its menu has the actions",
              f'href="/pipeline/people/{ravi}"' in table["Ravi"] and 'value="no"' in table["Ravi"]
              and 'value="stop" data-confirm="Stop all contact with Ravi?' in table["Ravi"])
        check("  someone already No has no Mark no", 'value="no"' not in table["Old"])

        rao = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, kind, college, segment) VALUES"
                          " (%s, '+919800000706', 'Dr. Rao', 'hod', 'RISE College', 'hod_yes') RETURNING id", ws)[0][0]
        admin(urls, "UPDATE pipeline_people SET updated_at = now() - interval '20 days' WHERE id = %s", old_one)
        admin(urls, "UPDATE pipeline_people SET whatsapp_ok = true WHERE id = %s", ravi)
        admin(urls, "UPDATE pipeline_people SET no_contact = true WHERE id = %s", anil)
        admin(urls, "INSERT INTO pipeline_files (workspace_id, kind, person_id, filename, mime, size_bytes, data) VALUES"
                    " (%s, 'resume', %s, 'priya-cv.pdf', 'application/pdf', 2048, 'pdf')", ws, priya)
        names = lambda q: sorted(rows(owner.get("/pipeline/people" + q).text))  # noqa: E731
        check("filter by type: HODs", names("?kind=hod") == ["Dr. Rao"], names("?kind=hod"))
        check("  the old student / HOD links still work", names("?list=hods") == ["Dr. Rao"]
              and "Dr. Rao" not in names("?list=students"))
        check("filter by stage: No", names("?list=no") == ["Old"])
        check("filter by last activity: 7 days leaves out Old (20 days ago)", "Old" not in names("?since=7")
              and len(names("?since=7")) == 4 and "Old" in names(""), names("?since=7"))
        check("more filters: WhatsApp allowed, sent a resume, contact stopped", names("?more=whatsapp") == ["Ravi"]
              and names("?more=resume") == ["No name yet"] and names("?more=stopped") == ["Anil"])
        check("  filters together", names("?kind=student&list=interested&more=whatsapp") == ["Ravi"]
              and names("?kind=hod&more=whatsapp") == [])
        check("  an unknown filter is ignored", len(names("?kind=x&list=y&since=z&more=w")) == 5)
        html = owner.get("/pipeline/people?kind=hod&more=whatsapp").text
        check("  nobody matching: said so, with Clear", "Nobody matches these filters." in html
              and 'class="plx-clear" href="/pipeline/people"' in html)
        check("search by number, typed with spaces or +91", names("?q=98000+00702") == ["No name yet"]
              and names("?q=%2B91+98000+00706") == ["Dr. Rao"])
        check("search by college", names("?q=rise") == ["Dr. Rao"])
        check("  other workspaces' people never shown", "Elsewhere" not in owner.get("/pipeline/people?q=Elsewhere").text
              .split("<main", 1)[-1].split('class="plx-bell-menu"', 1)[0] and names("?q=Elsewhere") == [])

        admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, updated_at) SELECT %s, '+91981111' || lpad(n::text, 4, '0'),"
                    " 'Bulk ' || n, now() - interval '30 days' FROM generate_series(1, 25) n", ws)
        html = owner.get("/pipeline/people?since=").text
        check("pages of 25: page 1 of 2, numbered", "Showing 1–25 of 30" in html and 'href="/pipeline/people?page=2"' in html)
        html = owner.get("/pipeline/people?kind=student&page=2").text
        check("  page 2 keeps the filters", "Showing 26–29 of 29" in html and 'href="/pipeline/people?kind=student&amp;page=1"' in html,
              html.split('class="plx-foot"', 1)[-1][:300])
        admin(urls, "DELETE FROM pipeline_people WHERE workspace_id = %s AND name LIKE 'Bulk %%'", ws)

        print("\na row's menu")
        r = act(owner, f"/pipeline/people/{rao}", "no", "http://127.0.0.1:8090/pipeline/people?kind=hod&page=1")
        check("Mark no: back to the same list, filters kept", r.status_code == 303
              and r.headers["location"] == "/pipeline/people?kind=hod&page=1", (r.status_code, r.headers.get("location")))
        check("  Dr. Rao is HOD no, on his timeline", admin(urls, "SELECT segment FROM pipeline_people WHERE id = %s", rao)
              == [("hod_no",)] and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND kind = 'team'"
                                               " AND summary = 'Marked no.'", rao) == [(1,)])
        r = act(owner, f"/pipeline/people/{rao}", "reopen", "https://evil.example/pipeline/people?x=1")
        check("  whatever the referer, a path on this site", r.headers["location"].startswith("/pipeline/people")
              and "evil" not in r.headers["location"], r.headers["location"])
        r = act(owner, f"/pipeline/people/{rao}", "reopen", "http://127.0.0.1:8090/pipeline/people", back="")
        check("  from the person's page: back to it", r.headers["location"].startswith(f"/pipeline/people/{rao}?done="))
        token = owner.cookies.get("cv_csrf")
        r = owner.post(f"/pipeline/people/{rao}", data={"csrf": "wrong", "what": "no", "back": "list"})
        check("  a wrong CSRF token refused", r.status_code == 403)

        print("\nAdd a person")
        admin(urls, "UPDATE workspaces SET pilot_numbers = ARRAY['+919800000799'] WHERE id = %s", ws)
        r = owner.post("/pipeline/people", data={"csrf": token, "phone": "98765 43210", "name": "Kiran", "kind": "hod"},
                       headers={"origin": ORIGIN})
        html = r.text
        check("not a test number: refused, the form open again with what was typed",
              r.status_code == 400 and 'class="lp-modal is-open" id="add"' in html and 'value="98765 43210"' in html
              and 'value="Kiran"' in html and '<option value="hod" selected>' in html and "test numbers" in html)
        check("  nothing added", admin(urls, "SELECT count(*) FROM pipeline_people WHERE workspace_id = %s AND name = 'Kiran'", ws)
              == [(0,)])
        html = owner.get("/pipeline/people").text
        check("the form is closed until asked for (#add, the button)", 'class="lp-modal" id="add"' in html
              and 'href="#add" data-open-modal="add"' in html)
        r = owner.post("/pipeline/people", data={"csrf": token, "phone": "98000 00799", "name": "Kiran", "kind": "hod",
                                                 "college": "VR College"}, headers={"origin": ORIGIN})
        check("a test number: added, to their page", r.status_code == 303 and "?done=added" in r.headers["location"])
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{}' WHERE id = %s", ws)

        print("\na person's page")
        cid = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                          " started_at, ended_at, duration_s, summary, outcome, recording_path) VALUES (%s, 'vobiz', 'ui-rec',"
                          " 'inbound', '+919800000701', '+918000000000', now() - interval '2 hours',"
                          " now() - interval '2 hours' + interval '95 seconds', 95, 'Java', 'just_asking', 'rec/ui-rec')"
                          " RETURNING id", ws)[0][0]
        bare = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                           " started_at, ended_at, duration_s, summary, outcome) VALUES (%s, 'vobiz', 'ui-bare', 'inbound',"
                           " '+919800000701', '+918000000000', now() - interval '1 hour', now() - interval '1 hour', 12, '',"
                           " '') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO pipeline_events (workspace_id, person_id, at, kind, summary, call_id) VALUES"
                    " (%s, %s, now() - interval '2 hours', 'call', 'Talked about the Java batch.', %s),"
                    " (%s, %s, now() - interval '1 hour', 'call', 'A short call.', %s)", ws, ravi, cid, ws, ravi, bare)
        wa_number = admin(urls, "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via)"
                                " VALUES (%s, '1099000001', '2099000001', 'sealed', 'admin') RETURNING id", ws)[0][0]
        chat = admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone) VALUES (%s, %s, 'IN.701',"
                           " '+919800000701') RETURNING id", ws, wa_number)[0][0]
        admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, direction, author, body, status, at) VALUES"
                    " (%s, %s, 'out', 'ai', 'Here is the brochure. Interested?', 'read', now() - interval '90 minutes'),"
                    " (%s, %s, 'in', 'customer', 'YES', 'received', now() - interval '80 minutes')", ws, chat, ws, chat)
        html = owner.get(f"/pipeline/people/{ravi}").text
        check("contact: masked number, WhatsApp allowed, where they came from", "+919800000701" not in html
              and "Allowed on this number" in html and "Came from" in html)
        check("the AI summary card", 'id="sum-heading"' in html and "AI summary" in html)
        check("the recorded call plays on the timeline, with its length; the other has only its link",
              f'<audio controls preload="none" src="/conversations/{cid}/recording.wav">' in html and "1 min 35 s" in html
              and f'src="/conversations/{bare}/recording.wav"' not in html and f'href="/conversations/{bare}"' in html,
              html.split('id="timeline"', 1)[-1][:900])
        check("the timeline's filter: counts, and WhatsApp shows only WhatsApp", ">Calls <span>6</span>" in html
              and ">WhatsApp <span>1</span>" in html)
        shown = owner.get(f"/pipeline/people/{ravi}?show=whatsapp").text.split('id="timeline"', 1)[1]
        check("  ?show=whatsapp: the YES tap, not the calls", "Tapped YES." in shown and "Talked about the Java" not in shown)
        check("  an unknown filter shows everything", "Talked about the Java" in owner.get(f"/pipeline/people/{ravi}?show=x").text)
        wa = html.split('id="wa-heading"', 1)[1].split("</section>", 1)[0]
        check("WhatsApp: the latest messages, theirs and the AI's, and the chat's link",
              wa.index("Here is the brochure") < wa.index(">YES<") and 'class="is-in"' in wa and 'class="is-out"' in wa
              and f'href="/whatsapp/chats/{chat}"' in wa, wa[:600])
        check("actions: call now, mark enrolled with a batch, mark no, stop (asks first), a note", all(t in html for t in (
            f'action="/pipeline/people/{ravi}/call"', 'value="enrolled"', 'value="no"', 'value="stop" data-confirm=',
            'value="note"')))
        check("  a student has no meeting form", 'name="meeting_at"' not in html)
        html = owner.get(f"/pipeline/people/{priya}").text
        check("Priya's page: her resume to download", "priya-cv.pdf" in html and "2 KB" in html
              and 'href="/pipeline/files/' in html)
        check("  no WhatsApp yet: says why", "WhatsApp goes only to people who said yes to it on the call" in html)
        check("Dr. Rao's page: Set the meeting, no batch", 'name="meeting_at"' in owner.get(f"/pipeline/people/{rao}").text
              and 'name="batch"' not in owner.get(f"/pipeline/people/{rao}").text)
        admin(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", mgr)
        html = manager.get(f"/pipeline/people/{ravi}").text
        lst = manager.get("/pipeline/people").text
        check("someone who can't change things: sees the page, no actions, no menu changes, no Add",
              "Talked about the Java" in html and 'value="stop"' not in html and 'id="act-heading"' not in html
              and 'value="stop"' not in lst and 'id="add"' not in lst, (html.count("value="),))
        admin(urls, "UPDATE memberships SET role = 'manager' WHERE user_id = %s", mgr)

        admin(urls, "UPDATE workspaces SET pipeline = false WHERE id = %s", ws)
        r = seen(owner)
        check("with the Pipeline off: back home", r.status_code == 303 and r.headers["location"] == "/")


def main() -> int:
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
