"""Live calling (29 Dec 2026, the Live Campaign Monitor's phase 1; dashboard/pipeline_live.py).

Against a throwaway database: Start calling makes a run and opens its Live page; pressing it again adds to the same
run (never two); the page counts from the records (waiting, calling, talked, not reached, interested), shows the call
in progress (ringing, then connected, with its timer), the queue and how calls ended; its body alone with X-Part:
live; Pause holds the queued calls (the dialler claims nothing, the rules queue nothing new) and Start calling is
refused while paused; Resume brings them back; Stop cancels the calls not made and those people wait for Start
calling again; a run whose first calls all ended is completed; while our Vobiz wallet holds calls back the page says
so; another workspace sees no run.

No network, no API key, no paid request, nobody dialled. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_live.py
"""

import asyncio
import sys
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline_calls as pc, pipeline_live as pl  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_pipeline_calls import weekday_at  # noqa: E402

failures = 0
OURS = "+918000000077"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def as_role(url: str, sql: str, *args):
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def run(urls, step):
    async def go():
        database = Database(urls.dashboard)
        await database.open()
        try:
            return await step(database)
        finally:
            await database.close()
    return asyncio.run(go())


def upload(client, which: str, name: str, data: bytes):
    return client.post("/pipeline/upload", data={"csrf": client.cookies.get("cv_csrf"), "which": which},
                       files={"file": (name, data, "application/octet-stream")})


def section(text: str, start: str, end: str = "") -> str:
    part = text.split(start, 1)[1] if start in text else ""
    return part.split(end, 1)[0] if end and end in part else part


def offline() -> None:
    print("offline")
    check("time on the page: minutes and seconds, spans in minutes, hours, days",
          (pl._clock(154), pl._clock(None), pl._span(timedelta(minutes=42)), pl._span(timedelta(hours=3, minutes=4)),
           pl._span(timedelta(days=3, hours=2))) == ("2:34", "—", "42m", "3h 04m", "3d 2h"))
    check("the lists counted as interested include the college ones, not deciding or no",
          "meeting_booked" in pl.INTERESTED and "enrolled" in pl.INTERESTED and "decision_pending" not in pl.INTERESTED
          and not set(pl.NOT_INTERESTED) & set(pl.INTERESTED))


def flow(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard), sender=sender, watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000095")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000095'")[0][0]
        pilot = [f"+9198000007{n:02d}" for n in range(1, 8)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s WHERE id = %s", pilot, ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik', 'live',"
                          " 'education_placement') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, OURS, emp)

        print("\nbefore any run")
        text = client.get("/pipeline/live").text
        check("Live calling: a tab, and an empty page pointing to the lists", 'href="/pipeline/live"' in text
              and "No calls started yet" in text and "/pipeline/people#lists" in text, text[:0])

        print("\nStart calling makes a run")
        upload(client, "students", "s.csv", b"Name,Phone\nAnu,9800000701\nBala,9800000702\nChitra,9800000703\n")
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        rid = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s", ws)
        check("one run, and the browser goes to its Live page", len(rid) == 1 and r.status_code == 303
              and r.headers["location"].startswith(f"/pipeline/live/{rid[0][0]}?done=started&n=3"),
              (rid, r.headers.get("location")))
        rid = rid[0][0]
        row = admin(urls, "SELECT sheet, state, people, employee_id, started_by_name <> '' FROM pipeline_runs"
                          " WHERE id = %s", rid)[0]
        check("  the Students list, running, 3 people, Karthik, who started it", row == ("students", "running", 3, emp,
                                                                                        True), row)
        check("  its first calls carry the run", admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE run_id = %s"
                                                             " AND kind = 'first_call' AND status = 'open'", rid)[0][0] == 3)
        text = client.get(f"/pipeline/live/{rid}?done=started&n=3").text
        body = section(text, 'class="plx-live-body"')
        check("  the page: Running, Karthik, 0% of 3, the three waiting, Pause and Stop",
              "Calling started for 3 people" in text and "Running" in text and "AI employee Karthik" in text
              and "0 of 3 people done" in body and "Anu" in body and "Chitra" in body
              and f"/pipeline/live/{rid}/pause" in text and f"/pipeline/live/{rid}/stop" in text, body[:1500])

        upload(client, "students", "more.csv", b"Name,Phone\nDev,9800000704\n")
        post(client, "/pipeline/start-calling", {"which": "students"})
        check("Start calling again while it runs: the same run, 4 people", admin(
              urls, "SELECT count(*), max(people) FROM pipeline_runs WHERE workspace_id = %s", ws)[0] == (1, 4))

        print("\nthe calls, counted from the records")
        at = weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11)
        run(urls, lambda d: pc.calls_once(d, at))
        claimed = [r[0] for r in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 1, 0, false)", at)]
        check("queued by the rules, one claimed by the dialler", len(claimed) == 1, claimed)
        who = admin(urls, "SELECT p.name FROM outbound_calls o JOIN pipeline_tasks t ON t.id = o.pipeline_task_id"
                          " JOIN pipeline_people p ON p.id = t.person_id WHERE o.id = %s", claimed[0])[0][0]
        body = client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text
        check("  X-Part: live sends the body alone", body.lstrip().startswith("{#") is False
              and "<html" not in body and 'class="plx-live-body"' in body, body[:200])
        now_part = section(body, 'aria-label="Call in progress"', "</section>")
        check(f"  the call in progress: {who}, ringing, a timer", who in now_part and "Ringing" in now_part
              and "data-since=" in now_part, now_part[:800])
        admin(urls, "UPDATE outbound_calls SET answered_at = now() - interval '40 seconds' WHERE id = %s", claimed[0])
        now_part = section(client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text,
                           'aria-label="Call in progress"', "</section>")
        check("  then connected", "Connected" in now_part and "The AI is talking with them" in now_part, now_part[:600])

        # it ends: talked, interested; another isn't reached
        admin(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now(), result = 'Talked' WHERE id = %s",
              claimed[0])
        admin(urls, "UPDATE pipeline_tasks t SET status = 'done', done_at = now() FROM outbound_calls o"
                    " WHERE o.id = %s AND t.id = o.pipeline_task_id", claimed[0])
        admin(urls, "UPDATE pipeline_people SET segment = 'interested' WHERE workspace_id = %s AND name = %s", ws, who)
        other = admin(urls, "SELECT o.id, p.name FROM outbound_calls o JOIN pipeline_tasks t ON t.id = o.pipeline_task_id"
                            " JOIN pipeline_people p ON p.id = t.person_id WHERE o.workspace_id = %s"
                            " AND o.status = 'queued' ORDER BY p.name LIMIT 1", ws)[0]
        admin(urls, "UPDATE outbound_calls SET status = 'gave_up', closed_at = now(), result = 'No answer', attempts = 3"
                    " WHERE id = %s", other[0])
        admin(urls, "UPDATE pipeline_tasks t SET status = 'cancelled', done_at = now(), result = 'Not reached'"
                    " FROM outbound_calls o WHERE o.id = %s AND t.id = o.pipeline_task_id", other[0])
        body = client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text
        tiles = section(body, 'class="plx-live-tiles"', "</ul>")
        check("  2 of 4 done: 1 talked, 1 interested, 1 not reached, 2 waiting, nobody calling",
              "50%" in body and "2 of 4 people done" in body and "<strong>1</strong><span>Talked" in tiles
              and "<strong>1</strong><span>Interested" in tiles and "<strong>1</strong><span>Not reached" in tiles
              and "<strong>2</strong><span>Waiting" in tiles and "<strong>0</strong><span>Calling now" in tiles, tiles)
        ended = section(body, 'aria-label="Latest results"', "</section>")
        check(f"  how they ended: {who} talked, Interested; {other[1]} not reached: No answer",
              who in ended and "Talked" in ended and "Interested" in ended and other[1] in ended
              and "Not reached: No answer" in ended, ended[:1200])

        print("\nPause")
        r = post(client, f"/pipeline/live/{rid}/pause", {})
        check("paused, saying so", r.status_code == 303 and "done=paused" in r.headers["location"]
              and admin(urls, "SELECT state, paused_at IS NOT NULL FROM pipeline_runs WHERE id = %s", rid)[0]
              == ("paused", True))
        check("  the dialler claims nothing", as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)",
                                                      at + timedelta(hours=1)) == [])
        before = admin(urls, "SELECT count(*) FROM outbound_calls WHERE workspace_id = %s", ws)[0][0]
        run(urls, lambda d: pc.calls_once(d, at + timedelta(hours=1)))
        check("  the rules queue nothing new for it", admin(
              urls, "SELECT count(*) FROM outbound_calls WHERE workspace_id = %s", ws)[0][0] == before)
        text = client.get(f"/pipeline/live/{rid}?done=paused").text
        check("  the page: Paused, Resume instead of Pause, the queue Paused", "Paused since" in text
              and f"/pipeline/live/{rid}/resume" in text and f"/pipeline/live/{rid}/pause" not in text
              and ">Paused</span>" in section(text, 'class="plx-live-queue"', "</ol>"), text[:0])
        upload(client, "students", "late.csv", b"Name,Phone\nEsha,9800000705\n")
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        check("  Start calling while paused: refused, saying why", r.status_code == 400 and "paused" in r.text
              and "Resume them on Live calling" in r.text, r.text[:0])
        r = post(client, f"/pipeline/live/{rid}/pause", {})
        check("  pausing twice: refused", r.status_code == 400)

        print("\nResume")
        r = post(client, f"/pipeline/live/{rid}/resume", {})
        check("running again; the queued calls are back", "done=resumed" in r.headers.get("location", "")
              and admin(urls, "SELECT state FROM pipeline_runs WHERE id = %s", rid)[0][0] == "running"
              and len(as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)",
                              weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 12))) >= 1)

        print("\nStop")
        admin(urls, "UPDATE outbound_calls SET status = 'queued' WHERE workspace_id = %s AND status = 'calling'", ws)
        r = post(client, f"/pipeline/live/{rid}/stop", {})
        state = admin(urls, "SELECT state, ended_at IS NOT NULL, ended_by_name <> '' FROM pipeline_runs WHERE id = %s",
                      rid)[0]
        check("stopped: the 2 calls not made cancelled", r.status_code == 303 and "done=stopped&n=2" in r.headers["location"]
              and state == ("stopped", True, True), (r.headers.get("location"), state))
        check("  those people wait for Start calling again; nothing queued", admin(
              urls, "SELECT count(*) FROM pipeline_people WHERE workspace_id = %s AND ready_to_call AND name <> 'Esha'",
              ws)[0][0] == 2 and admin(urls, "SELECT count(*) FROM outbound_calls WHERE workspace_id = %s"
                                             " AND status = 'queued'", ws)[0][0] == 0)
        text = client.get(f"/pipeline/live/{rid}?done=stopped&n=2").text
        check("  the page: Stopped, no buttons, no refreshing", "Stopped by" in text and "2 calls weren&#39;t made" in text
              and f"/pipeline/live/{rid}/resume" not in text and 'data-live-on="0"' in text, text[:0])

        print("\na second run, completed")
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        rid2 = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s AND state = 'running'", ws)[0][0]
        check("Start calling after a stop: a new run", rid2 != rid and f"/pipeline/live/{rid2}" in r.headers["location"])
        admin(urls, "UPDATE pipeline_tasks SET status = 'done', done_at = now() WHERE run_id = %s", rid2)
        text = client.get(f"/pipeline/live/{rid2}").text
        check("  every first call ended: Completed", admin(urls, "SELECT state FROM pipeline_runs WHERE id = %s",
                                                           rid2)[0][0] == "completed" and "Completed" in text, text[:0])
        r = client.get("/pipeline/live")
        text = client.get(r.headers["location"]).text
        check("  Live calling opens the newest; both runs to pick from", r.headers["location"] == f"/pipeline/live/{rid2}"
              and "Completed" in text and f'value="{rid}"' in text and f'value="{rid2}"' in text, text[:0])

        print("\ncalls held by our Vobiz wallet")
        r = post(client, "/pipeline/start-calling", {"which": "students"}) if admin(
            urls, "SELECT count(*) FROM pipeline_people WHERE workspace_id = %s AND ready_to_call", ws)[0][0] else None
        upload(client, "students", "held.csv", b"Name,Phone\nFarah,9800000706\n")
        post(client, "/pipeline/start-calling", {"which": "students"})
        rid3 = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s AND state = 'running'", ws)[0][0]
        app.state.templates.env.globals["calls_held"] = lambda: True
        text = client.get(f"/pipeline/live/{rid3}").text
        check("the page says no call goes out until a top-up", "calling balance is low" in text
              and "within 5 minutes of a top-up" in text, text[:0])
        app.state.templates.env.globals["calls_held"] = lambda: False

        print("\nanother workspace")
        with psycopg.connect(urls.dashboard, autocommit=False) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, true)", ("00000000-0000-0000-0000-00000000abcd",))
            seen = conn.execute("SELECT count(*) FROM pipeline_runs").fetchone()[0]
        check("sees no runs", seen == 0, seen)
        r = client.get("/pipeline/live/00000000-0000-0000-0000-000000000001")
        check("  a run that isn't here: back to Live calling, saying so", r.status_code in (303, 404, 400), r.status_code)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
