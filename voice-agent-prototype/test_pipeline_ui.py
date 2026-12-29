"""The Pipeline redesign (27 Dec 2026): phase 1, the shared header and the bell; phase 2, the Overview; phase 3, People;
phase 4, To-do; then Calls, WhatsApp, Train the AI and (phase 8) the tables as cards on phones and tablets.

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
Phase 4, To-do: the cards, the three tabs, the columns, overdue red and High, due within a day saffron and Medium;
assigning (only to this team, never an AI to-do, also refused by the database), rescheduling (each on the timeline and
in the activity log, back to the same list); the filters by assignee, type, priority and due date; the AI's tab with no
choices; adding from the page (refused for another workspace's person or someone off the team) and from a person's
page; Mark done and Drop into Done with who and what came of it; a note back to the list; pages of 25; no changes for
someone who can't change things.

    python test_pipeline_ui.py
"""

import re
import sys
from pathlib import Path
import warnings
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MockGraph, seal  # noqa: E402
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
    label = label.replace("'", "&#39;")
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


def post(client, path: str, data: dict, referer: str = ""):
    token = client.cookies.get("cv_csrf")
    return client.post(path, data={"csrf": token, **data},
                       headers={"origin": ORIGIN, **({"referer": referer} if referer else {})})


def todo_rows(html: str) -> dict[str, str]:
    """The To-do table: each row's HTML by its task's title."""
    if "<tbody>" not in html:
        return {}
    body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return {r.split("<strong>", 1)[1].split("</strong>", 1)[0]: r for r in body.split("<tr ")[1:]}


def call_rows(html: str) -> list[str]:
    """The Calls table: each row's HTML, in order."""
    if "<tbody>" not in html:
        return []
    return html.split("<tbody>", 1)[1].split("</tbody>", 1)[0].split("<tr ")[1:]


def wa_chats(html: str) -> dict[str, str]:
    """The WhatsApp page's list of chats: each one's HTML by the name shown."""
    if '<ul class="plx-wa-chats">' not in html:
        return {}
    body = html.split('<ul class="plx-wa-chats">', 1)[1].split("</ul>", 1)[0]
    return {r.split("<strong>", 1)[1].split("</strong>", 1)[0]: r for r in body.split("<li>")[1:]}


def seen(client, referer: str = ""):
    """Mark all as read, pressed on a page (its address in the referer)."""
    token = client.cookies.get("cv_csrf")
    return client.post("/pipeline/notifications/seen", data={"csrf": token},
                       headers={"origin": ORIGIN, **({"referer": referer} if referer else {})})


def flow(urls) -> None:
    sender, graph = FakeSender(), MockGraph()
    config = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": urls.dashboard,
                                      "CALLVILO_SECRET": SECRET, "OTP_SENDER": "dev"})

    def app():
        return create_app(config, sender=sender, graph=graph, watch_pipeline=False, watch_whatsapp=False, watch_notices=False,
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
                              " (%s, '+919800000705', 'Old', 'not_interested', now() - interval '20 days') RETURNING id", ws)[0][0]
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
              and 'href="/pipeline/people?list=meeting_booked"' in lists)
        check("quick actions: add, brochure, sheet, reports", all(h in html for h in (
            'href="/pipeline/people#add"', 'href="/pipeline/whatsapp#brochures"', 'href="/performance"')))
        check("test numbers: with none, nobody is messaged or called", "With none, nobody is messaged or called" in html
              and 'action="/pipeline/pilot"' in html)
        check("how calls are sorted, folded", '<details class="plx-card plx-how">' in html and "Under 30 seconds" in html)

        print("\nPeople")
        html = owner.get("/pipeline/people").text
        check("the cards: total 4 (4 students, 0 HODs), interested 2, waiting 0, enrolled 1", kpi(html, "Total people")
              == ("/pipeline/people", "4", "4 students · 0 HODs") and kpi(html, "Interested")[1] == "2"
              and kpi(html, "Decision pending")[:2] == ("/pipeline/people?list=decision_pending", "0")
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
                          " (%s, '+919800000706', 'Dr. Rao', 'hod', 'RISE College', 'college_interested') RETURNING id", ws)[0][0]
        admin(urls, "UPDATE pipeline_people SET updated_at = now() - interval '20 days' WHERE id = %s", old_one)
        admin(urls, "UPDATE pipeline_people SET whatsapp_ok = true WHERE id = %s", ravi)
        admin(urls, "UPDATE pipeline_people SET no_contact = true WHERE id = %s", anil)
        admin(urls, "INSERT INTO pipeline_files (workspace_id, kind, person_id, filename, mime, size_bytes, data) VALUES"
                    " (%s, 'resume', %s, 'priya-cv.pdf', 'application/pdf', 2048, 'pdf')", ws, priya)
        names = lambda q: sorted(rows(owner.get("/pipeline/people" + q).text))  # noqa: E731
        check("filter by type: HODs", names("?kind=hod") == ["Dr. Rao"], names("?kind=hod"))
        check("  the old student / HOD links still work", names("?list=hods") == ["Dr. Rao"]
              and "Dr. Rao" not in names("?list=students"))
        check("filter by stage: Not interested", names("?list=not_interested") == ["Old"])
        check("  an old list link (before 29 Dec 2026) still opens its list", names("?list=no") == ["Old"])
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
              == [("college_not_interested",)] and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND kind = 'team'"
                                               " AND summary = 'Marked no.'", rao) == [(1,)])
        r = act(owner, f"/pipeline/people/{rao}", "reopen", "https://evil.example/pipeline/people?x=1")
        check("  whatever the referer, a path on this site", r.headers["location"].startswith("/pipeline/people")
              and "evil" not in r.headers["location"], r.headers["location"])
        r = act(owner, f"/pipeline/people/{rao}", "reopen", "http://127.0.0.1:8090/pipeline/people", back="")
        check("  from the person's page: back to it", r.headers["location"].startswith(f"/pipeline/people/{rao}?done="))
        token = owner.cookies.get("cv_csrf")
        r = owner.post(f"/pipeline/people/{rao}", data={"csrf": "wrong", "what": "no", "back": "list"})
        check("  a wrong CSRF token refused", r.status_code == 403)

        print("\nthe lifecycle lists (29 Dec)")
        side = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, kind) VALUES"
                           " (%s, '+919800000707', 'Prof. Sita', 'hod') RETURNING segment, contact_type", ws)
        check("a college contact added with the defaults: New college contact, College",
              side == [("college_new", "college")], side)
        r = post(owner, f"/pipeline/people/{rao}", {"what": "move", "segment": "requirement_identified"})
        check("Move to list: Dr. Rao to Requirement identified, on his timeline", r.status_code == 303
              and admin(urls, "SELECT segment FROM pipeline_people WHERE id = %s", rao) == [("requirement_identified",)]
              and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary ="
                              " 'Moved from Interested to Requirement identified.'", rao) == [(1,)]
              and admin(urls, "SELECT segment_by FROM pipeline_people WHERE id = %s", rao) == [("team",)])
        r = post(owner, f"/pipeline/people/{rao}", {"what": "move", "segment": "qualified"})
        check("  a student's list for a college contact: refused", r.status_code == 400
              and "Pick one of their lists" in r.text)
        r = post(owner, f"/pipeline/people/{ravi}", {"what": "type", "contact_type": "job_seeker"})
        html = owner.get(f"/pipeline/people/{ravi}").text
        check("Who they are: Ravi is a Job seeker, shown on his page", r.status_code == 303
              and admin(urls, "SELECT contact_type FROM pipeline_people WHERE id = %s", ravi) == [("job_seeker",)]
              and "<span>Job seeker</span>" in html, r.status_code)
        check("  his page offers the students' lists and types only", 'value="qualified"' in html
              and 'value="meeting_booked"' not in html and 'value="partner_college"' not in html)
        r = post(owner, f"/pipeline/people/{ravi}", {"what": "type", "contact_type": "college"})
        check("  a student can't be made a College", r.status_code == 400)
        admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) VALUES"
                    " (%s, %s, 'price_callback', 'Asked about the fee', 'team')", ws, ravi)
        table = rows(owner.get("/pipeline/people").text)
        check("  flags next to the list: Fee enquiry", 'class="plx-flag plx-flag-fee_enquiry">Fee enquiry' in table["Ravi"]
              and "Job seeker" in table["Ravi"], table["Ravi"][-600:])
        admin(urls, "DELETE FROM pipeline_tasks WHERE person_id = %s AND kind = 'price_callback'", ravi)
        admin(urls, "UPDATE pipeline_people SET contact_type = 'student' WHERE id = %s", ravi)
        admin(urls, "UPDATE pipeline_people SET segment = 'college_interested' WHERE id = %s", rao)
        admin(urls, "DELETE FROM pipeline_people WHERE id IN (SELECT id FROM pipeline_people WHERE phone = '+919800000707')")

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
              and f'href="/pipeline/whatsapp?chat={chat}"' in wa, wa[:600])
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

        print("\nTo-do")
        from dashboard.leads import mask
        owner_label, mgr_label = mask("+919800000097"), mask("+919800000098")
        review = admin(urls, "SELECT id FROM pipeline_tasks WHERE person_id = %s AND kind = 'review_resume'", priya)[0][0]
        price = admin(urls, "SELECT id FROM pipeline_tasks WHERE person_id = %s AND kind = 'price_asked'", ravi)[0][0]
        batch = admin(urls, "SELECT id FROM pipeline_tasks WHERE person_id = %s AND kind = 'batch_reminder'", anil)[0][0]
        html = owner.get("/pipeline/todo").text
        open_ai = admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE workspace_id = %s AND owner = 'ai' AND status = 'open'",
                        ws)[0][0]
        check("the cards: the team's 2 (1 overdue, 0 yours), the AI's planned, completed", kpi(html, "The team's to-dos")
              == ("/pipeline/todo", "2", "1 overdue · 0 yours") and kpi(html, "Planned for the AI")[:2]
              == ("/pipeline/todo?show=ai", str(open_ai)) and kpi(html, "Completed")[:2] == ("/pipeline/todo?show=done", "0")
              and kpi(html, "Due today")[0] == "/pipeline/todo?due=today", (kpi(html, "The team's to-dos"), open_ai))
        check("three tabs: the team's, planned for the AI, done", all(t in html for t in (
            "The team&#39;s to-dos <span>2</span>", f"Planned for the AI <span>{open_ai}</span>", 'href="/pipeline/todo?show=done"')))
        heads = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        check("the columns: task, related person, type, assignee, due date, priority, actions", all(
            f'<th scope="col">{c}</th>' in heads for c in ("Task", "Related person", "Type", "Assignee", "Due date",
                                                         "Priority", "Actions")))
        rows_ = todo_rows(html)
        check("only the team's to-dos: the price call and the resume review", set(rows_) == {"Call back: price asked",
                                                                                          "Review resume"}, list(rows_))
        check("  overdue in red, marked High; due within a day in saffron, Medium",
              'class="is-team is-late"' in rows_["Call back: price asked"] and "Overdue" in rows_["Call back: price asked"]
              and ">High<" in rows_["Call back: price asked"] and 'class="is-team is-soon"' in rows_["Review resume"]
              and ">Medium<" in rows_["Review resume"], rows_["Review resume"][:300])
        check("  the type, the person's link, who it is for (a choice of the team), Done and the menu",
              ">Resume</td>" in rows_["Review resume"] and f'href="/pipeline/people/{priya}"' in rows_["Review resume"]
              and f'action="/pipeline/todo/{review}/edit"' in rows_["Review resume"] and owner_label in rows_["Review resume"]
              and mgr_label in rows_["Review resume"] and 'value="done">Mark done' in rows_["Review resume"]
              and 'name="due"' in rows_["Review resume"] and 'value="note"' in rows_["Review resume"])

        print("\nassigning and rescheduling")
        r = post(owner, f"/pipeline/todo/{review}/edit", {"assignee": str(mgr)}, "http://127.0.0.1:8090/pipeline/todo?kind=resume")
        check("assigned to the manager: back to the same list and filter", r.status_code == 303
              and r.headers["location"] == "/pipeline/todo?kind=resume", (r.status_code, r.headers.get("location")))
        check("  saved, on Priya's timeline and in the activity log", admin(urls, "SELECT assignee FROM pipeline_tasks WHERE id = %s",
                                                                            review) == [(mgr,)]
              and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary = %s", priya,
                        f"Review resume: for {mgr_label}.") == [(1,)]
              and admin(urls, "SELECT count(*) FROM activity_log WHERE action = 'pipeline.task' AND target = 'Review resume'"
                              " AND after LIKE 'Review resume: for%%'") == [(1,)])
        r = post(owner, f"/pipeline/todo/{review}/edit", {"assignee": str(mgr)}, "http://127.0.0.1:8090/pipeline/todo")
        check("  the same again: nothing more noted", admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s"
                                                                   " AND summary LIKE 'Review resume: for%%'", priya) == [(1,)])
        outsider = admin(urls, "SELECT id FROM users WHERE phone = '+919800000099'")[0][0]
        r = post(owner, f"/pipeline/todo/{review}/edit", {"assignee": str(outsider)})
        check("  someone not on this team: refused", r.status_code == 400 and "Choose someone on the team" in r.text
              and admin(urls, "SELECT assignee FROM pipeline_tasks WHERE id = %s", review) == [(mgr,)])
        r = post(owner, f"/pipeline/todo/{batch}/edit", {"assignee": str(mgr)})
        check("  an AI to-do: not changed here", r.status_code == 400 and "call rules" in r.text
              and admin(urls, "SELECT assignee FROM pipeline_tasks WHERE id = %s", batch) == [(None,)])
        try:
            admin(urls, "UPDATE pipeline_tasks SET assignee = %s WHERE id = %s", mgr, batch)
            refused = False
        except psycopg.errors.CheckViolation:
            refused = True
        check("  the database itself refuses an assignee on an AI to-do", refused)
        r = post(other, f"/pipeline/todo/{review}/edit", {"assignee": ""})
        check("  another workspace can't touch it", r.status_code == 400 and admin(
            urls, "SELECT assignee FROM pipeline_tasks WHERE id = %s", review) == [(mgr,)])
        tomorrow = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        r = post(owner, f"/pipeline/todo/{price}/edit", {"due": tomorrow.strftime("%Y-%m-%dT%H:%M")},
                 "http://127.0.0.1:8090/pipeline/todo")
        check("rescheduled to 10 am the day after tomorrow: saved, on the timeline", r.status_code == 303 and admin(
            urls, "SELECT due_at FROM pipeline_tasks WHERE id = %s", price)[0][0] == tomorrow
              and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary = %s", ravi,
                        f"Rescheduled: Call back: price asked, due {tomorrow.day} {tomorrow:%b}, 10:00 am.") == [(1,)])
        html = owner.get("/pipeline/todo").text
        check("  no longer overdue: Low, not red", 'class="is-team"' in todo_rows(html)["Call back: price asked"]
              and ">Low<" in todo_rows(html)["Call back: price asked"] and kpi(html, "The team's to-dos")[2] == "0 overdue · 0 yours")
        r = post(owner, f"/pipeline/todo/{price}/edit", {"due": "tomorrow-ish"})
        check("  a date that isn't one: refused", r.status_code == 400 and "date and time" in r.text)
        r = post(manager, f"/pipeline/todo/{price}/edit", {"due": ""})
        check("  the manager can clear the date: No date", r.status_code == 303 and admin(
            urls, "SELECT due_at FROM pipeline_tasks WHERE id = %s", price) == [(None,)]
              and "No date" in todo_rows(manager.get("/pipeline/todo").text)["Call back: price asked"])

        print("\nthe filters")
        titles = lambda c, q: sorted(todo_rows(c.get("/pipeline/todo" + q).text))  # noqa: E731
        check("assignee: the manager's, nobody's, mine", titles(owner, f"?assignee={mgr}") == ["Review resume"]
              and titles(owner, "?assignee=none") == ["Call back: price asked"] and titles(owner, "?assignee=me") == []
              and titles(manager, "?assignee=me") == ["Review resume"])
        check("  someone not on the team: ignored (everyone)", len(titles(owner, f"?assignee={outsider}")) == 2)
        check("type: Resume", titles(owner, "?kind=resume") == ["Review resume"])
        check("priority: Medium (due within a day); due: no date", titles(owner, "?priority=medium") == ["Review resume"]
              and titles(owner, "?due=none") == ["Call back: price asked"])
        check("  together", titles(owner, f"?assignee={mgr}&kind=resume&priority=medium") == ["Review resume"]
              and titles(owner, f"?assignee={mgr}&kind=meeting") == [])
        html = owner.get(f"/pipeline/todo?assignee={mgr}&kind=meeting").text
        check("  nothing matching: said so, with Clear", "Nothing matches these filters." in html
              and 'class="plx-clear" href="/pipeline/todo"' in html)
        check("  unknown values ignored", len(titles(owner, "?assignee=x&kind=y&priority=z&due=w")) == 2)
        ai_html = owner.get("/pipeline/todo?show=ai").text
        ai_rows = todo_rows(ai_html)
        check("planned for the AI: the AI's only, marked AI, no assignee choice or Done",
              "Batch reminder call" in ai_rows and "Review resume" not in ai_rows
              and all("is-ai" in r and "</svg>AI</span>" in r and 'name="assignee"' not in r and "Mark done" not in r
                      for r in ai_rows.values()) and 'name="assignee"' not in ai_html.split('class="plx-filters"', 1)[1]
              .split("</form>", 1)[0])
        check("  the call scheduled, the WhatsApp one marked WhatsApp", ">Scheduled<" in ai_rows["Batch reminder call"]
              and ">WhatsApp<" in ai_rows["Batch reminder on WhatsApp"])
        check("  filtered on the AI's tab too", titles(owner, "?show=ai&kind=batch") == ["Batch reminder call",
                                                                                       "Batch reminder on WhatsApp"])

        print("\nadding, finishing, notes")
        r = post(owner, "/pipeline/todo", {"person": str(ravi), "title": "Send the fee sheet", "due": "",
                                           "assignee": str(mgr)})
        made = admin(urls, "SELECT kind, owner, assignee, due_at FROM pipeline_tasks WHERE person_id = %s"
                           " AND title = 'Send the fee sheet'", ravi)
        check("a to-do added from the To-do page, for the manager", r.status_code == 303
              and r.headers["location"] == "/pipeline/todo?done=added" and len(made) == 1
              and made[0][1:] == ("team", mgr, None) and made[0][0].startswith("team_"), made)
        check("  its type: Own to-do", ">Own to-do</td>" in todo_rows(owner.get("/pipeline/todo").text)["Send the fee sheet"])
        r = post(owner, "/pipeline/todo", {"person": str(stranger), "title": "Not ours", "assignee": ""})
        check("  for another workspace's person: refused, the form open again with what was typed", r.status_code == 400
              and 'class="lp-modal is-open" id="add"' in r.text and 'value="Not ours"' in r.text
              and admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE title = 'Not ours'") == [(0,)])
        r = post(owner, "/pipeline/todo", {"person": str(ravi), "title": "For a stranger", "assignee": str(outsider)})
        check("  for someone not on the team: refused", r.status_code == 400 and "Choose someone on the team" in r.text
              and admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE title = 'For a stranger'") == [(0,)])
        r = post(owner, f"/pipeline/people/{priya}/task", {"title": "Check her certificates", "due": "", "assignee": str(me)})
        check("  from a person's page, for the owner: shown there with who", r.status_code == 303 and admin(
            urls, "SELECT assignee FROM pipeline_tasks WHERE title = 'Check her certificates'") == [(me,)]
              and owner_label in owner.get(f"/pipeline/people/{priya}").text.split('id="todo"', 1)[1].split("</section>", 1)[0])
        check("  the owner's count of theirs: 1", kpi(owner.get("/pipeline/todo").text, "The team's to-dos")[2].endswith("1 yours"))
        r = post(owner, f"/pipeline/todo/{review}", {"note": "Good CV", "what": "done"}, "http://127.0.0.1:8090/pipeline/todo?kind=resume")
        check("Mark done, with what came of it: back to the same list", r.status_code == 303
              and r.headers["location"] == "/pipeline/todo?kind=resume")
        fee = admin(urls, "SELECT id FROM pipeline_tasks WHERE title = 'Send the fee sheet'")[0][0]
        r = post(owner, f"/pipeline/todo/{fee}", {"what": "drop"}, "http://127.0.0.1:8090/pipeline/todo")
        done_html = owner.get("/pipeline/todo?show=done").text
        drows = todo_rows(done_html)
        check("Done: the finished and the dropped, newest first, who did it, what came of it",
              list(drows)[:2] == ["Send the fee sheet", "Review resume"] and ">Done<" in drows["Review resume"]
              and "Good CV" in drows["Review resume"] and owner_label in drows["Review resume"]
              and ">Dropped<" in drows["Send the fee sheet"] and "Mark done" not in done_html, list(drows))
        check("  completed: 1 in 7 days", kpi(owner.get("/pipeline/todo").text, "Completed")[1] == "1")
        r = post(owner, f"/pipeline/people/{ravi}", {"what": "note", "note": "Wants evening batches", "back": "todo"},
                 "http://127.0.0.1:8090/pipeline/todo?show=ai")
        check("a note from a to-do: on his timeline, back to the same list", r.status_code == 303
              and r.headers["location"] == "/pipeline/todo?show=ai" and admin(
                  urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary = 'Note: Wants evening batches'",
                  ravi) == [(1,)])

        admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) SELECT %s, %s,"
                    " 'team_' || lpad(to_hex(n), 8, '0'), 'Bulk ' || n, 'team' FROM generate_series(1, 26) n", ws, ravi)
        html = owner.get("/pipeline/todo?kind=own&page=2").text
        check("pages of 25, keeping the filters", "Showing 26–27 of 27" in html
              and 'href="/pipeline/todo?kind=own&amp;page=1"' in html, html.split('class="plx-foot"', 1)[-1][:200])
        admin(urls, "DELETE FROM pipeline_tasks WHERE workspace_id = %s AND title LIKE 'Bulk %%'", ws)

        admin(urls, "UPDATE pipeline_tasks SET assignee = %s WHERE id = %s", mgr, price)
        check("People: the owner column names who the next to-do is for", mgr_label in rows(
            owner.get("/pipeline/people?q=Ravi").text)["Ravi"])
        admin(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", mgr)
        html = manager.get("/pipeline/todo").text
        r = post(manager, f"/pipeline/todo/{price}/edit", {"assignee": ""})
        check("someone who can't change things: the list, no choices, no Add; a change refused",
              "Call back: price asked" in html and 'name="assignee"' not in html.split("<tbody>", 1)[1]
              and 'id="add"' not in html and "Mark done" not in html and r.status_code == 400)
        admin(urls, "UPDATE memberships SET role = 'manager' WHERE user_id = %s", mgr)

        print("\nCalls")
        swathi = admin(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live')"
                             " RETURNING id", ws)[0][0]
        admin(urls, "UPDATE calls SET employee_id = %s WHERE id IN (%s, %s)", swathi, cid, bare)
        admin(urls, "INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) VALUES"
                    " (%s, %s, 0, 'agent', 'Hello, this is Swathi.'), (%s, %s, 1, 'caller', 'Tell me about Java.')",
              ws, cid, ws, cid)
        admin(urls, "INSERT INTO leads (workspace_id, call_id, caller_number, fields, outcome) VALUES"
                    " (%s, %s, '+919800000701', '{\"interest\": \"Full Stack Java\"}', 'just_asking')", ws, cid)
        tried = admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, status, due_at)"
                            " VALUES (%s, %s, 'first_call', 'First call', 'ai', 'done', now() - interval '5 hours')"
                            " RETURNING id", ws, priya)[0][0]
        gave_up = admin(urls, "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at,"
                              " attempts, consent_at, pipeline_step, pipeline_task_id, closed_at, last_try_at, result)"
                              " VALUES (%s, %s, '+919800000702', 'pipeline', 'gave_up', now() - interval '5 hours', 3,"
                              " now() - interval '1 day', 'first_call', %s, now() - interval '4 hours',"
                              " now() - interval '4 hours', 'no answer') RETURNING id", ws, swathi, tried)[0][0]
        planned = admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at) VALUES"
                              " (%s, %s, 'short_callback', 'Call again', 'ai', now() + interval '20 hours') RETURNING id",
                        ws, ravi)[0][0]
        far = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                          " started_at, duration_s, summary) VALUES (%s, 'vobiz', 'ui-far', 'inbound', '+919800000703',"
                          " '+918000000001', now() - interval '1 hour', 80, 'Their secret call') RETURNING id", ws2)[0][0]
        admin(urls, "INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, call_id) VALUES"
                    " (%s, %s, 'call', 'Elsewhere.', %s)", ws2, stranger, far)

        html = owner.get("/pipeline/calls").text
        listed = call_rows(html)
        check("cards: calls made (incoming, by the AI), reached, leads, meetings",
              kpi(html, "Calls made")[1:] == ("3", "2 incoming · 1 by the AI") and kpi(html, "Reached")[1] == "2"
              and kpi(html, "New leads")[1] == "1" and kpi(html, "Meetings booked")[1] == "0",
              [kpi(html, k) for k in ("Calls made", "Reached", "New leads", "Meetings booked")])
        first_past = next((i for i, r in enumerate(listed) if "is-planned" not in r), len(listed))
        check("calls still to be made first (soonest first, a due one says so), then the newest", first_past >= 1
              and any("due: next in calling hours" in r and "Kiran" in r for r in listed[:first_past])
              and "Kiran" in listed[0] and "12 s" in listed[first_past]
              and any("Call again" in r and "Scheduled" in r for r in listed[:first_past]), [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r))[:160] for r in listed])
        talked = next((r for r in listed if "1 min 35 s" in r), "")
        check("a talk: Swathi, its length, Talked, Lead, recorded, its summary", "Swathi" in talked and "Talked" in talked
              and ">Lead<" in talked and 'title="Recorded"' in talked and "Java" in talked, talked[:600])
        check("a short call: Under 30 s", any("12 s" in r and "Under 30 s" in r for r in listed))
        check("the AI's call that nobody answered: Not reached, 3 tries", any("Not reached" in r and "3 tries" in r
                                                                            for r in listed))
        check("another workspace's call: not listed", "Their secret call" not in html and "Elsewhere" not in html)
        nr = call_rows(owner.get("/pipeline/calls?tab=not_reached").text)
        check("Not reached tab: only that one", len(nr) == 1 and "3 tries" in nr[0], len(nr))
        ld = call_rows(owner.get("/pipeline/calls?tab=leads").text)
        check("Leads tab: the call with a lead", len(ld) == 1 and "1 min 35 s" in ld[0], len(ld))
        sh = call_rows(owner.get("/pipeline/calls?outcome=short").text)
        check("an outcome filter: Under 30 s only", len(sh) == 1 and "12 s" in sh[0], len(sh))
        # the AI's attempt was 4 hours ago: under "Today" only after 4 AM, so it is looked for in the last 7 days
        fu = call_rows(owner.get("/pipeline/calls?tab=followups&when=7").text)
        fu_today = call_rows(owner.get("/pipeline/calls?tab=followups&when=today").text)
        check("Follow-ups: the AI's calls by rule (planned ones in every range, Today too), not the calls people made",
              any("Call again" in r for r in fu_today) and any("Call again" in r for r in fu)
              and any("3 tries" in r for r in fu) and not any("1 min 35 s" in r for r in fu + fu_today),
              (len(fu), len(fu_today)))
        sw = call_rows(owner.get(f"/pipeline/calls?employee={swathi}").text)
        check("by AI employee: Swathi's calls only", len(sw) == 3 and all("Swathi" in r for r in sw), len(sw))
        check("a filter in the tabs' links kept", 'href="/pipeline/calls?outcome=short&amp;tab=leads"'
              in owner.get("/pipeline/calls?outcome=short").text)

        html = owner.get(f"/pipeline/calls?call=c-{cid}").text
        panel = html.split('<aside class="plx-drawer plx-call-panel"', 1)[-1]
        check("a call opened: the panel with its transcript, details, recording and links",
              'class="plx-drawer plx-call-panel"' in html and "Tell me about Java." in panel
              and "Full Stack Java" in panel and f'src="/conversations/{cid}/recording.wav"' in panel
              and f'href="/conversations/{cid}/recording.wav?download=1"' in panel
              and f'href="/pipeline/people/{ravi}"' in panel and "AI call summary" in panel, panel[:300])
        check("  its row marked open, a close link back to the list", 'class="is-open"' in html
              and 'class="plx-drawer-back" href="/pipeline/calls"' in html)
        panel = owner.get(f"/pipeline/calls?call=a-{gave_up}").text.split('<aside class="plx-drawer', 1)[-1]
        check("an attempt nobody answered: what happened, no transcript", "Nobody picked up after 3 tries (no answer)"
              in panel and "No transcript: nobody picked up." in panel and "AI call summary" not in panel, panel[:400])
        panel = owner.get(f"/pipeline/calls?call=t-{planned}").text.split('<aside class="plx-drawer', 1)[-1]
        check("a planned call: what's planned, Call now", "What's planned" in panel and "Call now" in panel
              and "Planned for" in panel, panel[:400])
        for ref in (f"c-{far}", "c-nonsense", f"x-{cid}", f"t-{review}"):
            r = owner.get(f"/pipeline/calls?call={ref}")
            check(f"  {ref[:12]}…: no panel (another workspace's, unknown or not a call)",
                  r.status_code == 200 and 'class="plx-drawer plx-call-panel"' not in r.text)

        where = f"http://testserver/pipeline/calls?tab=leads&call=c-{cid}"
        r = post(owner, f"/pipeline/people/{ravi}/task", {"title": "Send the placement record", "back": "calls"}, where)
        check("a to-do from the panel: back to the same list and call", r.status_code == 303
              and r.headers["location"] == f"/pipeline/calls?tab=leads&call=c-{cid}&done=task", r.headers.get("location"))
        added = admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE person_id = %s AND title = 'Send the placement record'",
                      ravi)
        check("  added", added == [(1,)], added)
        r = post(owner, f"/pipeline/people/{ravi}/call", {"step": "first_call", "back": "calls"}, where + "&done=task")
        check("Call again on a number that isn't a test number: refused on the Calls page", r.status_code == 400
              and "only the test numbers" in r.text and "<h1>Calls</h1>" in r.text)
        admin(urls, "UPDATE workspaces SET pilot_numbers = ARRAY['+919800000701'] WHERE id = %s", ws)
        r = post(owner, f"/pipeline/people/{ravi}/call", {"step": "first_call", "back": "calls"}, where + "&done=task")
        check("  a test number: planned, back to the list (one done notice)", r.status_code == 303
              and r.headers["location"] == f"/pipeline/calls?tab=leads&call=c-{cid}&done=call", r.headers.get("location"))
        admin(urls, "DELETE FROM outbound_calls WHERE workspace_id = %s AND to_number = '+919800000701'", ws)
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{}' WHERE id = %s", ws)

        html = owner.get("/pipeline/calls").text
        check("the rules: 8 switches (28 Dec: call back as asked), all on",
              html.count('class="plx-switch"') == 8 and "8 of 8 on" in html)
        r = post(owner, "/pipeline/calls/rules", {k: "on" for k in ("on_first_call", "on_short_callback")})
        html = owner.get("/pipeline/calls?done=rules").text
        check("saving rules: back to them, 2 of 8 on", r.headers.get("location") == "/pipeline/calls?done=rules#rules"
              and "2 of 8 on" in html and "The call rules are saved." in html, r.headers.get("location"))
        post(owner, "/pipeline/calls/rules", {f"on_{k}": "on" for k in ("first_call", "short_callback", "interest_followup",
                                                                         "resume_chase", "batch_reminder", "feedback",
                                                                         "meeting_reminder", "agreed_callback")})
        check("  all on again", "8 of 8 on" in owner.get("/pipeline/calls").text)

        admin(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", mgr)
        html = manager.get(f"/pipeline/calls?call=c-{cid}").text
        r = post(manager, "/pipeline/calls/rules", {})
        check("someone who can't change things: the calls and panel, no Save, Call again or Add; saving refused",
              "Tell me about Java." in html and "Save rules" not in html and "/call\"" not in html
              and "Add to-do" not in html and r.status_code == 400
              and admin(urls, "SELECT pipeline_rules FROM workspaces WHERE id = %s", ws)[0][0] in ({}, None))
        admin(urls, "UPDATE memberships SET role = 'manager' WHERE user_id = %s", mgr)
        check("the other workspace sees only its own call", "Their secret call" in other.get("/pipeline/calls").text
              and "Java" not in other.get("/pipeline/calls").text)

        print("\nWhatsApp")
        admin(urls, "UPDATE pipeline_people SET segment = CASE id WHEN %s THEN 'interested' WHEN %s THEN 'college_not_interested'"
                    " ELSE 'decision_pending' END, no_contact = false WHERE id IN (%s, %s, %s)", ravi, rao, ravi, rao, priya)
        admin(urls, "UPDATE whatsapp_numbers SET token = %s, verified_name = 'Example Placements' WHERE id = %s",
              seal(config.secret, ws, "meta-token-for-tests"), wa_number)
        admin(urls, "UPDATE whatsapp_chats SET last_in_at = now() - interval '80 minutes', last_at = now() - interval"
                    " '80 minutes', last_text = 'YES', unread = 2, name = 'Ravi K' WHERE id = %s", chat)
        doc = admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, direction, author, kind, body, status, at,"
                          " filename) VALUES (%s, %s, 'in', 'customer', 'document', '', 'received', now() - interval"
                          " '79 minutes', 'ravi-cv.pdf') RETURNING id", ws, chat)[0][0]
        admin(urls, "INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, wa_message_id) VALUES"
                    " (%s, %s, 'resume', 'Sent their resume on WhatsApp (ravi-cv.pdf).', %s)", ws, ravi, doc)
        admin(urls, "UPDATE whatsapp_messages SET kind = 'button', body = 'Yes, interested' WHERE chat_id = %s"
                    " AND body = 'YES'", chat)
        rao_chat = admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone, last_at, last_text,"
                               " last_in_at) VALUES (%s, %s, 'IN.706', '+919800000706', now() - interval '3 hours',"
                               " 'Not now', now() - interval '3 hours') RETURNING id", ws, wa_number)[0][0]
        admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, direction, author, kind, body, status, at,"
                    " template) VALUES (%s, %s, 'out', 'ai', 'template', 'Dear Dr. Rao, thank you.', 'read', now() -"
                    " interval '4 hours', 'placement_college_brochure'), (%s, %s, 'in', 'customer', 'button', 'Not now',"
                    " 'received', now() - interval '3 hours', '')", ws, rao_chat, ws, rao_chat)
        quiet = admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone, last_at, last_text)"
                            " VALUES (%s, %s, 'IN.702', '+919800000702', now() - interval '5 hours', 'Hello') RETURNING id",
                      ws, wa_number)[0][0]
        admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, direction, author, kind, body, status, at,"
                    " template) VALUES (%s, %s, 'out', 'ai', 'template', 'Hello, thank you for calling.', 'delivered',"
                    " now() - interval '5 hours', 'placement_student_brochure')", ws, quiet)
        outsider = admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone, last_at, last_text,"
                               " name) VALUES (%s, %s, 'IN.555', '+919800000555', now(), 'A shop customer', 'Shop Customer')"
                               " RETURNING id", ws, wa_number)[0][0]

        html = owner.get("/pipeline/whatsapp").text
        chats = wa_chats(html)
        check("cards: sent (today), replied (share), YES (resumes), NO",
              kpi(html, "Messages sent")[1] == "3" and kpi(html, "Replied")[1:] == ("2", "67% of the people messaged, 7 days")
              and kpi(html, "Interested (YES)")[1] == "1" and kpi(html, "Not interested (NO)")[1] == "1",
              [kpi(html, k) for k in ("Messages sent", "Replied", "Interested (YES)", "Not interested (NO)")])
        check("the list: people on the lists only, newest first, with stage, unread and needs reply",
              list(chats) == ["Ravi", "Dr. Rao", "+91 98••• ••702"] and "Shop Customer" not in html
              and 'aria-label="2 unread"' in chats["Ravi"] and "Needs reply" in chats["Ravi"]
              and "Needs reply" in chats["Dr. Rao"] and "Needs reply" not in chats["+91 98••• ••702"], list(chats))
        check("  nothing opened: the two empty columns", "Choose a chat" in html and "Contact details" in html)
        nav = html.split('<nav class="plx-wa-filters"', 1)[1].split("</nav>", 1)[0]
        counts = {k: nav.split(f'?show={k}"', 1)[1].split("<span>", 1)[1].split("<", 1)[0] for k in
                  ("unread", "needs_reply", "interested", "no")}
        check("filters with their counts", counts == {"unread": "1", "needs_reply": "2", "interested": "1", "no": "1"},
              counts)
        check("  Unread / Needs reply / Interested / Not interested",
              list(wa_chats(owner.get("/pipeline/whatsapp?show=unread").text)) == ["Ravi"]
              and list(wa_chats(owner.get("/pipeline/whatsapp?show=needs_reply").text)) == ["Ravi", "Dr. Rao"]
              and list(wa_chats(owner.get("/pipeline/whatsapp?show=interested").text)) == ["Ravi"]
              and list(wa_chats(owner.get("/pipeline/whatsapp?show=no").text)) == ["Dr. Rao"],
              [list(wa_chats(owner.get(f"/pipeline/whatsapp?show={k}").text)) for k in ("unread", "needs_reply", "interested", "no")])
        check("search by college, by number (spaces ignored), nothing found",
              list(wa_chats(owner.get("/pipeline/whatsapp?q=RISE").text)) == ["Dr. Rao"]
              and list(wa_chats(owner.get("/pipeline/whatsapp?q=98000%2000702").text)) == ["+91 98••• ••702"]
              and "No chats here" in owner.get("/pipeline/whatsapp?q=nobody").text)
        check("  a filter kept in the search and the chat links",
              '<input type="hidden" name="show" value="no">' in owner.get("/pipeline/whatsapp?show=no").text
              and f'href="/pipeline/whatsapp?show=no&amp;chat={rao_chat}"' in owner.get("/pipeline/whatsapp?show=no").text,
              re.findall(r'href="/pipeline/whatsapp\?[^"]*chat=[^"]*"', owner.get("/pipeline/whatsapp?show=no").text))

        html = owner.get(f"/pipeline/whatsapp?chat={chat}").text
        thread = html.split('<div class="plx-wa-thread">', 1)[1].split('<aside class="plx-wa-person"', 1)[0]
        side = html.split('<aside class="plx-wa-person"', 1)[1].split("</aside>", 1)[0]
        check("a chat opened: the brochure message, the YES tap, the resume kept, the composer", "Here is the brochure"
              in thread and 'plx-wa-tap plx-wa-tap-ok' in thread and "Yes, interested" in thread
              and "ravi-cv.pdf" in thread and "Kept as their resume" in thread
              and "During the pilot, messages go only to the test numbers." in thread, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", thread))[:900])
        check("  read by opening it", admin(urls, "SELECT unread FROM whatsapp_chats WHERE id = %s", chat) == [(0,)]
              and 'aria-label="2 unread"' not in html)
        check("  the person: masked phone, type, college, WhatsApp yes, documents, quick actions back here",
              "+919800000701" not in side and "+91 98" in side and "Student" in side and "Said yes on the call" in side
              and "priya-cv.pdf" not in side and 'name="back" value="whatsapp"' in side and "Call now" in side
              and "Mark enrolled" in side and "Stop contact" in side and "Set meeting" not in side, side[:400])
        html = owner.get(f"/pipeline/whatsapp?chat={rao_chat}").text
        side = html.split('<aside class="plx-wa-person"', 1)[1].split("</aside>", 1)[0]
        check("an HOD: Set meeting, no Mark enrolled; the NO tap in red", "Set meeting" in side and "Mark enrolled" not in side
              and "plx-wa-tap plx-wa-tap-no" in html and "approved message" in html)
        for ref in (outsider, "not-a-chat", stranger):
            r = owner.get(f"/pipeline/whatsapp?chat={ref}")
            check(f"  {str(ref)[:12]}…: opens nothing (not on the lists, unknown, another workspace's)",
                  r.status_code == 200 and "Choose a chat" in r.text and "A shop customer" not in r.text.split(
                      '<div class="plx-wa-thread">', 1)[1])

        where = f"http://testserver/pipeline/whatsapp?show=needs_reply&chat={chat}"
        r = post(owner, f"/pipeline/whatsapp/{chat}/reply", {"text": "Thanks Ravi, we'll call you."}, where)
        check("not a test number: refused, the same chat still open", r.status_code == 400
              and "only to the test numbers" in r.text and "<h2>Ravi</h2>" in r.text and not graph.texts(),
              (r.status_code, re.findall(r'alert-error" role="alert">([^<]*)', r.text), graph.texts()))
        admin(urls, "UPDATE workspaces SET pilot_numbers = ARRAY['+919800000701', '+919800000706', '+919800000702']"
                    " WHERE id = %s", ws)
        r = post(owner, f"/pipeline/whatsapp/{chat}/reply", {"text": "Thanks Ravi, we'll call you."}, where)
        sent = graph.texts()
        check("a test number who said yes, inside 24 hours: sent through WhatsApp, back to the same chat",
              r.status_code == 303 and r.headers["location"] == f"/pipeline/whatsapp?show=needs_reply&chat={chat}&done=sent"
              and len(sent) == 1 and sent[0]["text"]["body"] == "Thanks Ravi, we'll call you.", (r.headers.get("location"), sent))
        check("  kept as the team's, the AI paused, no longer needs a reply",
              admin(urls, "SELECT author, status, sent_by FROM whatsapp_messages WHERE chat_id = %s AND direction = 'out'"
                          " ORDER BY at DESC LIMIT 1", chat) == [("team", "sent", me)]
              and admin(urls, "SELECT paused_why FROM whatsapp_chats WHERE id = %s", chat) == [("team",)]
              and "Ravi" not in wa_chats(owner.get("/pipeline/whatsapp?show=needs_reply").text))
        r = post(owner, f"/pipeline/whatsapp/{quiet}/reply", {"text": "Hello?"}, f"http://testserver/pipeline/whatsapp?chat={quiet}")
        check("no reply from them in 24 hours: refused (approved messages only)", r.status_code == 400
              and "within 24 hours" in r.text and len(graph.texts()) == 1)
        html = owner.get(f"/pipeline/whatsapp?chat={quiet}").text
        check("  and said so instead of the composer", "WhatsApp lets you write only within 24 hours" in html
              and f'action="/pipeline/whatsapp/{quiet}/reply"' not in html)
        admin(urls, "UPDATE pipeline_people SET whatsapp_ok = false WHERE id = %s", rao)
        r = post(owner, f"/pipeline/whatsapp/{rao_chat}/reply", {"text": "Hello sir"})
        check("said no to WhatsApp on the call: refused", r.status_code == 400 and "said no to WhatsApp" in r.text
              and len(graph.texts()) == 1)
        r = post(owner, f"/pipeline/whatsapp/{outsider}/reply", {"text": "Hi"})
        check("a chat with someone not on the lists: refused here", r.status_code == 400
              and "isn&#39;t with someone on your lists" in r.text and len(graph.texts()) == 1)

        r = post(owner, f"/pipeline/whatsapp/{chat}/hand-back", {}, f"http://testserver/pipeline/whatsapp?chat={chat}")
        check("hand back to the AI: back to the chat", r.headers.get("location") == f"/pipeline/whatsapp?chat={chat}&done=hand_back"
              and admin(urls, "SELECT ai_paused_until FROM whatsapp_chats WHERE id = %s", chat) == [(None,)])
        r = post(owner, f"/pipeline/whatsapp/{chat}/take-over", {}, f"http://testserver/pipeline/whatsapp?chat={chat}")
        check("  take over", r.status_code == 303 and admin(urls, "SELECT paused_why FROM whatsapp_chats WHERE id = %s",
                                                            chat) == [("team",)])
        check("  any other word: refused", post(owner, f"/pipeline/whatsapp/{chat}/delete", {}).status_code == 403)
        r = post(owner, f"/pipeline/people/{ravi}", {"what": "note", "note": "Asked about fees on WhatsApp", "back": "whatsapp"},
                 f"http://testserver/pipeline/whatsapp?chat={chat}&done=sent")
        check("a quick action from the person column: back to the same chat (one notice)",
              r.headers.get("location") == f"/pipeline/whatsapp?chat={chat}&done=note")
        r = post(owner, f"/pipeline/people/{ravi}/call", {"step": "nonsense", "back": "whatsapp"},
                 f"http://testserver/pipeline/whatsapp?chat={chat}")
        check("  refused: said on the WhatsApp page, the chat still open", r.status_code == 400
              and "Choose which call" in r.text and f'action="/pipeline/whatsapp/{chat}/reply"' in r.text)

        admin(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", mgr)
        html = manager.get(f"/pipeline/whatsapp?chat={chat}").text
        r = post(manager, f"/pipeline/whatsapp/{chat}/reply", {"text": "Hi"})
        check("someone who can't change things: reads the chat; no composer, take over or actions; sending refused",
              "Here is the brochure" in html and "/reply" not in html and "take-over" not in html and "hand-back" not in html
              and 'name="back" value="whatsapp"' not in html and "Upload PDF" not in html
              and r.status_code == 400 and len(graph.texts()) == 1)
        admin(urls, "UPDATE memberships SET role = 'manager' WHERE user_id = %s", mgr)
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{}' WHERE id = %s", ws)

        print("\nTrain the AI")
        html = other.get("/pipeline/train").text
        check("no employee yet (the other workspace): says to hire one", "No AI employee yet" in html and 'href="/hire"' in html)
        emp = admin(urls, "SELECT id FROM employees WHERE workspace_id = %s AND name = 'Swathi'", ws)[0][0]
        admin(urls, "UPDATE employees SET hire_step = 'done' WHERE id = %s", emp)
        admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, seats_total, seats_left, sample) VALUES"
                    " (%s, 'Java', current_date + 10, 30, 0, false), (%s, 'Python', current_date - 3, 20, 5, true)", ws, ws)
        html = owner.get(f"/pipeline/train?employee={emp}").text
        check("cards: AI not ready, knowledge, batches (still to start, samples), pilot calls this week",
              kpi(html, "AI ready")[1:] == ("Not yet", "Not published yet")
              and kpi(html, "Batches configured")[1:] == ("2", "1 still to start · 1 sample")
              and kpi(html, "Pilot calls this week")[1] == "2" and kpi(html, "Knowledge items")[1] == "0",
              [kpi(html, k) for k in ("AI ready", "Knowledge items", "Batches configured", "Pilot calls this week")])
        check("the batches: Full when no seats are left, Closed once started, Sample marked",
              ">Full<" in html and ">Closed<" in html and html.count(">Sample<") == 2)
        check("pilot progress, checklist and before you publish", "Pilot progress" in html and "Test calls" in html
              and "2 calls this week" in html and "Pilot checklist" in html and "Before you publish" in html
              and "At least one active batch" in html and "1 still to start" in html)
        check("Publish asks first: a confirmation pop-up naming version 1", 'id="publish" role="dialog"' in html
              and "This makes <strong>version 1</strong> live" in html and 'data-open-modal="publish"' in html)
        r = post(owner, "/pipeline/train/publish", {"employee": str(emp)})
        check("not ready to publish: refused with the employee's own checks, nothing published", r.status_code == 400
              and "Not published:" in r.text and "<h1>Train the AI</h1>" in r.text
              and admin(urls, "SELECT count(*) FROM employee_versions WHERE employee_id = %s", emp) == [(0,)])
        admin(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", mgr)
        html = manager.get(f"/pipeline/train?employee={emp}").text
        r = post(manager, "/pipeline/train/publish", {"employee": str(emp)})
        check("someone who can't change things: the page, no Publish, Save, Edit or Remove; publishing refused",
              "Courses and batches" in html and 'id="publish"' not in html and "Save draft" not in html
              and "Edit<span" not in html and ">Remove<" not in html and r.status_code == 400
              and "Only the workspace&#39;s owner or a manager can publish." in r.text)
        admin(urls, "UPDATE memberships SET role = 'manager' WHERE user_id = %s", mgr)

        print("responsive (phase 8)")
        for path, table in (("/pipeline/people", "plx-people-table"), ("/pipeline/todo", "plx-todo-table"),
                            ("/pipeline/calls", "plx-calls-table"), (f"/pipeline/train?employee={emp}", "plx-batch-table")):
            html = owner.get(path).text
            found = re.search(r'<table class="plx-table plx-cards ' + table + r'">(.*?)</table>', html, re.S)
            body = found.group(1).split("</thead>", 1)[1] if found else ""
            heads = re.findall(r'<th scope="col">(?!<span class="sr-only">)(.*?)</th>', found.group(1)) if found else []
            labels = re.findall(r'<td data-label="([^"]*)"', body)
            check(f"{path.split('?')[0]}: a card on a phone, each cell with its column's name",
                  bool(found) and bool(labels) and set(labels) == set(heads) and body.count("<td") >= len(heads), (heads, labels))
        css = (Path(__file__).resolve().parent / "dashboard" / "static" / "app.css").read_text()
        check("the tables' boxes hold their screen-reader labels (no sideways page scroll)",
              ".plx-table-wrap { position: relative; }" in css)
        check("cards up to 1100 px, fewer columns up to 1279 px",
              "@media (max-width: 1100px)" in css and "@media (min-width: 1101px) and (max-width: 1279px)" in css)
        admin(urls, "DELETE FROM pipeline_batches WHERE workspace_id = %s", ws)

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
