"""Phase 2d: the Task history page (/tasks) and dashboard/task_view.py, the business-facing view of task_history and worker_status.

Pure: the status rules, the business-language explanations, the filters. Real PostgreSQL and the real app (sign-in, roles, nav, cookies):
the page for an owner, a manager and a viewer; two businesses; every status; filters, paging, empty, loading and unavailable states;
what the page never shows; the platform's own workers; the page with the flags off. Rows are written straight into task_runs, and
worker_state through the real worker_beat() function.
"""
import asyncio
import json
import re
import sys
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import task_history, task_runs, task_view as tv  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.seed import seed  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import sign_in  # noqa: E402
from voice_agent import capabilities  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent


_TOUCHES = re.compile(r"(ALTER\s+TABLE|DROP\s+TABLE|TRUNCATE|CREATE\s+POLICY\s+\w+\s+ON|DROP\s+POLICY\s+(IF\s+EXISTS\s+)?\w+\s+ON|CREATE\s+TRIGGER\s+\w+\s+\w+(\s+\w+)*\s+ON|DROP\s+TRIGGER\s+(IF\s+EXISTS\s+)?\w+\s+ON|GRANT\s[^;]*\sON|REVOKE\s[^;]*\sON)\s+(public\.)?task_runs\b", re.I)


def later_migrations_changing_task_runs(folder) -> list[str]:
    """Migrations after 0086 that change task_runs' structure, policies, triggers or privileges (comments ignored). A later migration that only
    reads or updates its rows inside a function (0087's call deletion anonymises a deleted call's rows, under the owner right 0086 gave it) does not."""
    out = []
    for path in sorted(folder.glob("*.sql")):
        if path.name[:4] > "0086":
            text = "\n".join(line.split("--", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
            if _TOUCHES.search(text):
                out.append(path.name)
    return out
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
IST = ZoneInfo("Asia/Kolkata")
OWNER, MANAGER, VIEWER = "9800011111", "9800022222", "9800033333"
SEQ = iter(range(1, 10_000_000))


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


class A:
    """A finished attempt, as much of one as the status rules read."""

    def __init__(self, status="succeeded", category=None, ago_s=60, cap="worker.dialer", kind="outbound_call", no=1, summary=""):
        self.status, self.error_category, self.finished_at = status, category, NOW - timedelta(seconds=ago_s)
        self.capability_id, self.subject_kind, self.attempt_no, self.summary = cap, kind, no, summary


def loop(state="running", pass_age=30, ok_age=30):
    return tv.Loop(state, pass_age, ok_age)


def pure() -> None:
    print("the status rules (health)")
    ok, bad, unsure = A(), A("failed", "refused"), A("failed", "unclear")
    cases = [
        ("a loop that is running, with nothing to show", loop(), None, "healthy"),
        ("a loop that is running, the latest attempt went through", loop(), [A(), A("failed", "refused", 3600)], "healthy"),
        ("a loop that is running, no attempts yet", loop(), [], "healthy"),
        ("a loop that is failing", loop("failing"), [ok], "failed"),
        ("three attempts in a row that did not go through", loop(), [A("failed", "refused", 10), A("timed_out", "timeout", 20), A("failed", "unclear", 30)], "failed"),
        ("two that did not, then one that did: only the latest counts, so degraded", loop(), [A("failed", "refused", 10), A("failed", "refused", 20), A("succeeded", None, 30)], "degraded"),
        ("the latest attempt did not go through", loop(), [bad], "degraded"),
        ("the latest attempt was not confirmed", loop(), [unsure], "degraded"),
        ("a loop that is stale", loop("stale"), [ok], "stale"),
        ("a loop that is stale beats a failed attempt that is only degraded", loop("stale"), [bad], "stale"),
        ("a failing loop beats stale (it IS failing)", loop("failing"), None, "failed"),
        ("three failures beat a stale loop", loop("stale"), [A("failed", "refused", 1), A("failed", "refused", 2), A("failed", "refused", 3)], "failed"),
        ("a loop that has never reported, nothing against it", loop("unknown", None, None), None, "unknown"),
        ("a loop that has never reported, its attempts went through: not guessed healthy", loop("unknown", None, None), [ok], "unknown"),
        ("a loop that has never reported but the attempt failed: that much is known", loop("unknown", None, None), [bad], "degraded"),
        ("the status could not be read, nothing known", None, None, "unknown"),
        ("the status could not be read, three failures are still three failures", None, [A("failed", "refused", 1), A("failed", "refused", 2), A("failed", "refused", 3)], "failed"),
        ("a failure older than a day no longer counts", loop(), [A("failed", "refused", 90_000)], "healthy"),
        ("old failures do not make a streak", loop(), [A("failed", "refused", 100_000), A("failed", "refused", 110_000), A("failed", "refused", 120_000)], "healthy"),
        ("skipped and stopped attempts say nothing either way", loop(), [A("skipped", "no_recipient", 5), A("cancelled", "internal_error", 6), ok], "healthy"),
        ("two failures are not three", loop(), [A("failed", "refused", 1), A("failed", "refused", 2)], "degraded"),
    ]
    for label, lp, attempts, want in cases:
        got = tv.health(lp, attempts, NOW)
        check(f"{label}: {want}", got.state == want and got.reason, got)
    revoked = [A("failed", "token_revoked", 600, cap="worker.google_calendar", kind="workspace")]
    check("access refused: degraded, until the calendar has been reconnected since", tv.health(loop(), revoked, NOW).state == "degraded"
          and tv.health(loop(), revoked, NOW, reconnected_at=NOW - timedelta(seconds=60)).state == "healthy"
          and tv.health(loop(), revoked, NOW, reconnected_at=NOW - timedelta(seconds=3600)).state == "degraded")
    check("only five states exist, and each has a label", set(tv.STATES) == set(tv.STATE_LABELS) == {"healthy", "degraded", "failed", "stale", "unknown"})
    check("every reason is a plain sentence (no jargon of the platform)", all(not re.search(r"worker|task_runs|worker_state|loop|pass\b|RLS|dedupe", tv.health(lp, at, NOW).reason, re.I) for _, lp, at, _ in cases))

    print("\nthe explanations")
    matrix = []
    for cap, kind in (("worker.dialer", "outbound_call"), ("schedule.callback_at_agreed_time", "outbound_call"), ("worker.low_credit_emails", "credit_alert"),
                      ("worker.google_calendar", "lead"), ("worker.google_calendar", "workspace")):
        for status, category in (("succeeded", None), ("failed", "refused"), ("failed", "unclear"), ("failed", "provider_error"), ("failed", "token_revoked"),
                                 ("failed", "send_failed"), ("failed", "internal_error"), ("failed", "no_recipient"), ("timed_out", "timeout"),
                                 ("skipped", "no_recipient"), ("cancelled", "internal_error")):
            matrix.append((cap, kind, status, category, tv.explain(A(status, category, cap=cap, kind=kind))))
    check("every capability, status and category has an explanation: a headline and a label", all(e.headline and e.label and e.tone in ("good", "warn", "bad", "neutral") for *_, e in matrix), [m[:4] for m in matrix if not m[4].headline])
    leaks = [(m[:4], m[4]) for m in matrix if re.search(r"@|://|[0-9]{7,}|token|secret|password|traceback|exception|Errno|Boom|\bsk-", " ".join([m[4].headline, m[4].detail, m[4].action_label]), re.I)]
    check("no explanation holds an address, a link, a number, a credential or a stack trace", not leaks, leaks[:2])
    unclear = [m for m in matrix if m[3] == "unclear"]
    check("an uncertain outcome is flagged, says 'could not confirm' and never claims it succeeded", unclear and all(m[4].uncertain and "could not confirm" in m[4].headline and m[4].tone == "warn"
          and not re.match(r"(The phone company accepted|Google Calendar has|The mail server accepted)", m[4].headline) for m in unclear), [m[4].headline for m in unclear])
    check("only an 'unclear' outcome is flagged uncertain", all(m[4].uncertain == (m[3] == "unclear") for m in matrix))
    check("a success is good; every failure is not", all((m[4].tone == "good") == (m[2] == "succeeded") for m in matrix if m[2] in ("succeeded", "failed", "timed_out") and m[3] not in ("unclear", "timeout")) and
          all(m[4].tone == "warn" for m in matrix if m[3] in ("unclear", "timeout") and m[0] == "worker.google_calendar"))
    mail = tv.explain(A(cap="worker.low_credit_emails", kind="credit_alert"))
    check("an email the relay accepted says accepted, not delivered", "accepted" in mail.headline.lower() and "not confirmed" in mail.detail.lower(), mail)
    gone = tv.explain(A("failed", "token_revoked", cap="worker.google_calendar", kind="lead"))
    check("a revoked calendar says to reconnect it and links to where", "reconnected" in gone.headline and gone.action_href == "/settings#calendar" and "Reconnect" in gone.action_label, gone)
    last = tv.explain(A("failed", "provider_error", cap="worker.google_calendar", kind="lead", no=3))
    check("the last of three tries says it has stopped trying; the first does not", "stopped trying" in last.detail and "stopped trying" not in tv.explain(A("failed", "provider_error", cap="worker.google_calendar", kind="lead", no=1)).detail)
    check("an unknown combination still gives a plain sentence and no raw text", tv.explain(A("failed", "provider_error", cap="worker.dialer")).headline and tv.explain(A("failed", "wat", cap="worker.dialer")).headline)

    print("\nthe filters")
    f = tv.parse({"service": "calendar", "outcome": "uncertain", "from": "2026-12-01", "to": "2026-12-05", "cursor": "abc"})
    check("good filters are kept", (f.service, f.outcome, f.start, f.end, f.cursor, f.errors) == ("calendar", "uncertain", "2026-12-01", "2026-12-05", "abc", ()))
    for label, raw in (("an unknown service", {"service": "pipeline"}), ("a platform service", {"service": "worker.wallet_checks"}), ("an unknown outcome", {"outcome": "x"}),
                       ("a date that is not a date", {"from": "2026-13-45"}), ("a date in the wrong form", {"to": "05/12/2026"}), ("dates the wrong way round", {"from": "2026-12-09", "to": "2026-12-01"}),
                       ("a script in a filter", {"service": "<script>alert(1)</script>"})):
        g = tv.parse(raw)
        check(f"{label}: dropped, said so, nothing passed on", g.errors and not (g.service or g.outcome or g.start or g.end) or (label.startswith("dates") and not (g.start or g.end) and g.errors), g)
    q = tv.question(tv.parse({"service": "calls", "outcome": "failed", "from": "2026-12-01", "to": "2026-12-05"}), IST)
    check("the question for the read model: the helper's capabilities, failed and timed-out but not uncertain, the business's own days",
          q["capabilities"] == list(tv.BY_KEY["calls"].attempts) and q["statuses"] == ["failed", "timed_out"] and q["uncertain"] is False
          and q["since"] == datetime(2026, 12, 1, tzinfo=IST) and q["until"] == datetime(2026, 12, 6, tzinfo=IST) and q["limit"] == tv.PAGE_SIZE, q)
    check("outcomes: went through, did not go through, not confirmed, skipped", tv.question(tv.parse({"outcome": "succeeded"}), IST)["statuses"] == ["succeeded"]
          and tv.question(tv.parse({"outcome": "uncertain"}), IST)["uncertain"] is True and tv.question(tv.parse({"outcome": "skipped"}), IST)["statuses"] == ["skipped", "cancelled"])
    check("links keep the filters, drop an empty one, and change only what is asked", f.query(cursor="") == "?service=calendar&outcome=uncertain&from=2026-12-01&to=2026-12-05"
          and tv.Filters().query() == "" and "cursor=zz" in f.query(cursor="zz"))

    print("\nwhich helpers a business may be shown")
    sql = "".join((ROOT / "dashboard" / "migrations" / f).read_text(encoding="utf-8") for f in ("0083_worker_state.sql",))
    relevant = set(re.findall(r"\('(worker\.[a-z_]+)', EXISTS", sql))
    check("every helper shown is one worker_status() can return for a workspace, and every one it returns is named", {s.worker_id for s in tv.SERVICES} == relevant, (relevant ^ {s.worker_id for s in tv.SERVICES}))
    platform = {"worker.wallets", "worker.wallet_checks", "worker.loss_guard", "worker.retention", "worker.recordings_retention", "worker.routing", "worker.number_watch",
                "worker.agent_routing", "worker.agent_number_rent", "worker.agent_retention", "worker.agent_call_records", "worker.agent_runtime_report", "worker.agent_serving_note"}
    check("none of the platform's own workers is in the list", not ({s.worker_id for s in tv.SERVICES} & platform) and all(s.worker_id in capabilities.REGISTRY for s in tv.SERVICES))
    check("the capabilities listed for attempts are exactly the hooked ones", {c for s in tv.SERVICES for c in s.attempts} == set(task_runs.HOOKED))
    check("each helper has a plain name, a sentence and a unique key", len({s.key for s in tv.SERVICES}) == len(tv.SERVICES) and all(s.name and s.blurb for s in tv.SERVICES))
    check("only those who may connect the calendar or see the credits can open the page", tv.CAN_VIEW == ("owner", "manager"))


def settings_for(url, runs="1", observe="1"):
    return load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": "s" * 40, "OTP_SENDER": "dev", "TASK_RUNS": runs, "TASK_OBSERVE": observe})


def put(urls, ws, cap, kind, status="succeeded", category=None, *, at, subject=None, attempt=1, due=None, summary="done", ms=300):
    if status == "succeeded":
        category = None
    detail = None if status == "succeeded" else "Boom"
    with psycopg.connect(urls.admin, autocommit=True) as c:
        return c.execute(
            "INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, scheduled_for, started_at, finished_at, duration_ms, status,"
            " error_category, result_summary, error_detail, dedupe_key) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (ws, cap, kind, subject or uuid.uuid4(), attempt, due, at - timedelta(milliseconds=ms), at, ms, status, category, summary, detail, f"k:{next(SEQ)}")).fetchone()[0]


def beat(urls, worker, state="running", every=60):
    """worker_state through the real worker_beat(): what each state looks like to worker_status()."""
    row = {"worker": worker, "step": "", "every_s": every, "pass_age_s": 10, "ok_age_s": 10, "d_passes": 5}
    if state == "stale":
        row.update(pass_age_s=100_000, ok_age_s=100_000)
    if state == "failing":
        row.update(ok_age_s=100_000, fail_age_s=5, consecutive_failures=4, d_failures=4, error_class="Boom")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM worker_state WHERE worker_id = %s", (worker,))        # times only move forward: start this worker afresh
    with psycopg.connect(urls.dashboard, autocommit=True) as c:
        c.execute("SELECT worker_beat(%s::jsonb)", (json.dumps([row]),))


def reset(urls):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM task_runs")
        c.execute("DELETE FROM worker_state")


def main() -> None:
    pure()
    with throwaway_database() as urls:
        ws = seed(urls.admin, owner_phone=f"+91{OWNER}")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            other = c.execute("INSERT INTO workspaces (name) VALUES ('Other Co') RETURNING id").fetchone()[0]
            for phone, role in ((MANAGER, "manager"), (VIEWER, "viewer")):
                user = c.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (f"+91{phone}",)).fetchone()[0]
                c.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", (ws, user, role))
            c.execute("INSERT INTO callout_settings (workspace_id) VALUES (%s)", (ws,))      # the dialler matters to this business
            c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at)"
                      " VALUES (%s, 'x', 'cal', 'x', now() - interval '30 days')", (ws,))   # and so does its calendar
        sender = FakeSender()

        def app(runs="1", observe="1"):
            return create_app(settings_for(urls.dashboard, runs, observe), sender=sender, watch_numbers=False, watch_wallets=False, watch_releases=False,
                              watch_dialer=False, watch_whatsapp=False, watch_pipeline=False, watch_losses=False, watch_notices=False, sync_calendars=False)

        def login(client, phone):
            sign_in(client, sender, phone)
            return dict(client.cookies)

        now = datetime.now(timezone.utc)
        with TestClient(app(), follow_redirects=False) as owner, TestClient(app(), follow_redirects=False) as manager, TestClient(app(), follow_redirects=False) as viewer, \
                TestClient(app(), follow_redirects=False) as nobody:
            owner_session = login(owner, OWNER)
            login(manager, MANAGER), login(viewer, VIEWER)

            print("\nwho can open it, and the menu")
            r = owner.get("/tasks")
            check("the owner opens it, and the menu has the link, in Workspace", r.status_code == 200 and 'href="/tasks"' in r.text and "Task history" in r.text)
            check("a manager opens it too", manager.get("/tasks").status_code == 200 and 'href="/tasks"' in manager.get("/").text)
            v = viewer.get("/tasks")
            check("a viewer is refused, told who can, and the menu shows no link", v.status_code == 403 and "owners and managers" in v.text and 'href="/tasks"' not in v.text and 'href="/tasks"' not in viewer.get("/").text)
            check("nobody signed in is sent to log in", nobody.get("/tasks").status_code == 303 and nobody.get("/tasks").headers["location"] == "/login")
            check("the page does not change when the other pages are visited: the menu keeps its other links", all(x in owner.get("/").text for x in ('href="/leads"', 'href="/settings"', 'href="/activity"')))

            print("\nempty states")
            reset(urls)
            r = owner.get("/tasks")
            check("nothing yet: the history says so, kindly", "Nothing has run yet" in r.text and "How things are running" in r.text)
            check("the helpers that matter to this business are listed even with nothing recorded (their own state is not guessed)", "Calls we place for you" in r.text and "Unknown" in r.text and "Google Calendar" in r.text)
            check("no platform helper appears", not re.search(r"wallet|retention|routing|loss guard", r.text, re.I))

            print("\nthe overview, from real attempts and real worker_state")
            reset(urls)
            for w in ("worker.dialer", "worker.low_credit_emails", "worker.google_calendar"):
                beat(urls, w)
            put(urls, ws, "worker.dialer", "outbound_call", at=now - timedelta(minutes=5))
            put(urls, ws, "worker.low_credit_emails", "credit_alert", "failed", "unclear", at=now - timedelta(minutes=9))
            for i in range(3):
                put(urls, ws, "worker.google_calendar", "lead", "failed", "provider_error", at=now - timedelta(minutes=20 + i), attempt=i + 1)
            put(urls, other, "worker.dialer", "outbound_call", "failed", "refused", at=now - timedelta(minutes=1))
            r = owner.get("/tasks")
            rows = re.findall(r'<tr>\s*<th scope="row" class="tk-name"><span class="tk-svc">([^<]+)</span>.*?tk-chip tk-(\w+)">(\w+)</span>', r.text, re.S)
            by = {name: (cls, label) for name, cls, label in rows}
            check("calls: healthy (the loop runs and the latest attempt went through)", by.get("Calls we place for you") == ("healthy", "Healthy"), by)
            check("email: degraded (the latest attempt could not be confirmed)", by.get("Low-credit emails") == ("degraded", "Degraded"), by)
            check("calendar: failed (three attempts in a row did not go through)", by.get("Google Calendar") == ("failed", "Failed"), by)
            check("the other business's refused call is nowhere in this one's status", "The phone company refused" not in r.text)
            beat(urls, "worker.low_credit_emails", "stale")
            r = owner.get("/tasks")
            check("a loop that stopped reporting: stale", "tk-stale" in r.text and "Stale" in r.text)
            beat(urls, "worker.dialer", "failing")
            r = owner.get("/tasks")
            by = {n: c for n, c in re.findall(r'<span class="tk-svc">([^<]+)</span>.*?tk-chip tk-(\w+)">', r.text, re.S)}
            check("a loop whose runs keep failing: failed, even though its last attempt went through", by.get("Calls we place for you") == "failed", by)

            print("\nthe history")
            reset(urls)
            subject = uuid.uuid4()
            put(urls, ws, "worker.google_calendar", "lead", "failed", "unclear", at=now - timedelta(minutes=3), subject=subject, attempt=1, summary="PLANTEDSUMMARY from the recorder")
            put(urls, ws, "worker.google_calendar", "lead", at=now - timedelta(minutes=1), subject=subject, attempt=2)
            put(urls, ws, "worker.low_credit_emails", "credit_alert", at=now - timedelta(hours=2))
            put(urls, ws, "worker.dialer", "outbound_call", "failed", "refused", at=now - timedelta(hours=5), due=now - timedelta(hours=5, minutes=30))
            put(urls, ws, "worker.google_calendar", "workspace", "failed", "token_revoked", at=now - timedelta(days=2))
            put(urls, other, "worker.dialer", "outbound_call", "failed", "refused", at=now - timedelta(minutes=2), subject=uuid.UUID(int=77))
            r = owner.get("/tasks")
            text = r.text.split('id="tk-history"')[1]
            check("each attempt in the business's words, newest first", text.index("Google Calendar has the appointment") < text.index("We could not confirm whether the appointment was added")
                  < text.index("The mail server accepted your low-credit email") < text.index("The phone company refused to place the call"))
            check("an uncertain outcome is marked Not confirmed and not shown as done", "Not confirmed" in text and text.count("We could not confirm whether the appointment") == 1)
            check("a second try says which try it was; the call says how late", "Try 2" in text and "30 min after it was due" in text)
            check("a revoked calendar says to reconnect it, with the link", "needs to be reconnected" in text and 'href="/settings#calendar"' in text)
            check("the table's own sentences and the internal details are never printed", not any(x in text for x in ("PLANTEDSUMMARY", "Boom", "k:", str(subject), str(ws), str(other), "dedupe", "worker.google_calendar", "task_runs")))
            check("the other business's attempt is not here (this business's own refused call is the one)", text.count("The phone company refused to place the call") == 1 and "Try 2" in text)
            check("an address in the browser's query that names a workspace changes nothing", owner.get(f"/tasks?workspace={other}&workspace_id={other}&ws={other}").text.split('id="tk-history"')[1].count("The phone company refused to place the call") == 1)

            print("\nfilters")
            only = lambda q: owner.get("/tasks" + q).text.split('id="tk-history"')[1]  # noqa: E731  (the history part: the overview above has its own sentences)
            t = only("?service=email")
            check("by helper: email only", "low-credit email" in t and "appointment" not in t and "phone company" not in t)
            t = only("?outcome=uncertain")
            check("by outcome: not confirmed only", "could not confirm whether the appointment" in t and "Google Calendar has the appointment" not in t and "mail server accepted" not in t)
            t = only("?outcome=failed")
            check("by outcome: did not go through (not the uncertain one)", "phone company refused" in t and "needs to be reconnected" in t and "could not confirm" not in t)
            t = only("?outcome=succeeded")
            check("by outcome: went through", "has the appointment" in t and "mail server accepted" in t and "refused" not in t)
            day = (now.astimezone(IST) - timedelta(days=2)).date().isoformat()
            t = only(f"?from={day}&to={day}")
            check("by date range (the business's own days): the day two days ago holds only the revoked calendar", "needs to be reconnected" in t and "phone company" not in t)
            check("combined filters, and the form keeps what was chosen", 'value="%s"' % day in only(f"?service=calendar&outcome=failed&from={day}") and "selected" in only("?service=calendar&outcome=failed"))
            t = only("?service=email&outcome=failed")
            check("no match: a calm empty state with a way back", "Nothing matches" in t and "Clear the filters" in t)
            t = only("?service=nonsense&outcome=what&from=zzz")
            check("bad filters: the page still opens, says what was ignored, shows everything", "was ignored" in t and "Nothing matches" not in t and t.count("<tr>") > 4)
            check("a link to clear the filters appears only when there are some", "Clear filters" in only("?service=email") and "Clear filters" not in only(""))

            print("\npages")
            reset(urls)
            ids = [put(urls, ws, "worker.dialer", "outbound_call", at=now - timedelta(minutes=10 + i), summary=f"n{i}") for i in range(60)]
            first = owner.get("/tasks")
            next_link = re.search(r'href="(/tasks\?cursor=[^"#]+)#tk-history"[^>]*rel="next"', first.text)
            rows1 = first.text.split('id="tk-history"')[1].count('<td class="cell-when">')
            check("a full page of 25, with an Older link and no way back yet", rows1 == tv.PAGE_SIZE and next_link and "Back to the newest" not in first.text, rows1)
            second = owner.get(next_link.group(1).replace("&amp;", "&"))
            rows2 = second.text.split('id="tk-history"')[1].count('<td class="cell-when">')
            nxt2 = re.search(r'href="(/tasks\?cursor=[^"#]+)#tk-history"[^>]*rel="next"', second.text)
            third = owner.get(nxt2.group(1).replace("&amp;", "&"))
            rows3 = third.text.split('id="tk-history"')[1].count('<td class="cell-when">')
            check("page two and the last page (10 left, no Older link), each with a way back to the newest", rows2 == 25 and rows3 == 10 and "Back to the newest" in second.text and "Back to the newest" in third.text
                  and 'rel="next"' not in third.text and rows1 + rows2 + rows3 == 60)
            check("the cursor does not carry the filters away: filtering from page two starts again at the newest", "cursor=" not in owner.get("/tasks?service=calls").text.split("tk-pager")[0].split("action=\"/tasks\"")[0])
            bad = owner.get("/tasks?cursor=not-a-cursor")
            check("a cursor that is not ours: a calm message and a link back, no error page", bad.status_code == 200 and "no longer available" in bad.text and "Go back to the newest" in bad.text)
            with psycopg.connect(urls.admin, autocommit=True) as c:
                theirs = c.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, started_at, finished_at, duration_ms, status, dedupe_key)"
                                   " SELECT %s, 'worker.dialer', 'outbound_call', gen_random_uuid(), 1, now(), now(), 10, 'succeeded', 'o:' || g FROM generate_series(1, 30) g RETURNING id", (other,)).fetchall()
            their_cursor = task_history.encode_cursor(now + timedelta(days=1), uuid.uuid4())
            lent = owner.get(f"/tasks?cursor={their_cursor}")
            check("a cursor made from another business's rows shows only this business's", lent.status_code == 200 and lent.text.split('id="tk-history"')[1].count('<td class="cell-when">') == 25)
            del theirs

            print("\nloading, and the database unavailable")
            check("the page has a loading line and the script that shows it", 'class="tk-loading"' in first.text and "data-loading-form" in first.text and "data-loads" in first.text
                  and "data-loading-scope" in (ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8"))
            locker = psycopg.connect(urls.admin, autocommit=False)
            locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
            began = time.perf_counter()
            r = owner.get("/tasks")
            took = time.perf_counter() - began
            locker.rollback()
            locker.close()
            check("the table locked: the page still opens (200) within a few seconds, and says the history can't be read, on our side, with a way to try again",
                  r.status_code == 200 and "can't be read right now" in r.text and "Try again" in r.text and "How things are running" in r.text and took < 8, (r.status_code, took))
            with psycopg.connect(urls.admin, autocommit=True) as c:
                c.execute("ALTER FUNCTION worker_status() RENAME TO worker_status_gone")
            try:
                r = owner.get("/tasks")
                check("the live status unreadable: the page opens, says so, and shows no helper as healthy, never a guess",
                      r.status_code == 200 and "could not read how the helpers are doing" in r.text and "tk-chip tk-healthy" not in r.text, r.status_code)
            finally:
                with psycopg.connect(urls.admin, autocommit=True) as c:
                    c.execute("ALTER FUNCTION worker_status_gone() RENAME TO worker_status")
            check("and everything is back once it is", "can't be read" not in owner.get("/tasks").text)

        print("\nthe flags")
        with TestClient(app("0", "0"), follow_redirects=False) as off:
            off.cookies.update(owner_session)
            check("both off: no page (404) and no link in the menu: the dashboard is as it was", off.get("/tasks").status_code == 404 and 'href="/tasks"' not in off.get("/").text)
        with TestClient(app("0", "1"), follow_redirects=False) as live_only:
            live_only.cookies.update(owner_session)
            reset(urls)
            beat(urls, "worker.dialer")
            r = live_only.get("/tasks")
            check("only the live status on: the page shows how things are running and says the history is not being kept yet", r.status_code == 200 and "is not being kept yet" in r.text
                  and "Calls we place for you" in r.text and "Healthy" in r.text)
        with TestClient(app("1", "0"), follow_redirects=False) as history_only:
            history_only.cookies.update(owner_session)
            reset(urls)
            put(urls, ws, "worker.dialer", "outbound_call", at=datetime.now(timezone.utc) - timedelta(minutes=2))
            r = history_only.get("/tasks")
            check("only the history on: the attempts are listed, the status says Unknown (nothing is watching the helper), and it says why", "The phone company accepted the call" in r.text
                  and "Unknown" in r.text and "not switched on yet" in r.text and "tk-chip tk-healthy" not in r.text)

        print("\nwhat it costs (measured here)")

        async def cost():
            db = Database(urls.dashboard)
            await db.open()
            try:
                reset(urls)
                with psycopg.connect(urls.admin, autocommit=True) as c:
                    c.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, started_at, finished_at, duration_ms, status, dedupe_key)"
                              " SELECT %s, (ARRAY['worker.dialer','worker.low_credit_emails','worker.google_calendar'])[1 + g %% 3], 'lead', gen_random_uuid(), 1,"
                              " now() - (g || ' minutes')::interval, now() - (g || ' minutes')::interval, 10, 'succeeded', 'b:' || g FROM generate_series(1, 6000) g", (ws,))
                    c.execute("ANALYZE task_runs")
                for w in ("worker.dialer", "worker.low_credit_emails", "worker.google_calendar"):
                    beat(urls, w)
                settings = settings_for(urls.dashboard)
                times = []
                for _ in range(15):
                    began = time.perf_counter()
                    over = await tv.overview(db, ws, settings)
                    times.append((time.perf_counter() - began) * 1000)
                page = []
                for _ in range(15):
                    began = time.perf_counter()
                    await tv.history(db, ws, tv.parse({}), IST)
                    page.append((time.perf_counter() - began) * 1000)
                return sorted(times)[7], sorted(page)[7], len(over.rows)
            finally:
                await db.close()
        overview_ms, history_ms, nrows = asyncio.run(cost())
        with TestClient(app(), follow_redirects=False) as owner:
            owner.cookies.update(owner_session)
            samples = []
            for _ in range(10):
                began = time.perf_counter()
                owner.get("/tasks")
                samples.append((time.perf_counter() - began) * 1000)
            full_ms = sorted(samples)[5]
        print(f"    with 6,000 attempts: the overview ({nrows} helpers) {overview_ms:.1f} ms, a page of history {history_ms:.1f} ms, the whole page {full_ms:.0f} ms (median)")
        check("the overview, the history and the whole page take milliseconds", overview_ms < 150 and history_ms < 100 and full_ms < 800 and nrows >= 3, (overview_ms, history_ms, full_ms, nrows))

    print("\nthe code, the docs and deploy.sh")
    source = (ROOT / "dashboard" / "task_view.py").read_text(encoding="utf-8")
    check("the view only reads: no INSERT, UPDATE, DELETE, TRUNCATE, DROP, ALTER or CREATE", not any(w in source.upper().replace("SET LOCAL", "") for w in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE", "DROP ", "ALTER ", "CREATE TABLE")))
    check("the attempts come from the one read model: no SQL on task_runs in the view", "FROM task_runs" not in source and "task_history.history" in source)
    check("no later migration changes task_runs (its table, policies, triggers or privileges): the call-deletion migrations only anonymise rows inside a function", later_migrations_changing_task_runs(ROOT / "dashboard" / "migrations") == [], later_migrations_changing_task_runs(ROOT / "dashboard" / "migrations"))
    web = (ROOT / "dashboard" / "web.py").read_text(encoding="utf-8")
    check("the route takes the workspace from the session alone", "task_view.overview(db, session.workspace_id, settings)" in web and "request.query_params" in web.split("async def tasks_page")[1].split("@app.get")[0]
          and "workspace_id" not in web.split("async def tasks_page")[1].split("@app.get")[0].replace("session.workspace_id", ""))
    docs = (ROOT / "docs" / "TASK_RUNS.md").read_text(encoding="utf-8")
    for needle in ("## The Task history page (Phase 2d)", "dashboard/task_view.py", "/tasks", "Healthy", "Stale", "Unknown", "owner or a manager"):
        check(f"docs/TASK_RUNS.md says: {needle}", needle in docs, needle)
    deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    listed = deploy.split("LOCAL_TESTS=(", 1)[1].split(")", 1)[0].split()
    check("deploy.sh runs this test", "test_task_view" in listed)
    css = (ROOT / "dashboard" / "static" / "app.css").read_text(encoding="utf-8")
    check("the page's styles are in the stylesheet (and the dark theme was regenerated: test_deploy_files checks it)", all(c in css for c in (".tk-chip", ".tk-healthy", ".tk-failed", ".tk-filters", ".tk-loading")))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
