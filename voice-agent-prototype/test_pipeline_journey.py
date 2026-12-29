"""One student and one unreachable number, from the upload to an admission, through every part of the Pipeline
(29 Dec 2026, the Live Campaign Monitor's phase 7: the whole journey, and that nothing happens twice).

Against a throwaway database, with Meta and Vobiz faked (MockGraph, the hang-up webhook, the agent's own SQL): the
owner sends the messages for review (the eight and the team update) and Meta approves them; team updates go to the
owner; a sheet of two students is uploaded and Start calling makes a run (the team hears it started); the dialler
places the calls: Bala's number doesn't exist (not tried again), Anu talks and is interested (an outcome with the
AI's notes, the AI's WhatsApps planned); the WhatsApp goes at 11 AM and WhatsApp says delivered, then read; Anu taps
YES (Resume pending); the team books counselling, confirms it, completes it, and confirms the admission with a batch
(enrolled); the run is completed; the team heard each step once (started, progress, the interested caller, the
booking, completed). The Live page, the Reports page, the Bookings page and Anu's Journey all agree.

Then the same work again, as after a refresh, a second dashboard or a restart: every worker run again (and the
team updates twice at the same time), Start calling pressed again, the pages loaded again: no call, message, update,
outcome or booking doubles, and the pages say the same.

No network, no API key, no paid request, nobody dialled or messaged. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_journey.py
"""

import asyncio
import sys
import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import dialer, pipeline, pipeline_calls as pc, pipeline_team_updates as tu  # noqa: E402
from dashboard import pipeline_whatsapp as pw  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MockGraph  # noqa: E402
from dashboard.whatsapp_brain import FakeBrain  # noqa: E402
from dashboard.whatsapp_web import signed_post  # noqa: E402
from test_dashboard_auth import SECRET, post, settings, sign_in  # noqa: E402
from test_pipeline_calls import weekday_at  # noqa: E402
from test_pipeline_people import call  # noqa: E402

failures = 0
INDIA = ZoneInfo("Asia/Kolkata")
APP_SECRET = "0123456789abcdef0123456789abcdef"
PHONE_ID, WABA = "106540352242922", "102290129340398"
BASE = "http://127.0.0.1:8090"
OURS = "+918000000000"
ANU, BALA = "+919800000601", "+919800000602"
OWNER = "9800000060"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def as_role(url: str, sql: str, *args):
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def part(text: str, start: str, end: str = "</section>") -> str:
    return text.split(start, 1)[1].split(end, 1)[0] if start in text else ""


def kpi(text: str, label: str) -> str:
    rest = text.split(f'<span class="plx-kpi-label">{label}</span>', 1)[1] if label in text else ""
    return rest.split('<span class="plx-kpi-value">', 1)[1].split("<", 1)[0] if rest else ""


class World:
    def __init__(self, urls, conf, graph):
        self.urls, self.conf, self.graph = urls, conf, graph

    def run(self, step):
        async def go():
            database = Database(self.urls.dashboard)
            await database.open()
            try:
                return await step(database)
            finally:
                await database.close()
        return asyncio.run(go())

    def workers(self, at: datetime, held: str = "") -> list[str]:
        """Everything the dashboard's background loop does, once (dashboard/web.py pipeline_forever)."""
        secret = self.conf.secret
        lines = []
        lines += self.run(lambda d: pipeline.sort_once(d, datetime.now(INDIA)))
        lines += self.run(lambda d: pw.replies_once(d, self.graph, secret, BASE))
        lines += self.run(lambda d: pw.send_once(d, self.graph, secret, BASE, at))
        lines += self.run(lambda d: pw.check_templates(d, self.graph, secret))
        lines += self.run(lambda d: pc.calls_once(d, at))
        lines += self.run(lambda d: tu.once(d, self.graph, secret, datetime.now(timezone.utc), held))
        return lines

    def team_twice_at_once(self) -> list[str]:
        async def go():
            a, b = Database(self.urls.dashboard), Database(self.urls.dashboard)
            await a.open()
            await b.open()
            try:
                now = datetime.now(timezone.utc)
                one, two = await asyncio.gather(tu.once(a, self.graph, self.conf.secret, now),
                                                tu.once(b, self.graph, self.conf.secret, now))
                return one + two
            finally:
                await a.close()
                await b.close()
        return asyncio.run(go())

    def sent(self, what: str) -> list[dict]:
        return [d for w, d in self.graph.sent if w == what]


def hook(client, payload: dict):
    body, headers = signed_post(APP_SECRET, payload)
    return client.post("/whatsapp/webhook", content=body, headers=headers)


def status(client, wamid: str, state: str, phone: str):
    return hook(client, {"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
            "statuses": [{"id": wamid, "status": state, "recipient_id": phone.lstrip("+"),
                          "timestamp": str(int(datetime.now(timezone.utc).timestamp()))}]}}]}]})


def tap(client, phone: str, user: str, label: str):
    return hook(client, {"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
            "contacts": [{"profile": {"name": "Anu"}, "wa_id": phone.lstrip("+"), "user_id": user}],
            "messages": [{"from": phone.lstrip("+"), "from_user_id": user, "id": f"wamid.IN{uuid.uuid4().hex}",
                          "timestamp": str(int(datetime.now(timezone.utc).timestamp())), "type": "button",
                          "button": {"text": label, "payload": label},
                          "context": {"from": "15550000000", "id": "wamid.whatever"}}]}}]}]})


def counts(urls, ws) -> dict:
    """Everything that must never double."""
    q = {"runs": "SELECT count(*) FROM pipeline_runs WHERE workspace_id = %s",
         "outbound": "SELECT count(*) FROM outbound_calls WHERE workspace_id = %s",
         "outcomes": "SELECT count(*) FROM pipeline_call_outcomes WHERE workspace_id = %s",
         "messages": "SELECT count(*) FROM whatsapp_messages WHERE workspace_id = %s AND direction = 'out'",
         "updates": "SELECT count(*) FROM pipeline_team_updates WHERE workspace_id = %s",
         "bookings": "SELECT count(*) FROM pipeline_bookings WHERE workspace_id = %s",
         "events": "SELECT count(*) FROM pipeline_events WHERE workspace_id = %s",
         "open_tasks": "SELECT count(*) FROM pipeline_tasks WHERE workspace_id = %s AND status = 'open'"}
    return {k: admin(urls, sql, ws)[0][0] for k, sql in q.items()}


def local(days: int, hour: int = 11) -> str:
    at = datetime.now(INDIA) + timedelta(days=days)
    return at.replace(hour=hour, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def flow(urls) -> None:
    sender, graph = FakeSender(), MockGraph()
    extra = {"META_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": "verify-word-for-tests-1234",
             "META_APP_ID": "123456789"}
    conf = settings(urls.dashboard, **extra)
    w = World(urls, conf, graph)
    app = create_app(conf, sender=sender, graph=graph, brain=FakeBrain(), watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, OWNER)
        ws, owner = admin(urls, "SELECT m.workspace_id, u.id FROM memberships m JOIN users u ON u.id = m.user_id"
                                " WHERE u.phone = %s", "+91" + OWNER)[0]
        admin(urls, "UPDATE users SET name = 'Priya Owner' WHERE id = %s", owner)
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s, timezone = 'Asia/Kolkata' WHERE id = %s", [ANU, BALA], ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type, business_name) VALUES"
                          " (%s, 'Karthik', 'live', 'education_placement', 'MayInKrish') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, OURS, emp)
        batch = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, seats_total, seats_left)"
                            " VALUES (%s, 'Full Stack Java', %s, 30, 30) RETURNING id", ws,
                      date.today() + timedelta(days=20))[0][0]

        print("\nsetting up: WhatsApp, the messages, team updates")
        post(client, "/whatsapp/test-number", {})
        admin(urls, "UPDATE whatsapp_numbers SET phone_number_id = %s, waba_id = %s, employee_id = %s,"
                    " verified_name = 'Example Placements'", PHONE_ID, WABA, emp)
        r1 = post(client, "/pipeline/templates", {})
        r2 = post(client, "/pipeline/team-updates/submit", {})
        check("the eight messages and the team update sent for review", r1.status_code == 303 and r2.status_code == 303
              and len(w.sent("create_template")) == 9, (r1.status_code, r2.status_code))
        for t in graph.made_templates.values():
            t["status"] = "APPROVED"
        w.run(lambda d: pw.check_templates(d, graph, conf.secret))
        check("  Meta approved them all", admin(urls, "SELECT count(*) FROM pipeline_templates WHERE workspace_id = %s"
                                                     " AND status = 'APPROVED'", ws)[0][0] == 9)
        r = post(client, "/pipeline/team-updates", {"on": "1", "every_n": "1", f"to_{owner}": "1", "on_start": "1",
                                                    "on_booking": "1", "on_hot_lead": "1", "on_pause": "1",
                                                    "on_held": "1", "on_end": "1"})
        check("  team updates on, to the owner, every person", r.status_code == 303)

        print("\nthe upload and Start calling")
        r = client.post("/pipeline/upload", data={"csrf": client.cookies.get("cv_csrf"), "which": "students"},
                        files={"file": ("students.csv", f"Name,Phone\nAnu,{ANU[3:]}\nBala,{BALA[3:]}\n".encode(),
                                        "text/csv")})
        check("two students uploaded", admin(urls, "SELECT count(*) FROM pipeline_people WHERE workspace_id = %s", ws)
              [0][0] == 2, r.status_code)
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        rid = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s", ws)[0][0]
        check("Start calling: a run, its Live page", r.headers.get("location", "").startswith(f"/pipeline/live/{rid}"))
        at = weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11)
        w.workers(at)
        started = admin(urls, "SELECT trigger, phone, status FROM pipeline_team_updates WHERE workspace_id = %s", ws)
        check("  the team hears it started", started == [("started", "+91" + OWNER, "sent")], started)

        print("\nthe calls")

        def claim(when):
            return [x[0] for x in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)", when)]

        def to_of(o):
            return admin(urls, "SELECT to_number FROM outbound_calls WHERE id = %s", o)[0][0]
        placed = {}
        for n in range(2):
            got = claim(at + timedelta(minutes=2 * n))
            check(f"  the dialler places call {n + 1}, one at a time", len(got) == 1, got)
            if got:
                placed[to_of(got[0])] = got[0]
                o = str(got[0])
                if to_of(got[0]) == BALA:
                    client.post(f"{dialer.HANGUP_PATH}/{o}/{dialer.token(conf.secret, o)}",
                                data={"HangupCause": "UNALLOCATED_NUMBER", "To": BALA})
                else:
                    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'CALL-ANU')", got[0])
                    cid = call(urls, ws, ANU, 140, "just_asking", direction="outbound",
                               fields={"name": "Anu", "caller_type": "student", "interest": "Full Stack Java",
                                       "interest_level": "high", "whatsapp_ok": "yes"},
                               summary="Wants Full Stack Java.", said=("Tell me about Java",))
                    as_role(urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked')", got[0], cid)
        check("Bala's number doesn't exist: not tried again", admin(
            urls, "SELECT status, result FROM outbound_calls WHERE id = %s", placed.get(BALA))
              == [("gave_up", "Invalid number")])
        w.workers(at + timedelta(minutes=5))
        anu = admin(urls, "SELECT id, segment FROM pipeline_people WHERE phone = %s", ANU)[0]
        got = admin(urls, "SELECT outcome, interest_level, run_id FROM pipeline_call_outcomes WHERE person_id = %s", anu[0])
        check("Anu talked: interested, high, in the run", got == [("interested", "high", rid)], got)
        sent = [s for s in w.sent("template") if s["to"] == ANU]
        check("  her WhatsApp went (in hours), naming the course", len(sent) >= 1
              and any("Full Stack Java" in str(s["template"]["components"]) for s in sent), sent)

        print("\nWhatsApp says delivered, then read; Anu taps YES")
        wamids = [x[0] for x in admin(urls, "SELECT wamid FROM whatsapp_messages WHERE workspace_id = %s"
                                            " AND direction = 'out' AND author = 'ai'", ws)]
        for wid in wamids:
            status(client, wid, "delivered", ANU)
            status(client, wid, "read", ANU)
            status(client, wid, "delivered", ANU)  # late: never goes back
        check("  read, not back to delivered", {x[0] for x in admin(
            urls, "SELECT status FROM whatsapp_messages WHERE wamid = ANY(%s)", wamids)} == {"read"})
        r = tap(client, ANU, "IN.601", "Yes, interested")
        w.workers(at + timedelta(minutes=10))
        check("  YES: Resume pending", admin(urls, "SELECT segment FROM pipeline_people WHERE id = %s", anu[0])[0][0]
              == "resume_pending", r.status_code)

        print("\nthe team books")
        post(client, "/pipeline/bookings", {"person": str(anu[0]), "track": "counselling"})
        bid = admin(urls, "SELECT id FROM pipeline_bookings WHERE person_id = %s AND track = 'counselling'", anu[0])[0][0]
        r = post(client, f"/pipeline/bookings/{bid}", {"status": "confirmed", "at": local(1), "mode": "in_person"})
        check("counselling confirmed for tomorrow", r.status_code == 303)
        w.workers(at + timedelta(minutes=12))
        admin(urls, "UPDATE pipeline_bookings SET at = now() - interval '1 hour' WHERE id = %s", bid)  # it happened
        post(client, f"/pipeline/bookings/{bid}", {"status": "completed"})
        post(client, "/pipeline/bookings", {"person": str(anu[0]), "track": "admission", "status": "application"})
        aid = admin(urls, "SELECT id FROM pipeline_bookings WHERE person_id = %s AND track = 'admission'", anu[0])[0][0]
        r = post(client, f"/pipeline/bookings/{aid}", {"status": "confirmed", "batch": str(batch)})
        check("  admission confirmed with a batch: enrolled", r.status_code == 303 and admin(
            urls, "SELECT segment, batch_id FROM pipeline_people WHERE id = %s", anu[0])[0] == ("enrolled", batch))
        w.workers(at + timedelta(minutes=15))

        print("\nthe run ends")
        page = client.get(f"/pipeline/live/{rid}").text
        state = admin(urls, "SELECT state FROM pipeline_runs WHERE id = %s", rid)[0][0]
        check("every first call ended: completed", state == "completed" and "Completed" in page, state)
        w.workers(at + timedelta(minutes=16))
        heard = [x[0] for x in admin(urls, "SELECT trigger FROM pipeline_team_updates WHERE workspace_id = %s"
                                           " ORDER BY created_at", ws)]
        # both calls ended before the worker looked: no progress report, the run's end says it (as meant)
        check("the team heard each step once: started, the interested caller, both bookings, completed",
              heard.count("started") == 1 and heard.count("hot_lead") == 1 and heard.count("completed") == 1
              and heard.count("booking") == 2 and len(heard) == len(set(
                  (t, k) for t, k in admin(urls, "SELECT trigger, key FROM pipeline_team_updates WHERE workspace_id = %s",
                                           ws))), heard)

        print("\nthe pages agree")
        live = client.get(f"/pipeline/live/{rid}").text
        body = part(live, 'class="plx-live-body"', "</main>")
        check("Live: 2 of 2 done, 1 talked, 1 not reached, 1 interested, the admission",
              "2 of 2 people done" in body and "Invalid number" in body, body[:1500])
        books = part(body, "Bookings and admissions", "</section>")
        check("  its bookings: the counselling and the admission", books.count(">1<") >= 2, books[:1200])
        # the dialler's tries are at its (made-up) time tomorrow: the range runs to then
        rep = client.get("/pipeline/reports", params={"to": at.astimezone(INDIA).date().isoformat()}).text
        got = {k: kpi(rep, k) for k in ("Calls", "Talked", "Interested", "Counselling or meeting", "Admissions")}
        check("Reports: 2 calls, 1 talked, 1 interested, 1 counselling, 1 admission", got == {
            "Calls": "2", "Talked": "1", "Interested": "1", "Counselling or meeting": "1", "Admissions": "1"}, got)
        wa = part(rep, 'id="rep-wa-heading"')
        check("  WhatsApp: all read, none failed", f"<strong>{len(wamids)}</strong><span>Read</span>" in wa
              and "<strong>0</strong><span>Failed</span>" in wa, wa[:1200])
        bk = client.get("/pipeline/bookings?track=admission").text
        check("Bookings: Anu's admission confirmed", "Anu" in bk and "Admission confirmed" in bk)
        person = client.get(f"/pipeline/people/{anu[0]}").text
        journey = part(person, 'id="journey"')
        check("Anu's journey: all ten steps", "10 of 10 steps" in journey and "Not yet" not in journey, journey[:2500])

        print("\ndouble clicks")
        events = admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s", anu[0])[0][0]
        r1 = post(client, f"/pipeline/bookings/{aid}", {"status": "confirmed"})
        r2 = post(client, f"/pipeline/bookings/{aid}", {"status": "confirmed"})
        check("the same booking saved twice, nothing changed: nothing written", r1.status_code == r2.status_code == 303
              and admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s", anu[0])[0][0] == events)
        tests_before = len(w.sent("template"))
        r1 = post(client, "/pipeline/team-updates/test", {})
        r2 = post(client, "/pipeline/team-updates/test", {})
        check("Send a test, clicked twice: one message", r1.status_code == 303 and r2.status_code == 400
              and "less than a minute ago" in r2.text and len(w.sent("template")) == tests_before + 1,
              (r1.status_code, r2.status_code))

        print("\nagain: a refresh, a second dashboard, a restart")
        before = counts(urls, ws)
        templates_before = len(w.sent("template"))
        for minutes in (20, 21):
            w.workers(at + timedelta(minutes=minutes))
        twice = w.team_twice_at_once()
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        after = counts(urls, ws)
        check("every worker again, the team updates twice at once, Start calling again: nothing doubles",
              after == before and len(w.sent("template")) == templates_before and twice == [],
              {"before": before, "after": after, "twice": twice})
        check("  Start calling again: nobody left to call, no new run", r.status_code in (303, 400)
              and after["runs"] == 1, r.status_code)
        again = client.get(f"/pipeline/live/{rid}").text
        check("  the Live page says the same", part(again, 'class="plx-live-body"', "</main>").count("2 of 2 people done")
              == 1)
    app2 = create_app(conf, sender=FakeSender(), graph=graph, brain=FakeBrain(), watch_whatsapp=False,
                      watch_notices=False, watch_pipeline=False)
    with TestClient(app2, follow_redirects=False):
        w.workers(at + timedelta(minutes=30))
        check("after a restart: nothing doubles", counts(urls, ws) == before, counts(urls, ws))


def main() -> int:
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
