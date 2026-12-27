"""The Pipeline redesign, phase 1 (27 Dec 2026): the shared header and the bell.

Against a throwaway database (nothing sent anywhere): every Pipeline page (the six tabs and a person's page) has the
breadcrumb, the search (to People), the bell and the six tabs with the right one marked; the bell lists calls, WhatsApp
messages and resumes of the last 7 days and the team's late to-dos, newest first, never the team's own changes, the
AI's planning notes, older events or another workspace's; it counts what is new to each person; "Mark all as read"
(CSRF checked) clears the count for that person only, back on the page it was pressed on; something newer counts again.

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
