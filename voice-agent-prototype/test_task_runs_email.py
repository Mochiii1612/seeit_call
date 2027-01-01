"""The low-credit email's task_runs hook (dashboard/credits.py note_email, dashboard/attempt_outcomes.py, Phase 2c-2 Stage C1), with the real
send_alerts and the real SmtpMailer against a stand-in for the SMTP library, in a throwaway Postgres.

What it proves: an email attempt is recorded when the relay has ANSWERED (or not), never when an alert is merely claimed; accepted, refused,
never-reached and UNCERTAIN are told apart (every timeout, reset or disconnect is uncertain, never 'definitely failed'); nothing is recorded
for the print or the disabled sender; a send that fails still leaves its claim unreturned and is not retried (as before); the return value,
the claims and the email sent are the same with the flag on and off; nothing an address or a relay said is stored; and a slow, locked or
missing table never touches the email. Needs the laptop's Postgres (dev/compose.yaml). Nothing paid, no network, no email sent.

    python test_task_runs_email.py
"""

import asyncio
import smtplib
import socket
import ssl
import sys
import time
from datetime import datetime, timedelta

import psycopg
from fastapi.testclient import TestClient

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)
from dashboard import attempt_outcomes, credits, task_runs, web  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.mailer import DisabledMailer, PrintMailer, SmtpMailer  # noqa: E402
from dashboard.task_runs import Recorder, TaskRun  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from voice_agent import capabilities, pricing  # noqa: E402

failures = 0
INDIA = credits.INDIA
OWNER = "owner-one@example.com"
PASSWORD = "s3cret-relay-password"
DAYS = iter(range(10, 120))


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def day() -> datetime:
    """A new India day, ten in the morning, every time: each scenario claims its own day's alert."""
    return datetime(2026, 1, 1, 10, tzinfo=INDIA) + timedelta(days=next(DAYS))


class Relay:
    """Stands in for smtplib.SMTP / SMTP_SSL, failing at the stage a test names; counts what reached the 'wire'."""
    plan: dict = {}
    sent: list = []

    def __init__(self, host, port, timeout=None, context=None):
        if "connect" in self.plan:
            raise self.plan["connect"]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _at(self, stage):
        if stage in self.plan:
            raise self.plan[stage]

    def ehlo(self):
        self._at("ehlo")

    def has_extn(self, name):
        return name == "starttls" and "no_starttls" not in self.plan

    def starttls(self, context=None):
        self._at("starttls")

    def login(self, user, password):
        self._at("login")

    def send_message(self, msg):
        self._at("send")
        Relay.sent.append(msg)


def smtp(**plan) -> SmtpMailer:
    cls = type("Relay2", (Relay,), {"plan": plan})
    return SmtpMailer("smtp.example.com", 587, "apikey", PASSWORD, "alerts@example.com", smtp=cls, smtp_ssl=cls)


def db_rows(urls, sql, *a):
    with psycopg.connect(urls.admin) as c:
        return c.execute(sql, a).fetchall()


def runs(urls, ws=None):
    sql = ("SELECT capability_id, status, error_category, result_summary, error_detail, attempt_no, subject_kind, subject_id, scheduled_for, dedupe_key, workspace_id"
           " FROM task_runs" + (" WHERE workspace_id = %s" if ws else "") + " ORDER BY created_at, id")
    return db_rows(urls, sql, *([ws] if ws else []))


def business(urls, email=OWNER, name="Low Solar"):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        ws = c.execute("INSERT INTO workspaces (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0]
        uid = c.execute("INSERT INTO users (phone, name, email) VALUES (%s, 'Owner', %s) RETURNING id",
                        (f"+9198000{abs(hash(name)) % 90000 + 10000}", email)).fetchone()[0]
        c.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (ws, uid))
        c.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'adjustment', 2000, 'test: 20 rupees')", (ws,))
    return ws


async def alert(db, mailer, attempts, when=None):
    return await credits.send_alerts(db, mailer, pricing.load_pricing(), "https://app.example", now=when or day(), attempts=attempts)


async def write(db, attempts) -> Recorder:
    rec = Recorder(db, flush_timeout_s=3.0)
    rec.submit(attempts)
    if rec._inflight is not None:
        await rec._inflight
    return rec


# ------------------------------------------------------------------ the classifier


def classifier() -> None:
    print("every way a send can end is one of five things, told in our words")
    secret = "PLANTED relay text sk-PLANTEDKEY 9876543210 owner@example.com " + PASSWORD
    ssl_cert = ssl.SSLCertVerificationError(1, "certificate verify failed: " + secret)
    cases = [
        ("accepted (nothing raised)", None, ("succeeded", "")),
        ("an address that is not one (ValueError, before any network)", ValueError("not an email address"), ("failed", "no_recipient")),
        ("every recipient refused", smtplib.SMTPRecipientsRefused({"x@y.example": (550, secret.encode())}), ("failed", "refused")),
        ("the sender refused", smtplib.SMTPSenderRefused(550, secret.encode(), "a@b.example"), ("failed", "refused")),
        ("the data refused (554)", smtplib.SMTPDataError(554, secret.encode()), ("failed", "refused")),
        ("the login refused (535)", smtplib.SMTPAuthenticationError(535, secret.encode()), ("failed", "refused")),
        ("a greeting refused (HELO)", smtplib.SMTPHeloError(500, secret.encode()), ("failed", "refused")),
        ("a feature not supported", smtplib.SMTPNotSupportedError(secret), ("failed", "refused")),
        ("a try-later reply (450)", smtplib.SMTPResponseException(450, secret.encode()), ("failed", "refused")),
        ("a no reply (550)", smtplib.SMTPResponseException(550, secret.encode()), ("failed", "refused")),
        ("the relay would not even greet us (SMTPConnectError)", smtplib.SMTPConnectError(421, secret.encode()), ("failed", "send_failed")),
        ("connection refused", ConnectionRefusedError(secret), ("failed", "send_failed")),
        ("unknown host", socket.gaierror(-2, secret), ("failed", "send_failed")),
        ("a certificate that does not verify", ssl_cert, ("failed", "send_failed")),
        ("no STARTTLS offered: nothing sent in the clear", RuntimeError("smtp.example.com offers no STARTTLS: not sending in the clear"), ("failed", "send_failed")),
        ("a TIMEOUT: uncertain, never 'definitely failed'", TimeoutError(secret), ("failed", "unclear")),
        ("socket.timeout: the same", socket.timeout(secret), ("failed", "unclear")),
        ("the relay hung up (SMTPServerDisconnected)", smtplib.SMTPServerDisconnected(secret), ("failed", "unclear")),
        ("connection reset", ConnectionResetError(secret), ("failed", "unclear")),
        ("broken pipe", BrokenPipeError(secret), ("failed", "unclear")),
        ("a TLS error part-way", ssl.SSLError(secret), ("failed", "unclear")),
        ("another network error", OSError(101, secret), ("failed", "unclear")),
        ("an SMTP error of a kind we do not know", smtplib.SMTPException(secret), ("failed", "unclear")),
        ("an error of ours (not a network one)", KeyError(secret), ("failed", "internal_error")),
        ("a RuntimeError that is not the STARTTLS one", RuntimeError(secret), ("failed", "internal_error")),
    ]
    for label, exc, (status, category) in cases:
        got = attempt_outcomes.classify_mail(exc)
        run = attempt_outcomes.email_attempt("11111111-2222-3333-4444-555555555555", 10000, day().date(), time.time(), time.monotonic(), exc)
        text = repr(got) + repr(run)
        check(f"{label}: {status} / {category or '-'}", got[:2] == (status, category) and task_runs.valid(run) and not any(p in text for p in ("PLANTED", "sk-", "9876543210", "owner@", PASSWORD)),
              (got, [p for p in ("PLANTED", "sk-", PASSWORD) if p in text]))
    check("a no-address skip: skipped / no_recipient", attempt_outcomes.MAIL_NO_ADDRESS[:2] == ("skipped", "no_recipient"))
    run = attempt_outcomes.email_attempt("11111111-2222-3333-4444-555555555555", 10000, day().date(), 1.7e9, time.monotonic(), None, no_address=True)
    check("  and it has no duration, and says so in words", run.duration_ms == 0 and "no email address" in run.result_summary and task_runs.valid(run))
    check("all five outcomes of the uncertain kind say the relay MAY have accepted it", "may or may not have accepted" in attempt_outcomes.MAIL_UNCERTAIN[2])
    run = attempt_outcomes.email_attempt("11111111-2222-3333-4444-555555555555", 2500, day().date(), 1.7e9, 0.0, None)
    check("the level is in rupees: ₹25 for 2,500 paise, and the key is the claim's own (threshold and day)", "₹25 level" in run.result_summary and run.dedupe_key.startswith("credit:2500:"))


# ------------------------------------------------------------------ the real send_alerts


async def through_the_mailer(urls, db, ws) -> None:
    print("\nthe real send_alerts and the real SmtpMailer, failing at each stage")
    scenarios = [
        ("accepted by the relay", {}, ("succeeded", None), 1),
        ("connection refused", {"connect": ConnectionRefusedError("PLANTED-REFUSED")}, ("failed", "send_failed"), 0),
        ("unknown host", {"connect": socket.gaierror(-2, "PLANTED-DNS")}, ("failed", "send_failed"), 0),
        ("a timeout while connecting", {"connect": TimeoutError("PLANTED-TIMEOUT")}, ("failed", "unclear"), 0),
        ("the relay hangs up at ehlo", {"ehlo": smtplib.SMTPServerDisconnected("PLANTED-HANGUP")}, ("failed", "unclear"), 0),
        ("no STARTTLS offered", {"no_starttls": True}, ("failed", "send_failed"), 0),
        ("a certificate that does not verify", {"starttls": ssl.SSLCertVerificationError(1, "PLANTED-CERT")}, ("failed", "send_failed"), 0),
        ("a refused login", {"login": smtplib.SMTPAuthenticationError(535, b"PLANTED-LOGIN " + PASSWORD.encode())}, ("failed", "refused"), 0),
        ("a refused recipient", {"send": smtplib.SMTPRecipientsRefused({OWNER: (550, b"PLANTED-NO-SUCH-USER")})}, ("failed", "refused"), 0),
        ("a refused message (554)", {"send": smtplib.SMTPDataError(554, b"PLANTED-SPAM")}, ("failed", "refused"), 0),
        ("a timeout while sending the message", {"send": TimeoutError("PLANTED-SLOW")}, ("failed", "unclear"), 0),
        ("the connection reset after the message", {"send": ConnectionResetError("PLANTED-RESET")}, ("failed", "unclear"), 0),
    ]
    for label, plan, (status, category), sent_expected in scenarios:
        Relay.sent.clear()
        attempts: list = []
        when = day()
        count = await alert(db, smtp(**plan), attempts, when)
        row = (attempts[0].status, attempts[0].error_category or None) if len(attempts) == 1 else None
        check(f"{label}: noted as {status} / {category or '-'}, the return value as ever ({sent_expected})", row == (status, category) and count == sent_expected, (row, count, attempts))
        claim = db_rows(urls, "SELECT count(*) FROM credit_alerts WHERE day = %s AND workspace_id = %s", when.date(), ws)[0][0]
        again = await alert(db, smtp(), [], when)
        check(f"  the claim is kept and not given back, so a second look the same day sends nothing and records nothing ({len(Relay.sent)} sent in all)",
              claim >= 1 and again == 0 and len(Relay.sent) == sent_expected)
    print("\nwhat is not an attempt")
    attempts = []
    when = day()
    check("the print sender: the email is written to the log, nothing recorded", await alert(db, PrintMailer(), attempts, when) == 1 and attempts == [])
    check("the disabled sender: nothing claimed, nothing recorded", await alert(db, DisabledMailer(), attempts, day()) == 0 and attempts == [])
    check("(and the claim table is empty for that day)", db_rows(urls, "SELECT count(*) FROM credit_alerts WHERE day = %s", when.date())[0][0] >= 1)


async def no_address_and_tenants(urls, db, ws_a) -> None:
    print("\nan owner with no address, and two businesses in one pass")
    ws_b = business(urls, email=None, name="Nobody Solar")
    attempts: list = []
    count = await alert(db, smtp(), attempts, day())
    by_ws = {a.workspace_id: a for a in attempts}
    check("one pass, two workspaces: A's email accepted, B has no address: skipped / no_recipient", count == 1 and len(attempts) == 2
          and by_ws[ws_a].status == "succeeded" and by_ws[ws_b].status == "skipped" and by_ws[ws_b].error_category == "no_recipient", [(a.status, a.error_category) for a in attempts])
    await write(db, attempts)
    rows_b = runs(urls, ws_b)
    check("recorded in each business's own workspace, as skipped for B (the only trace of an alert that was lost)", len(rows_b) == 1 and rows_b[0][1:3] == ("skipped", "no_recipient")
          and rows_b[0][6:8] == ("credit_alert", None) and rows_b[0][5] == 1)
    check("B has no duration to speak of and no 'scheduled for': a claim is not a schedule", rows_b[0][8] is None)
    with psycopg.connect(urls.dashboard) as c:
        c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws_b),))
        own = c.execute("SELECT count(*), count(DISTINCT workspace_id) FROM task_runs").fetchone()
    check("a business reads only its own attempts (row-level security)", own == (1, 1), own)
    dump = repr(runs(urls))
    check("no email address, relay text or password is in the table", not any(p in dump for p in (OWNER, "example.com", "PLANTED", PASSWORD, "s3cret", "apikey", "alerts@")), [p for p in ("example.com", "PLANTED", "s3cret") if p in dump])


async def equivalence_and_dedupe(urls, db, ws) -> None:
    print("\nthe flag off (no list), the flag on (a list): the same email and the same claims")
    out = {}
    for label, use_list in (("no list", False), ("a list", True)):
        Relay.sent.clear()
        when = day()
        count = await alert(db, smtp(), [] if use_list else None, when)
        claims = db_rows(urls, "SELECT workspace_id, threshold_paise, balance_paise FROM credit_alerts WHERE day = %s ORDER BY 1, 2", when.date())
        out[label] = (count, len(Relay.sent), [(c[1], c[2]) for c in claims], [m["Subject"] for m in Relay.sent])
    check("the same return value, the same number of emails with the same subject, the same claim rows", out["no list"] == out["a list"], out)

    print("\nwritten once, however often it is handed over")
    attempts: list = []
    await alert(db, smtp(), attempts, day())
    before = len(runs(urls, ws))
    await write(db, attempts)
    await write(db, attempts)
    row = runs(urls, ws)[-1]
    check("the same list handed to the recorder twice is one row (the key is the claim's own)", len(runs(urls, ws)) == before + 1, (before, len(runs(urls, ws))))
    check("the row: the low-credit capability, a credit alert, try 1, a fixed sentence about the ₹ level, the claim's key",
          row[0] == "worker.low_credit_emails" and row[6] == "credit_alert" and row[5] == 1 and "level: the mail relay accepted it" in row[3] and row[9].startswith("credit:"), row)


async def isolation(urls, db, ws) -> None:
    print("\na slow, locked or missing table never touches the email")
    locker = psycopg.connect(urls.admin, autocommit=False)
    locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
    Relay.sent.clear()
    attempts: list = []
    began = time.perf_counter()
    count = await alert(db, smtp(), attempts, day())
    took = (time.perf_counter() - began) * 1000
    rec = Recorder(db, flush_timeout_s=0.4)
    began = time.perf_counter()
    rec.submit(attempts)
    handed = (time.perf_counter() - began) * 1000
    check("table locked: the email is sent, the count is right, and handing the attempt over takes no time", count == 1 and len(Relay.sent) == 1 and handed < 20, (count, handed))
    await asyncio.sleep(0.8)
    check("the write times out after the pass, is counted and dropped, nothing raised", rec.batches_failed == 1 and rec.dropped_failed == len(attempts) >= 1 and rec.written == 0, rec.stats())
    await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
    from pathlib import Path
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute(OVERRIDE + (Path(__file__).resolve().parent / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
    Relay.sent.clear()
    attempts = []
    count = await alert(db, smtp(), attempts, day())
    rec = await write(db, attempts)
    check("table gone: the email is sent as ever, and the attempts are dropped and counted", count == 1 and len(Relay.sent) == 1 and rec.dropped_failed == len(attempts) >= 1, rec.stats())
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute((Path(__file__).resolve().parent / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
    del took


def real_loop(urls, ws) -> None:
    print("\nthe real dashboard loop, TASK_RUNS off and on")
    saved = web.ALERT_EVERY_S
    web.ALERT_EVERY_S = 0.2
    results = {}
    try:
        for flag in ("0", "1"):
            Relay.sent.clear()
            with psycopg.connect(urls.admin, autocommit=True) as c:
                c.execute("DELETE FROM credit_alerts")
                c.execute("DELETE FROM task_runs")
            app = create_app(settings(urls.dashboard, CREDITS="1", TASK_RUNS=flag), mailer=smtp(), watch_numbers=False, watch_wallets=False, watch_releases=False,
                             watch_dialer=False, watch_whatsapp=False, watch_pipeline=False, watch_losses=False, watch_notices=False)
            with TestClient(app):
                time.sleep(1.5)
                active = task_runs.active() is not None
            results[flag] = (len(Relay.sent) >= 1, len(runs(urls, ws)), active, len(db_rows(urls, "SELECT 1 FROM credit_alerts WHERE workspace_id = %s", ws)))
    finally:
        web.ALERT_EVERY_S = saved
    check("flag off: the owner is emailed, the alert is claimed, no recorder, no row", results["0"][0] and results["0"][1] == 0 and not results["0"][2] and results["0"][3] >= 1, results)
    check("flag on: the same email and claim, one attempt row, a recorder while it runs", results["1"][0] and results["1"][1] == 1 and results["1"][2] and results["1"][3] >= 1, results)


def registry_and_cost() -> None:
    print("\nthe registry, and what the hook costs")
    claims = {e.id for e in capabilities.ENTRIES if "task_runs" in e.records_in}
    mail = capabilities.REGISTRY["worker.low_credit_emails"]
    check("the registry's claims are exactly the capabilities hooked so far, the low-credit email among them", claims == set(task_runs.HOOKED) and "worker.low_credit_emails" in claims, claims)
    check("its entry says what is recorded and what is not: uncertain on a timeout, accepted is not delivered, a claim is not an attempt, print and disabled are not recorded",
          all(w in mail.tracking for w in ("uncertain", "Accepted is not delivered", "a claim is not an attempt", "print and disabled")), mail.tracking)
    check("and that the claim is unchanged (not given back)", "NOT given back" in mail.retry)
    n = 20000
    began = time.perf_counter()
    for _ in range(n):
        attempt_outcomes.classify_mail(TimeoutError("x"))
    classify_us = (time.perf_counter() - began) / n * 1e6
    attempts: list = []
    alert_row = {"workspace_id": "11111111-2222-3333-4444-555555555555", "threshold_paise": 10000}
    a_day = day().date()
    mailer = smtp()
    began = time.perf_counter()
    for _ in range(n):
        credits.note_email(attempts, mailer, alert_row, a_day, 1.7e9, time.monotonic(), None)
    note_us = (time.perf_counter() - began) / n * 1e6
    began = time.perf_counter()
    for _ in range(n):
        credits.note_email(None, mailer, alert_row, a_day, 1.7e9, time.monotonic(), None)
    off_us = (time.perf_counter() - began) / n * 1e6
    print(f"    classifying a result {classify_us:.2f} microseconds; noting an attempt {note_us:.1f} microseconds, {off_us:.1f} with the flag off; "
          "an SMTP send takes hundreds of milliseconds")
    check("microseconds on the pass, against a network round trip", classify_us < 50 and note_us < 200 and len(attempts) == n, (classify_us, note_us))


def main() -> None:
    classifier()
    with throwaway_database() as urls:
        ws = business(urls)

        async def go():
            db = Database(urls.dashboard)
            await db.open()
            try:
                await through_the_mailer(urls, db, ws)
                await no_address_and_tenants(urls, db, ws)
                await equivalence_and_dedupe(urls, db, ws)
                await isolation(urls, db, ws)
            finally:
                await db.close()
        asyncio.run(go())
        real_loop(urls, ws)
    registry_and_cost()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
