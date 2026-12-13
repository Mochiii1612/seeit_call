"""Phase 8a and 8b: the SMTP email sender, the daily summary to ALERT_EMAIL, rent reminders to owners
(7, 3 and 1 days before, only when the balance doesn't cover it), a number stopped at 6 PM India time
on its rent date when its rent is still unpaid (the busy line), started again by paying, and the
banners. Against a throwaway database; no network: the SMTP server is a stand-in, the mailer a list.
Needs the laptop's Postgres (dev/compose.yaml).

    python test_rent_notices.py
"""

import asyncio
import os
import smtplib
import sys
import tempfile
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import daily_summary, import_employee, rent_notices  # noqa: E402
from dashboard.config import ConfigError  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.mailer import DisabledMailer, PrintMailer, SmtpMailer, make_mailer  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings, sign_in  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import pricing  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.credits import charge_rent  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

NUMBER = "+918000000001"
OWNER = "owner@example.com"
INDIA = ZoneInfo("Asia/Kolkata")
RENT = 74900  # ₹749 a month, the number's own rent
RENT_DAY = date(2027, 1, 10)
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def at(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=INDIA)


def sql(urls, query: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cursor = conn.execute(query, args)
        return cursor.fetchall() if cursor.description else []


# ------------------------------------------------------------------ the SMTP sender, no network

class FakeSmtp:
    """Stands in for smtplib.SMTP / SMTP_SSL: records what was done."""
    made: list["FakeSmtp"] = []

    def __init__(self, host, port, timeout=None, context=None, *, starttls=True):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls: list[str] = []
        self.sent = []
        self.offers_starttls = starttls
        FakeSmtp.made.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")

    def ehlo(self):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return name == "starttls" and self.offers_starttls

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(f"login {user}")
        if password != "s3cret-key":
            raise smtplib.SMTPAuthenticationError(535, b"bad login")

    def send_message(self, msg):
        self.calls.append("send")
        self.sent.append(msg)


def mailer_checks() -> None:
    print("the SMTP sender (dashboard/mailer.py)")
    FakeSmtp.made.clear()
    m = SmtpMailer("smtp.example.com", 587, "apikey", "s3cret-key", "alerts@example.com", smtp=FakeSmtp, smtp_ssl=FakeSmtp)
    asyncio.run(m.send("owner@example.com", "Example Solar\r\nBcc: someone@evil.example: low credit", "Hello\n"))
    s = FakeSmtp.made[-1]
    check("port 587: STARTTLS before the login, then one message, then quit",
          s.calls == ["ehlo", "starttls", "ehlo", "login apikey", "send", "quit"] and s.timeout == 15, s.calls)
    msg = s.sent[0]
    check("a newline in a subject (a workspace's name) can't add a header",
          msg["Subject"] == "Example Solar Bcc: someone@evil.example: low credit" and msg["Bcc"] is None
          and msg["To"] == "owner@example.com" and "alerts@example.com" in msg["From"]
          and msg["Message-ID"].endswith("@example.com>") and msg.get_content() == "Hello\n", str(msg)[:300])
    FakeSmtp.made.clear()
    m465 = SmtpMailer("smtp.example.com", 465, "apikey", "s3cret-key", "alerts@example.com", smtp=None, smtp_ssl=FakeSmtp)
    asyncio.run(m465.send("owner@example.com", "Hi", "Body"))
    check("port 465: TLS from the start, no STARTTLS", FakeSmtp.made[-1].calls == ["ehlo", "login apikey", "send", "quit"]
          and FakeSmtp.made[-1].context is not None, FakeSmtp.made[-1].calls)

    def plain(host, port, timeout=None):
        return FakeSmtp(host, port, timeout, starttls=False)
    clear = SmtpMailer("smtp.example.com", 587, "apikey", "s3cret-key", "alerts@example.com", smtp=plain)
    try:
        asyncio.run(clear.send("owner@example.com", "Hi", "Body"))
        refused = False
    except RuntimeError as exc:
        refused = "STARTTLS" in str(exc)
    check("a relay that offers no STARTTLS: refused, nothing sent in the clear",
          refused and "login apikey" not in FakeSmtp.made[-1].calls and not FakeSmtp.made[-1].sent)
    wrong = SmtpMailer("smtp.example.com", 587, "apikey", "wrong", "alerts@example.com", smtp=FakeSmtp)
    try:
        asyncio.run(wrong.send("owner@example.com", "Hi", "Body"))
        raised = False
    except smtplib.SMTPAuthenticationError:
        raised = True
    check("a wrong password raises, for the caller to log", raised)
    try:
        asyncio.run(m.send("not an address", "Hi", "Body"))
        bad = False
    except ValueError:
        bad = True
    check("a To that is not an address: refused before connecting", bad)
    check("its repr never shows the password", "s3cret" not in repr(m) and "s3cret" not in str(vars(m).get("host")))

    print("\nthe settings")
    base = {"EMAIL_SENDER": "smtp", "SMTP_HOST": "smtp.example.com", "SMTP_USER": "apikey",
            "SMTP_PASSWORD": "s3cret-key", "EMAIL_FROM": "alerts@example.com"}
    good = settings("postgresql://x/y", **base)
    check("smtp with everything: a working sender, port 587 by default",
          isinstance(make_mailer(good.email_sender, good), SmtpMailer) and good.smtp_port == 587
          and "s3cret" not in repr(good))
    for drop, word in (("SMTP_PASSWORD", "SMTP_PASSWORD"), ("EMAIL_FROM", "EMAIL_FROM"), ("SMTP_HOST", "SMTP_HOST")):
        try:
            settings("postgresql://x/y", **{k: v for k, v in base.items() if k != drop})
            said = ""
        except ConfigError as exc:
            said = str(exc)
        check(f"smtp without {drop}: refused, naming it and email-setup", word in said and "email-setup" in said, said)
    for key, value in (("SMTP_PORT", "25"), ("SMTP_HOST", "smtp example.com"), ("EMAIL_FROM", "alerts")):
        try:
            settings("postgresql://x/y", **{**base, key: value})
            said = ""
        except ConfigError as exc:
            said = str(exc)
        check(f"{key}={value!r}: refused", key in said, said)
    check("still refused in production: print", "print" in refused_production())


def refused_production() -> str:
    from dashboard.config import load_dashboard_settings
    try:
        load_dashboard_settings({"CALLVILO_ENV": "production", "DATABASE_URL": "postgresql://x/y",
                                 "CALLVILO_SECRET": "s" * 40, "EMAIL_SENDER": "print", "OTP_SENDER": "disabled"})
    except ConfigError as exc:
        return str(exc)
    return ""


# ------------------------------------------------------------------ rent, against Postgres

class Failing:
    name, enabled = "failing", True

    async def send(self, to, subject, body):
        raise OSError("relay down")


async def rent(urls, ids, settings_, trana) -> None:
    ws = ids["workspace_id"]
    db = Database(urls.dashboard)
    await db.open()
    prices = pricing.load_pricing()
    url = "https://app.example"
    alerts: list[str] = []

    async def alert(text: str) -> None:
        alerts.append(text)

    try:
        print("\nour own number: no rent date, never reminded or stopped")
        mailer = PrintMailer()
        sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'topup', 10000, 'admin', 'test')", ws)
        stopped = await rent_notices.stop_unpaid(db, mailer, prices, url, at(RENT_DAY, 20), alert)
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=2)))
        check("nothing at all", stopped == [] and sent == 0 and not mailer.sent and not alerts)

        sql(urls, "UPDATE phone_numbers SET monthly_rent_paise = %s, rent_paid_until = %s WHERE e164 = %s", RENT, RENT_DAY, NUMBER)
        print(f"\nreminders: rent ₹749 on {RENT_DAY:%d %b}, balance ₹100")
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=8)))
        check("8 days before: nothing yet", sent == 0)
        sent = await rent_notices.remind(db, DisabledMailer(), prices, url, at(RENT_DAY - timedelta(days=5)))
        check("email off: nothing sent and nothing claimed", sent == 0
              and sql(urls, "SELECT count(*) FROM notices_sent")[0][0] == 0)
        sent = await rent_notices.remind(db, Failing(), prices, url, at(RENT_DAY - timedelta(days=5)))
        check("the relay down: not sent, and the claim given back for the next look",
              sent == 0 and sql(urls, "SELECT count(*) FROM notices_sent")[0][0] == 0)
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=5)))
        to, subject, body = mailer.sent[-1] if mailer.sent else ("", "", "")
        check("5 days before (the 7-day reminder, made up): one email to the owner",
              sent == 1 and to == OWNER and "rent for +91 80000 00001 is due in 5 days" in subject, (sent, subject))
        check("  it says the rent, the balance, what's short, the 6 PM stop and where to top up",
              all(w in body for w in ("₹749", "₹100", "₹649 more", "6 PM", "https://app.example/billing", "10 January")), body)
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=4)))
        check("4 days before: the same stage, not again", sent == 0)
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=3)))
        check("3 days before: the next one", sent == 1 and "due in 3 days" in mailer.sent[-1][1])
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY - timedelta(days=1)))
        check("1 day before: the last one, 'tomorrow'", sent == 1 and "due tomorrow" in mailer.sent[-1][1])
        sent = await rent_notices.remind(db, mailer, prices, url, at(RENT_DAY, 9))
        check("the day itself: no fourth", sent == 0 and len(mailer.sent) == 3)

        print("\nthe banner (rent_notices.warning)")
        today = RENT_DAY - timedelta(days=2)
        row = {"e164": NUMBER, "monthly_rent_paise": RENT, "rent_paid_until": RENT_DAY, "rent_stopped_at": None}
        w = rent_notices.warning([row], 10000, prices, today)
        check("short and due within 7 days: low, with the date and the 6 PM stop",
              w and w["tone"] == "low" and "₹749" in w["title"] and "in 2 days" in w["title"] and "6 PM on 10 Jan" in w["text"], w)
        check("covered: none", rent_notices.warning([row], RENT, prices, today) is None)
        check("8 days away: none", rent_notices.warning([row], 0, prices, RENT_DAY - timedelta(days=8)) is None)
        w = rent_notices.warning([{**row, "rent_stopped_at": at(RENT_DAY, 18)}], 10000, prices, RENT_DAY)
        check("stopped: the red one, saying callers hear a busy message", w and w["tone"] == "empty"
              and "stopped answering" in w["title"] and "busy" in w["text"], w)

        print("\n6 PM on the rent date")
        stopped = await rent_notices.stop_unpaid(db, mailer, prices, url, at(RENT_DAY, 17, 59), alert)
        check("5:59 PM: still answering", stopped == [] and sql(urls, "SELECT rent_stopped_at FROM phone_numbers")[0][0] is None)
        stopped = await rent_notices.stop_unpaid(db, mailer, prices, url, at(RENT_DAY, 18, 0), alert)
        check("6 PM, unpaid: stopped", len(stopped) == 1 and stopped[0]["e164"] == NUMBER
              and sql(urls, "SELECT rent_stopped_at IS NOT NULL, rent_due_since FROM phone_numbers")[0] == (True, RENT_DAY))
        check("  the owner emailed: stopped, busy message, top up to restart",
              "has stopped answering" in mailer.sent[-1][1] and "busy message" in mailer.sent[-1][2]
              and "https://app.example/billing" in mailer.sent[-1][2], mailer.sent[-1][1])
        check("  Activity has it", sql(urls, "SELECT action, target FROM activity_log WHERE workspace_id = %s"
                                             " AND action = 'number.rent_stopped'", ws) == [("number.rent_stopped", "+91 80000 00001")])
        check("  we are alerted, with what to run to give it up", alerts and NUMBER in alerts[-1]
              and "numbers-admin release" in alerts[-1], alerts)
        check("  nothing released: the number is still ours and active",
              sql(urls, "SELECT status FROM phone_numbers WHERE e164 = %s", NUMBER) == [("active",)])
        again = await rent_notices.stop_unpaid(db, mailer, prices, url, at(RENT_DAY, 18, 5), alert)
        check("5 minutes later: not stopped (or emailed) twice", again == [] and len(mailer.sent) == 4 and len(alerts) == 1)

        print("\nthe agent's routing (CREDITS=1)")

        def router(**kw):
            return Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings_,
                          clip=exotel_app.recorded_clip, **kw)
        picked = await router(credits=True).pick(NUMBER)
        check("a stopped number: its own employee, but only the busy line, though the balance is above zero",
              picked.from_database and picked.no_credit and picked.rent_stopped and picked.balance_paise == 10000,
              (picked.how, picked.no_credit, picked.balance_paise))
        off = await router().pick(NUMBER)
        check("credits off: answered as before", off.from_database and not off.no_credit and not off.rent_stopped)

        print("\npaid: answering again by itself")
        sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'topup', 70000, 'admin', 'test')", ws)
        done = await charge_rent(urls.agent, RENT_DAY + timedelta(days=1))
        check("the rent run takes the month", done["months_charged"] == 1, done)
        check("  and the number starts again: no stop, no rent due, next rent a month on",
              sql(urls, "SELECT rent_stopped_at, rent_due_since, rent_paid_until FROM phone_numbers")[0]
              == (None, None, date(2027, 2, 10)))
        picked = await router(credits=True).pick(NUMBER)
        check("  callers reach the employee again", picked.from_database and not picked.no_credit and not picked.rent_stopped)

        print("\nthe 6 PM look takes rent the balance covers, before the agent's daily run does")
        sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'topup', 80000, 'admin', 'test')", ws)
        stopped = await rent_notices.stop_unpaid(db, mailer, prices, url, at(date(2027, 2, 10), 18, 1), alert)
        check("covered: rent taken, not stopped, no email",
              stopped == [] and len(mailer.sent) == 4
              and sql(urls, "SELECT rent_stopped_at, rent_paid_until FROM phone_numbers")[0] == (None, date(2027, 3, 10))
              and sql(urls, "SELECT count(*) FROM credit_ledger WHERE kind = 'number_rent'")[0][0] == 2)
        sent = await rent_notices.remind(db, mailer, prices, url, at(date(2027, 3, 7)))
        check("₹102 left for the next ₹749: reminded again, for March", sent == 1 and "10 March" in mailer.sent[-1][2])
        sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'topup', 100000, 'admin', 'test')", ws)
        sent = await rent_notices.remind(db, mailer, prices, url, at(date(2027, 3, 9)))
        check("topped up to cover it: no further reminder", sent == 0)

        print("\nthe daily summary to ALERT_EMAIL")
        sql(urls, "UPDATE phone_numbers SET rent_stopped_at = now()")
        summary = PrintMailer()
        sent = await daily_summary.send_if_due(db, summary, "admin@example.com", at(date(2027, 3, 11), 8, 59))
        check("before 9 AM: not yet", sent is False and not summary.sent)
        sent = await daily_summary.send_if_due(db, DisabledMailer(), "admin@example.com", at(date(2027, 3, 11), 9))
        check("email off: nothing, nothing claimed", sent is False
              and not sql(urls, "SELECT 1 FROM notices_sent WHERE key LIKE 'summary:%%'"))
        sent = await daily_summary.send_if_due(db, Failing(), "admin@example.com", at(date(2027, 3, 11), 9))
        check("the relay down: the claim given back", sent is False
              and not sql(urls, "SELECT 1 FROM notices_sent WHERE key LIKE 'summary:%%'"))
        sent = await daily_summary.send_if_due(db, summary, "admin@example.com", at(date(2027, 3, 11), 9, 5))
        to, subject, body = summary.sent[-1] if summary.sent else ("", "", "")
        check("9 AM: one email, the stopped number with its workspace and what to run",
              sent and to == "admin@example.com" and subject == "Callvilo daily: 1 stopped number"
              and NUMBER in body and "numbers-admin release" in body, (subject, body))
        check("  no caller, no lead, no owner's address in it", OWNER not in body and "+91900" not in body)
        sent = await daily_summary.send_if_due(db, summary, "admin@example.com", at(date(2027, 3, 11), 15))
        check("later the same day: not again", sent is False and len(summary.sent) == 1)
        sql(urls, "UPDATE phone_numbers SET rent_stopped_at = NULL")
        sent = await daily_summary.send_if_due(db, summary, "admin@example.com", at(date(2027, 3, 12), 9))
        check("a day with nothing waiting: no email", sent is False and len(summary.sent) == 1)
    finally:
        await db.close()


def pages(urls, ids) -> None:
    print("\nthe pages, with credits on")
    sender = FakeSender()
    sql(urls, "UPDATE users SET phone = '+919800000001' WHERE id = %s", ids["user_id"])
    today = datetime.now(INDIA).date()
    sql(urls, "UPDATE phone_numbers SET rent_paid_until = %s, rent_stopped_at = NULL, rent_due_since = NULL", today + timedelta(days=2))
    sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES"
              " (%s, 'adjustment', -(SELECT sum(amount_paise) FROM credit_ledger WHERE workspace_id = %s) + 20000, 'admin', 'test')",
        ids["workspace_id"], ids["workspace_id"])
    with TestClient(create_app(settings(urls.dashboard, CREDITS="1"), sender=sender, mailer=DisabledMailer(),
                               watch_notices=False), follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        home = client.get("/").text
        check("Home: the rent banner, due in 2 days, with Add credits", "Rent of ₹749 for +91 80000 00001 is due in 2 days" in home
              and "/billing#add-credits" in home)
        sql(urls, "UPDATE phone_numbers SET rent_stopped_at = now(), rent_due_since = %s", today)
        billing = client.get("/billing").text
        check("Numbers & credits: the number not answering, and why",
              "has stopped answering" in billing and "Not answering: rent unpaid" in billing
              and "chip-rent-stopped" in billing and "busy message" in billing)
        activity = client.get("/activity").text
        check("Activity names it", "Number stopped answering: rent unpaid" in activity)
    with TestClient(create_app(settings(urls.dashboard, CREDITS="0"), sender=sender, mailer=DisabledMailer(),
                               watch_notices=False), follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        check("credits off: no rent banner", "stopped answering" not in client.get("/").text)


def main() -> None:
    mailer_checks()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        settings_ = load_settings()
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email=OWNER, number=NUMBER)
        asyncio.run(rent(urls, ids, settings_, load_employee(settings_, "default")))
        pages(urls, ids)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
