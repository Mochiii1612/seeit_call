"""Dialer safety (31 Dec 2026, migrations/0088): a queued Pipeline call, or a waiting Pipeline WhatsApp, does not go out
once what it came from has ended or is held.

Against a throwaway database: a run paused or stopped while a call is ringing is not dialled again; a rule switched off,
or a to-do ticked off, after its call was queued stops the call; a claimed call held before it is placed is put back;
two claims never give one business two calls (held open against each other, and hammered from four connections);
a claim that dies leaves nothing stuck; the paired WhatsApps wait or are cancelled, and others are sent; callbacks are
claimed and retried as before; docs/DIALER_SAFETY_ROLLBACK.sql puts the old functions back.

No network, no API key, nothing dialled or sent (MockCalls, MockGraph). Needs the laptop's Postgres (dev/compose.yaml).

    python test_dialer_safety.py
"""

import asyncio
import sys
import threading
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import dialer, pipeline, pipeline_calls as pc, pipeline_whatsapp as pw  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MockGraph  # noqa: E402
from dashboard.whatsapp_brain import FakeBrain  # noqa: E402
from test_dashboard_auth import SECRET, post, settings, sign_in  # noqa: E402
from test_pipeline_calls import INDIA, weekday_at  # noqa: E402

APP: TestClient
failures = 0
ROOT = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8090"
APP_SECRET = "0123456789abcdef0123456789abcdef"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def as_dashboard(urls, sql: str, *args):
    with psycopg.connect(urls.dashboard, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


CLAIM = "SELECT id FROM claim_due_callbacks(%s, %s, 0, false)"


def claim(urls, at, live: int = 5) -> list:
    return [r[0] for r in as_dashboard(urls, CLAIM, at, live)]


def run(urls, step):
    async def go():
        database = Database(urls.dashboard)
        await database.open()
        try:
            return await step(database)
        finally:
            await database.close()
    return asyncio.run(go())


class Business:
    """One Pipeline workspace with a live employee and number, signed in through the real app."""

    def __init__(self, urls, app, sender, number: int):
        self.urls, self.n = urls, number
        self.client = TestClient(app, follow_redirects=False)
        phone = f"98000009{number:02d}"
        sign_in(self.client, sender, phone)
        self.ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                              " WHERE u.phone = %s", f"+91{phone}")[0][0]
        self.phones = [f"+919{number:02d}00007{i:02d}" for i in range(40)]
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now(), pilot_numbers = %s WHERE id = %s",
              self.phones, self.ws)
        self.emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik',"
                               " 'live', 'education_placement') RETURNING id", self.ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", self.ws,
              f"+9180000009{number:02d}", self.emp)
        self.used = 0

    def person(self, kind: str = "first_call", segment: str = "new", *, run_id=None, due=None):
        """A person with one open AI to-do of `kind`: (person, to-do)."""
        phone = self.phones[self.used]
        self.used += 1
        p = admin(self.urls, "INSERT INTO pipeline_people (workspace_id, phone, name, segment, source, whatsapp_ok)"
                             " VALUES (%s, %s, %s, %s, 'team', true) RETURNING id", self.ws, phone,
                  f"Person{self.used}", segment)[0][0]
        return p, self.task(p, kind, run_id=run_id, due=due)

    def task(self, person, kind: str, *, run_id=None, due=None, from_run=None):
        return admin(self.urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, run_id,"
                                " from_run_id) VALUES (%s, %s, %s, %s, 'ai', coalesce(%s, now()), %s, %s) RETURNING id",
                     self.ws, person, kind, kind, due, run_id, from_run)[0][0]

    def new_run(self, people: int = 1):
        return admin(self.urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people) VALUES (%s, 'students', %s)"
                                " RETURNING id", self.ws, people)[0][0]

    def queue(self, at):
        run(self.urls, lambda d: pc.calls_once(d, at))

    def row(self, task):
        rows = admin(self.urls, "SELECT id, status, attempts, result, due_at FROM outbound_calls"
                                " WHERE pipeline_task_id = %s", task)
        return rows[0] if rows else None

    def todo(self, task):
        return admin(self.urls, "SELECT status, result FROM pipeline_tasks WHERE id = %s", task)[0]

    def act(self, run_id, action: str):
        r = post(self.client, f"/pipeline/live/{run_id}/{action}", {})
        assert r.status_code == 303, (action, r.status_code, r.text[:300])

    def rules(self, *off: str):
        r = post(self.client, "/pipeline/calls/rules", {f"on_{k}": "1" for k in pc.STEPS if k not in off})
        assert r.status_code == 303, r.status_code

    def park(self):
        """Out of the way of the next case."""
        admin(self.urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now() WHERE workspace_id = %s"
                         " AND status IN ('queued', 'calling')", self.ws)
        admin(self.urls, "UPDATE pipeline_tasks SET status = 'cancelled' WHERE workspace_id = %s AND status = 'open'",
              self.ws)
        admin(self.urls, "UPDATE pipeline_runs SET state = 'completed', paused_at = NULL, ended_at = now() WHERE"
                         " workspace_id = %s AND state IN ('running', 'paused')", self.ws)
        self.rules()


def hang_up(urls, outbound_id) -> str | None:
    """Vobiz's hang-up callback for a call nobody picked up, at the real route; the queue row's status after it."""
    token = dialer.token(SECRET.encode(), str(outbound_id))
    r = APP.post(f"{dialer.HANGUP_PATH}/{outbound_id}/{token}", data={"HangupCause": "NO_ANSWER"})
    assert r.status_code == 200, r.status_code
    return admin(urls, "SELECT status FROM outbound_calls WHERE id = %s", outbound_id)[0][0]


def ringing(a: Business, at, kind="first_call"):
    """A run with one person, their first call claimed (ringing)."""
    rid = a.new_run()
    person, task = a.person(kind, run_id=rid)
    a.queue(at)
    claimed = claim(a.urls, at)
    assert claimed == [a.row(task)[0]], claimed
    return rid, person, task, claimed[0]


def flow(urls) -> None:
    sender, graph = FakeSender(), MockGraph()
    extra = {"META_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": "verify-word-for-tests-1234",
             "META_APP_ID": "123456789"}
    config = settings(urls.dashboard, **extra)
    app = create_app(config, sender=sender, graph=graph, brain=FakeBrain(), watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)
    global APP
    with TestClient(app) as APP:  # the app's own start and stop, once
        a, b = Business(urls, app, sender, 1), Business(urls, app, sender, 2)
        at = weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11)
        later = at + timedelta(hours=3)  # past the retry gap, still in calling hours

        print("\n1. Pause while a call is ringing, then not answered")
        rid, person, task, oc = ringing(a, at)
        a.act(rid, "pause")
        check("the call already ringing is left alone", a.row(task)[1] == "calling")
        check("  no answer: kept, not for now", hang_up(urls, oc) == "queued"
              and a.row(task)[4] > datetime.now(timezone.utc) + timedelta(days=3650), a.row(task))
        a.queue(later)
        check("  not dialled again, at any time of day", claim(urls, later) == []
              and claim(urls, later + timedelta(days=7)) == [])
        check("  its outcome is recorded, the try counted", a.row(task)[2] == 1 and admin(
              urls, "SELECT outcome FROM pipeline_call_outcomes WHERE outbound_id = %s", oc) == [("no_answer",)])
        r = post(a.client, f"/pipeline/people/{person}/call", {"step": "first_call"})
        check("  Call now while paused: refused", r.status_code == 400 and "paused" in r.text, r.status_code)
        a.act(rid, "resume")
        back = a.row(task)[4]
        check("Resume: tried again after the retry gap, not before", back == at + timedelta(minutes=120)
              and claim(urls, at + timedelta(minutes=60)) == [] and claim(urls, later) == [oc], back)
        a.park()

        print("\n2. Stop while a call is ringing, then not answered")
        rid, person, task, oc = ringing(a, at)
        a.act(rid, "stop")
        check("no answer: cancelled, not tried again", hang_up(urls, oc) == "cancelled"
              and a.row(task)[1:4] == ("cancelled", 1, "Stopped"), a.row(task))
        a.queue(later)
        check("  never dialled again; the to-do closed; they wait for Start calling", claim(urls, later) == []
              and claim(urls, later + timedelta(days=2)) == [] and a.todo(task)[0] == "cancelled"
              and admin(urls, "SELECT ready_to_call FROM pipeline_people WHERE id = %s", person) == [(True,)],
              a.todo(task))
        check("  the run stays stopped, its outcome recorded", admin(
              urls, "SELECT state FROM pipeline_runs WHERE id = %s", rid) == [("stopped",)] and admin(
              urls, "SELECT count(*) FROM pipeline_call_outcomes WHERE outbound_id = %s", oc) == [(1,)])
        a.park()
        rid, _, task, oc = ringing(a, at)
        a.act(rid, "stop")
        as_dashboard_agent = psycopg.connect(urls.agent, autocommit=True)
        status = as_dashboard_agent.execute("SELECT outbound_finished(%s, NULL, false, '')", (oc,)).fetchone()[0]
        as_dashboard_agent.close()
        check("  answered but nobody spoke, after Stop: not tried again", status == "cancelled", status)
        a.park()

        print("\n3. A rule switched off after its call was queued")
        _, resume_task = a.person("resume_chase", "resume_pending")
        _, other_task = a.person("first_call")
        _, b_task = b.person("resume_chase", "resume_pending")
        a.queue(at)
        a.rules("resume_chase")
        got = claim(urls, at)
        check("the switched-off rule's call is not claimed", a.row(resume_task)[1:3] == ("queued", 0)
              and a.row(resume_task)[0] not in got, (got, a.row(resume_task)))
        check("  another rule's call, and another business's same rule, are", set(got) == {a.row(other_task)[0],
                                                                                        b.row(b_task)[0]}, got)
        owner = admin(urls, "SELECT user_id FROM memberships WHERE workspace_id = %s", a.ws)[0][0]
        view = run(urls, lambda d: pc.calls_view(d, SimpleNamespace(workspace_id=a.ws, user_id=owner), at))
        states = {w["kind"]: w["state"] for w in view["waiting"]}
        check("  the Calls view says it waits, not that it is queued",
              states.get("resume_chase") == "Waiting: this rule is switched off", states)
        admin(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE id = ANY(%s)", got)
        claim(urls, at + timedelta(days=6))
        check("  not given up for being late while switched off", a.row(resume_task)[1] == "queued", a.row(resume_task))
        a.rules()
        check("switched on again: claimed", claim(urls, weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 12))
              == [a.row(resume_task)[0]])
        a.park(), b.park()

        print("\n4. A to-do ticked off after its call was queued")
        _, done_task = a.person()
        _, keep_task = a.person()
        a.queue(at)
        admin(urls, "UPDATE pipeline_tasks SET status = 'done', result = 'Done by the team' WHERE id = %s", done_task)
        got = claim(urls, at)
        check("its call is not claimed, and is cancelled", got == [a.row(keep_task)[0]]
              and a.row(done_task)[1:3] == ("cancelled", 0), (got, a.row(done_task)))
        check("  the to-do and the others are as they were", a.todo(done_task) == ("done", "Done by the team")
              and a.todo(keep_task)[0] == "open")
        a.park()
        _, task = a.person()
        a.queue(at)
        closing = psycopg.connect(urls.admin)  # the team is ticking it off: not committed yet
        closing.execute("UPDATE pipeline_tasks SET status = 'cancelled' WHERE id = %s", (task,))
        started = time.monotonic()
        during = claim(urls, at)
        check("  one being closed right now is passed over, without waiting", during == []
              and time.monotonic() - started < 2, during)
        closing.commit()
        closing.close()
        check("  and after", claim(urls, at) == [] and a.row(task)[1] == "cancelled")
        a.park()

        print("\n4b. Held after the claim, before the call is placed")
        rid_b = b.new_run()
        _, task_a = a.person(due=datetime.now(timezone.utc) - timedelta(hours=2))
        _, task_b = b.person(run_id=rid_b)
        a.queue(at), b.queue(at)

        class Pausing(dialer.MockCalls):
            mode = "live"

            async def make_call(self, body):
                b.act(rid_b, "pause")  # Pause pressed while the first call of the pass is being placed
                return await super().make_call(body)

        calls, attempts = Pausing(), []
        dial_at = at
        out = run(urls, lambda d: dialer.dial_once(d, calls, config, None, now=dial_at, attempts=attempts))
        check("only the first is dialled", len(calls.placed) == 1 and any("not dialled: its run is paused" in what
                                                                          for _, what in out), out)
        check("  the other back in the queue, the try not counted, no attempt noted", b.row(task_b)[1:3]
              == ("queued", 0) and len(attempts) == 1, (b.row(task_b), len(attempts)))
        a.park(), b.park()

        print("\n5 and 6. Two claims at once")
        for _ in range(14):
            a.person()
        for _ in range(3):
            b.person()
        a.queue(at), b.queue(at)
        first, second = psycopg.connect(urls.dashboard), psycopg.connect(urls.dashboard)
        one = first.execute(CLAIM, (at, 1)).fetchall()
        got: list = []
        other = threading.Thread(target=lambda: got.append(second.execute(CLAIM, (at, 1)).fetchall()))
        other.start()
        other.join(0.7)
        waited = other.is_alive()
        first.commit()
        other.join(10)
        second.commit()
        first.close(), second.close()
        calling = admin(urls, "SELECT workspace_id, count(*) FROM outbound_calls WHERE status = 'calling' GROUP BY 1")
        check("the second waits for the first, then claims nothing more (one line, 14 queued)", waited
              and len(one) == 1 and got == [[]] and [n for _, n in calling] == [1], (waited, one, got, calling))
        admin(urls, "UPDATE outbound_calls SET status = 'queued', attempts = 0, last_try_at = NULL"
                    " WHERE status = 'calling'")
        worst, rounds, took = 0, 25, []
        for _ in range(rounds):
            barrier = threading.Barrier(4)

            def worker(live):
                with psycopg.connect(urls.dashboard, autocommit=True) as conn:
                    barrier.wait()
                    t = time.monotonic()
                    conn.execute(CLAIM, (at, live)).fetchall()
                    took.append(time.monotonic() - t)

            threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 1, 2, 5)]
            [t.start() for t in threads]
            [t.join(20) for t in threads]
            per = [n for _, n in admin(urls, "SELECT workspace_id, count(*) FROM outbound_calls WHERE status ="
                                             " 'calling' GROUP BY 1")]
            worst = max([worst, *per])
            total = sum(per)
            admin(urls, "UPDATE outbound_calls SET status = 'queued', attempts = 0, last_try_at = NULL"
                        " WHERE status = 'calling'")
        check(f"four claims at once, {rounds} times: never two calls for one business, both businesses served",
              worst == 1 and total == 2, (worst, total))
        print(f"       (claim: median {sorted(took)[len(took) // 2] * 1000:.1f} ms, slowest {max(took) * 1000:.1f} ms)")
        a.park(), b.park()

        print("\n7. A claim that dies")
        _, task = a.person()
        a.queue(at)
        dying = psycopg.connect(urls.dashboard)
        dying.execute(CLAIM, (at, 5)).fetchall()
        dying.close()  # before commit: the process went
        check("uncommitted: still queued, no try used, the lock free", a.row(task)[1:3] == ("queued", 0)
              and claim(urls, at) == [a.row(task)[0]])
        claim(urls, at + timedelta(minutes=25))
        check("committed but never placed: queued again after 20 minutes, the try counted",
              a.row(task)[1:3] == ("queued", 1), a.row(task))
        a.park()
        for action, expect in (("pause", "queued"), ("stop", "cancelled")):
            rid, _, task, oc = ringing(a, at)
            a.act(rid, action)
            claim(urls, at + timedelta(minutes=25))
            check(f"  the same with its run {'paused' if action == 'pause' else 'stopped'} by then: {expect}, not dialled", a.row(task)[1] == expect
                  and claim(urls, later) == [], a.row(task))
            a.park()

        print("\ncallbacks as before")
        admin(urls, "INSERT INTO callout_settings (workspace_id) VALUES (%s) ON CONFLICT DO NOTHING", a.ws)
        admin(urls, "UPDATE callout_settings SET callbacks_on = true, on_since = now() WHERE workspace_id = %s", a.ws)
        cb = admin(urls, "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, due_at, consent_at,"
                         " consent_said) VALUES (%s, %s, '+919800000999', 'callback', %s, now(), 'call me') RETURNING id",
                   a.ws, a.emp, at - timedelta(hours=1))[0][0]
        a.rules(*pc.STEPS)
        check("a callback is claimed with every Pipeline rule off", claim(urls, at) == [cb])
        check("  and retried", hang_up(urls, cb) == "queued" and claim(urls, later) == [cb])
        a.park()

        messages(urls, a, b, graph, config)


def messages(urls, a: Business, b: Business, graph, config) -> None:
    print("\n8, 9 and 10. WhatsApp")
    post(a.client, "/whatsapp/test-number", {})
    admin(urls, "UPDATE whatsapp_numbers SET phone_number_id = '106540352242922', waba_id = '102290129340398',"
                " verified_name = 'Example Placements'")
    post(a.client, "/pipeline/templates", {})
    for t in graph.made_templates.values():
        t["status"] = "APPROVED"
    run(urls, lambda d: pw.check_templates(d, graph, SECRET.encode()))
    eleven = datetime.now(INDIA).replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=1)

    def send():
        before = len([w for w, _ in graph.sent if w == "template"])
        run(urls, lambda d: pw.send_once(d, graph, SECRET.encode(), BASE, eleven))
        return [d["to"] for w, d in graph.sent if w == "template"][before:]

    def phone(person):
        return admin(urls, "SELECT phone FROM pipeline_people WHERE id = %s", person)[0][0]

    admin(urls, "UPDATE workspaces SET pipeline_rules = '{}' WHERE id = %s", a.ws)

    rid = a.new_run(2)
    p1, _ = a.person(run_id=rid, due=eleven + timedelta(days=30))
    wa1 = a.task(p1, "send_brochure", from_run=rid)
    p2, _ = a.person("interest_followup", "decision_pending", due=eleven + timedelta(days=30))
    wa2 = a.task(p2, "send_brochure")
    a.act(rid, "pause")
    check("paused run: its message waits; one from elsewhere is sent", send() == [phone(p2)]
          and a.todo(wa1)[0] == "open" and a.todo(wa2)[0] == "done", (a.todo(wa1), a.todo(wa2)))
    admin(urls, "UPDATE pipeline_tasks SET status = 'done' WHERE run_id = %s", rid)
    a.client.get(f"/pipeline/live/{rid}")
    check("  a paused run with a message held is not marked completed", admin(
          urls, "SELECT state FROM pipeline_runs WHERE id = %s", rid) == [("paused",)])
    a.act(rid, "resume")
    check("resumed: sent", send() == [phone(p1)] and a.todo(wa1) == ("done", "Sent on WhatsApp"), a.todo(wa1))
    a.park()

    rid = a.new_run()
    p1, _ = a.person(run_id=rid, due=eleven + timedelta(days=30))
    wa1 = a.task(p1, "send_brochure", from_run=rid)
    a.act(rid, "stop")
    check("stopped run: its message is cancelled, not sent", send() == [] and a.todo(wa1)[0] == "cancelled"
          and "Stopped" in a.todo(wa1)[1], a.todo(wa1))
    late = a.task(p1, "ask_resume", from_run=rid)  # the call that was still going ends after Stop
    check("  one planned after the Stop is cancelled too", send() == [] and a.todo(late)
          == ("cancelled", "Not sent: its calling run was stopped"), a.todo(late))
    check("  the message already sent is unchanged", admin(
          urls, "SELECT count(*) FROM pipeline_tasks WHERE workspace_id = %s AND result = 'Sent on WhatsApp'", a.ws)[0][0]
          == 2)
    a.park()

    p1, _ = a.person("resume_chase", "resume_pending", due=eleven + timedelta(days=30))
    wa1 = a.task(p1, "ask_resume")
    p2, _ = a.person("interest_followup", "decision_pending", due=eleven + timedelta(days=30))
    wa2 = a.task(p2, "send_brochure")
    a.rules("resume_chase")
    check("Resume reminder off: the resume request waits, the brochure goes", send() == [phone(p2)]
          and a.todo(wa1)[0] == "open", a.todo(wa1))
    a.rules()
    check("  on again: sent", send() == [phone(p1)])
    a.park()

    p1, t1 = a.person("first_call")
    wa1 = a.task(p1, "send_brochure")
    p2, _ = a.person("first_call", due=eleven + timedelta(days=30))
    wa2 = a.task(p2, "send_brochure")
    admin(urls, "UPDATE pipeline_tasks SET status = 'cancelled' WHERE id = %s", wa1)  # taken out by the team
    p3, _ = a.person("first_call", due=eleven + timedelta(days=30))
    wa3 = a.task(p3, "send_brochure")
    admin(urls, "UPDATE pipeline_people SET no_contact = true WHERE id = %s", p3)
    check("a cancelled message and one to somebody who asked not to be contacted are not sent; others are",
          send() == [phone(p2)] and a.todo(wa3)[0] == "cancelled" and a.todo(wa2)[0] == "done", a.todo(wa3))
    a.park()

    print("\n  a run's call leads to a message: it carries the run")
    rid, person, task, oc = ringing(a, weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11))
    agent = psycopg.connect(urls.agent, autocommit=True)
    agent.execute("SELECT * FROM outbound_answered(%s, 'u-1')", (oc,))
    cid = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                      " started_at, ended_at, duration_s, summary, outcome) VALUES (%s, 'vobiz', 'u-1', 'outbound', %s,"
                      " '+918000000901', now() - interval '80 seconds', now(), 75, 'Asked about training.',"
                      " 'just_asking') RETURNING id", a.ws, phone(person))[0][0]
    admin(urls, "INSERT INTO leads (workspace_id, call_id, caller_number, fields, outcome) VALUES (%s, %s, %s,"
                " '{\"whatsapp_ok\": \"yes\"}', 'just_asking')", a.ws, cid, phone(person))
    agent.execute("SELECT outbound_finished(%s, %s, true, '')", (oc, cid))
    agent.close()
    run(urls, lambda d: pipeline.sort_once(d, datetime.now(INDIA)))
    rows = admin(urls, "SELECT kind, from_run_id FROM pipeline_tasks WHERE person_id = %s AND owner = 'ai'"
                       " AND kind LIKE 'send%%'", person)
    check("the brochure to-do names the run", rows == [("send_brochure", rid)], rows)
    a.park()


def rollback(urls) -> None:
    print("\nrollback (docs/DIALER_SAFETY_ROLLBACK.sql)")
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute((ROOT / "docs" / "DIALER_SAFETY_ROLLBACK.sql").read_text(encoding="utf-8"))
    left = admin(urls, "SELECT proname FROM pg_proc WHERE proname IN ('pipeline_control_lock', 'pipeline_call_hold',"
                       " 'pipeline_message_hold', 'outbound_release_held')")
    bodies = admin(urls, "SELECT proname, prosrc LIKE '%%pipeline_%%_hold%%' OR prosrc LIKE '%%control_lock%%' FROM"
                         " pg_proc WHERE proname IN ('claim_due_callbacks', 'queue_retry_or_give_up',"
                         " 'pipeline_due_messages') ORDER BY 1")
    check("the new functions gone, the old bodies back, and they run", left == []
          and [x for _, x in bodies] == [False, False, False]
          and as_dashboard(urls, CLAIM, datetime.now(timezone.utc), 1) is not None
          and as_dashboard(urls, "SELECT * FROM pipeline_due_messages(now(), 10)") is not None
          and admin(urls, "SELECT count(*) FROM schema_migrations WHERE name = '0088_dialer_safety.sql'") == [(0,)],
          (left, bodies))


def main() -> int:
    with throwaway_database() as urls:
        flow(urls)
        rollback(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
