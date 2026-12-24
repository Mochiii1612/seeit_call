"""Auto-release of a customer's unpaid number (dashboard/auto_release.py, migrations/0048): rent every 30 days for
a bought number, the rent-due email and the red countdown 48 h before Vobiz renews it, the release 6 h before
(alert mode: a "would release" alert only), taken back when paid within 24 h, gone for good after, rent paid too
late given back; the 6 PM stop left to it; the settings, the Vobiz calls and the pages. Against a throwaway
database and the Vobiz mock: no network, no money. Needs the laptop's Postgres (dev/compose.yaml).

    python test_auto_release.py
"""

import asyncio
import json
import os
import sys
import tempfile
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import auto_release, import_employee, rent_notices, vobiz_api  # noqa: E402
from dashboard.config import ConfigError  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.mailer import DisabledMailer, PrintMailer  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import MockVobiz, Unclear, Vobiz, VobizError  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings, sign_in  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import pricing  # noqa: E402

NUMBER = "+918000000001"
OWNER = "owner@example.com"
INDIA = ZoneInfo("Asia/Kolkata")
RENT = 74900
RENEWS = datetime(2027, 1, 12, 21, 10, tzinfo=INDIA)  # Vobiz renews it then (purchase time + 30 days)
DUE = RENEWS - timedelta(hours=48)
RELEASE = RENEWS - timedelta(hours=6)
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def sql(urls, query: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cursor = conn.execute(query, args)
        return cursor.fetchall() if cursor.description else []


def number_row(urls) -> dict:
    cols = ("status", "rent_paid_until", "rent_due_since", "rent_stopped_at", "release_sent_at", "vobiz_renews_at", "employee_id")
    row = sql(urls, f"SELECT {', '.join(cols)} FROM phone_numbers WHERE e164 = %s", NUMBER)[0]
    return dict(zip(cols, row))


def balance(urls, ws) -> int:
    return int(sql(urls, "SELECT coalesce(sum(amount_paise), 0) FROM credit_ledger WHERE workspace_id = %s", ws)[0][0])


def set_balance(urls, ws, paise: int) -> None:
    if paise == balance(urls, ws):
        return
    sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'adjustment', %s, 'admin', 'test')",
        ws, paise - balance(urls, ws))


def top_up(urls, ws, paise: int, today: date) -> None:
    """As ./deploy.sh add-credits does: the top-up, then any rent due, under the same balance lock."""
    sql(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, note, actor) VALUES (%s, 'topup', %s, 'manual', 'test', 'admin')",
        ws, paise)
    sql(urls, "SELECT * FROM charge_number_rent(%s, %s, %s)", today, RENT, ws)


def bought(urls, renews: datetime, paid_until: date) -> None:
    """Our test number made one a customer bought: rent every 30 days, timed from Vobiz's renewal."""
    sql(urls, "UPDATE phone_numbers SET monthly_rent_paise = %s, rent_cycle_days = 30, rent_paid_until = %s,"
              " vobiz_renews_at = %s, rent_due_since = NULL, rent_stopped_at = NULL, release_sent_at = NULL, status = 'active'"
              " WHERE e164 = %s", RENT, paid_until, renews, NUMBER)


def mock_vobiz(renews: datetime) -> Vobiz:
    mock = MockVobiz()
    mock.owned[NUMBER] = {"app_id": "mock-app", "status": "active", "fee": Decimal("500"),
                          "next_billing": renews.astimezone(INDIA).date(), "renews_at": renews.astimezone(timezone.utc)}
    return Vobiz(reader=mock, writer=mock, app_id="mock-app")


# ------------------------------------------------------------------ no database

def settings_checks() -> None:
    print("\nAUTO_RELEASE")
    url = "postgresql://x/y"
    check("off by default", settings(url).auto_release == "off")
    check("alert with credits on", settings(url, CREDITS="1", AUTO_RELEASE="alert").auto_release == "alert")
    for env, word in (({"AUTO_RELEASE": "alert"}, "CREDITS=1"), ({"AUTO_RELEASE": "soon", "CREDITS": "1"}, "AUTO_RELEASE")):
        try:
            settings(url, **env)
            said = ""
        except ConfigError as exc:
            said = str(exc)
        check(f"{env}: refused, naming {word}", word in said, said)
    from dashboard.config import load_dashboard_settings
    try:
        load_dashboard_settings({"CALLVILO_ENV": "production", "DATABASE_URL": url, "CALLVILO_SECRET": "s" * 40,
                                 "OTP_SENDER": "disabled", "EMAIL_SENDER": "disabled", "CREDITS": "1", "AUTO_RELEASE": "live"})
        said = ""
    except ConfigError as exc:
        said = str(exc)
    check("live in production without VOBIZ_API=live: refused", "VOBIZ_API=live" in said, said)


def vobiz_checks() -> None:
    print("\nVobiz: the renewal's time, and taking a release back")
    owned = vobiz_api.parse_owned({"items": [{"e164": NUMBER, "status": "active", "next_billing_date": "2027-01-12T15:40:00Z"},
                                             {"e164": "+918000000002", "status": "active", "next_billing_date": "2027-01-12"}]})
    check("a UTC timestamp kept to the second", owned[0].next_billing_at == datetime(2027, 1, 12, 15, 40, tzinfo=timezone.utc)
          and owned[0].next_billing == date(2027, 1, 12), owned[0])
    check("a bare date: no time (a release is never timed from a guess)", owned[1].next_billing_at is None)
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200 if "8000000001" in request.url.path else 404, json={})
    writer = vobiz_api.LiveWriter("MA_ABCDEFGH", "t" * 32, transport=httpx.MockTransport(answer))
    asyncio.run(writer.cancel_release(NUMBER))
    check("cancel-release: one POST to the number's cancel-release",
          seen == [("POST", "/api/v1/Account/MA_ABCDEFGH/numbers/%2B918000000001/cancel-release")]
          or (len(seen) == 1 and seen[0][0] == "POST" and seen[0][1].endswith("/cancel-release")), seen)
    try:
        asyncio.run(writer.cancel_release("+918000000002"))
        said = ""
    except VobizError as exc:
        said = str(exc)
    check("404: refused, too late or not pending", "would not cancel" in said, said)


def countdown_checks() -> None:
    print("\nthe red box (auto_release.countdown)")
    prices = pricing.load_pricing()
    n = {"e164": NUMBER, "monthly_rent_paise": RENT, "rent_paid_until": RENEWS.date() - timedelta(days=2),
         "rent_cycle_days": 30, "vobiz_renews_at": RENEWS, "release_sent_at": None}
    check("before the rent is due: none", auto_release.countdown([n], 0, prices, DUE - timedelta(minutes=1)) is None)
    box = auto_release.countdown([n], 10000, prices, DUE + timedelta(hours=1))
    check("due and short: counting down to the release (6 h before renewal), not to the renewal",
          box and box["stage"] == "due" and box["deadline"] == RELEASE and box["short"] == RENT - 10000, box)
    check("  it names the number, the renewal and the release time",
          box and box["number"] == "+91 80000 00001" and box["renews_text"] == "Tue 12 Jan, 9:10 PM"
          and box["deadline_text"] == "Tue 12 Jan, 3:10 PM", box)
    check("the balance covers it: none (the rent is taken within minutes)",
          auto_release.countdown([n], RENT, prices, DUE + timedelta(hours=1)) is None)
    check("paid (the next payment after the renewal): none",
          auto_release.countdown([{**n, "rent_paid_until": RENEWS.date() + timedelta(days=28)}], 0, prices, DUE + timedelta(hours=1)) is None)
    check("past the release time, not yet sent: 'late'",
          (auto_release.countdown([n], 0, prices, RELEASE + timedelta(minutes=1)) or {}).get("stage") == "late")
    sent = RELEASE + timedelta(minutes=2)
    box = auto_release.countdown([{**n, "release_sent_at": sent}], 0, prices, sent + timedelta(hours=3))
    check("released: counting down the 24 h to get it back", box and box["stage"] == "stopped"
          and box["deadline"] == sent + timedelta(hours=24), box)
    check("after the 24 h: none", auto_release.countdown([{**n, "release_sent_at": sent}], 0, prices, sent + timedelta(hours=25)) is None)
    check("AUTO_RELEASE off: never", auto_release.countdown([n], 0, prices, DUE + timedelta(hours=1), "off") is None)
    check("our own number (no 30-day rent): never",
          auto_release.countdown([{**n, "rent_cycle_days": None}], 0, prices, DUE + timedelta(hours=1)) is None)


# ------------------------------------------------------------------ against Postgres

async def flows(urls, ids) -> None:
    ws = ids["workspace_id"]
    db = Database(urls.dashboard)
    await db.open()
    prices = pricing.load_pricing()
    url = "https://app.example"
    alerts: list[str] = []

    async def alert(text: str) -> None:
        alerts.append(text)

    try:
        print("\nrent every 30 days (charge_number_rent with rent_cycle_days)")
        bought(urls, RENEWS, DUE.date())
        set_balance(urls, ws, RENT + 100)
        sql(urls, "SELECT * FROM charge_number_rent(%s, %s)", DUE.date(), RENT)
        row = number_row(urls)
        note = sql(urls, "SELECT note FROM credit_ledger WHERE kind = 'number_rent' ORDER BY created_at DESC LIMIT 1")[0][0]
        check("taken once, next due 30 days on", row["rent_paid_until"] == DUE.date() + timedelta(days=30)
              and balance(urls, ws) == 100, row)
        check("  the ledger says the 30 days it pays for", note == "Rent for +91 80000 00001, 10 Jan 2027 to 08 Feb 2027", note)

        print("\nour own number (no rent date): never listed")
        sql(urls, "UPDATE phone_numbers SET rent_cycle_days = NULL, rent_paid_until = NULL, monthly_rent_paise = 0")
        mock = mock_vobiz(RENEWS)
        got = await auto_release.run(db, mock, prices, "live", PrintMailer(), url, alert, RELEASE + timedelta(hours=1))
        check("nothing at all", got == {} and not mock.writer.calls and not alerts, (got, alerts))

        print("\nthe 6 PM stop leaves a bought number to auto-release")
        bought(urls, RENEWS, DUE.date())
        set_balance(urls, ws, 10000)
        six_pm = datetime.combine(DUE.date(), datetime.min.time(), INDIA).replace(hour=18, minute=5)
        stopped = await rent_notices.stop_unpaid(db, DisabledMailer(), prices, url, six_pm, alert, skip_cycled=True)
        check("auto-release on: not stopped, it keeps answering", stopped == [] and number_row(urls)["rent_stopped_at"] is None)
        stopped = await rent_notices.stop_unpaid(db, DisabledMailer(), prices, url, six_pm, alert, skip_cycled=False)
        check("auto-release off: stopped at 6 PM as before", len(stopped) == 1)

        print("\nthe reminder gives the release time")
        bought(urls, RENEWS, DUE.date())
        mailer = PrintMailer()
        sent = await rent_notices.remind(db, mailer, prices, url, datetime.combine(DUE.date() - timedelta(days=3),
                                                                                    datetime.min.time(), INDIA), auto_release=True)
        body = mailer.sent[-1][2] if mailer.sent else ""
        check("3 days before: due and release times, 24 h to get it back, no 6 PM",
              sent == 1 and "every 30 days" in body and "Sun 10 Jan, 9:10 PM" in body and "Tue 12 Jan, 3:10 PM" in body
              and "24 hours" in body and "6 PM" not in body, body)

        print("\nAUTO_RELEASE=alert, a dry run")
        bought(urls, RENEWS, DUE.date())
        sql(urls, "DELETE FROM notices_sent")
        mock, mailer = mock_vobiz(RENEWS), PrintMailer()
        got = await auto_release.run(db, mock, prices, "alert", mailer, url, alert, DUE - timedelta(minutes=5))
        check("before the rent is due: nothing", got == {} and not mailer.sent)
        got = await auto_release.run(db, mock, prices, "alert", mailer, url, alert, DUE + timedelta(minutes=5))
        check("rent due: listed, the owner emailed once with the release time", got == {"due": [NUMBER]} and len(mailer.sent) == 1
              and mailer.sent[0][0] == OWNER and "Tue 12 Jan, 3:10 PM" in mailer.sent[0][1]
              and "keeps answering" in mailer.sent[0][2] and "gone for good" in mailer.sent[0][2], mailer.sent)
        check("  Activity has it", sql(urls, "SELECT count(*) FROM activity_log WHERE action = 'number.rent_due'")[0][0] == 1)
        got = await auto_release.run(db, mock, prices, "alert", mailer, url, alert, DUE + timedelta(hours=3))
        check("  not emailed again", len(mailer.sent) == 1)
        got = await auto_release.run(db, mock, prices, "alert", mailer, url, alert, RELEASE + timedelta(minutes=1))
        check("release time: a 'would release' alert, nothing sent to Vobiz", got == {"would release": [NUMBER]}
              and alerts and "DRY RUN" in alerts[-1] and NUMBER in alerts[-1]
              and not any(c[0] == "release" for c in mock.writer.calls) and number_row(urls)["release_sent_at"] is None, (got, alerts))
        n_alerts = len(alerts)
        await auto_release.run(db, mock, prices, "alert", mailer, url, alert, RELEASE + timedelta(minutes=6))
        check("  alerted once", len(alerts) == n_alerts)

        print("\nAUTO_RELEASE=live: released, then paid within 24 h")
        bought(urls, RENEWS, DUE.date())
        sql(urls, "DELETE FROM notices_sent")
        mock, mailer = mock_vobiz(RENEWS), PrintMailer()
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, RELEASE - timedelta(minutes=1))
        check("a minute before the release time: still answering", got == {"due": [NUMBER]}
              and mock.writer.owned[NUMBER]["status"] == "active")
        at = RELEASE + timedelta(minutes=1)
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at)
        row = number_row(urls)
        check("released at Vobiz (standard release), stopped here", got == {"released": [NUMBER]}
              and mock.writer.owned[NUMBER]["status"] == "pending_release" and row["release_sent_at"] == at
              and row["rent_stopped_at"] == at and row["status"] == "active", (got, row))
        check("  owner emailed: pay by the end of the 24 h, no penalty", "has stopped" in mailer.sent[-1][1]
              and "Wed 13 Jan, 3:11 PM" in mailer.sent[-1][2] and "no penalty" in mailer.sent[-1][2], mailer.sent[-1])
        check("  we are alerted", "RELEASED" in alerts[-1])
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at + timedelta(hours=2))
        check("unpaid, inside the 24 h: waiting", got == {"waiting": [NUMBER]})
        top_up(urls, ws, 100000, (at + timedelta(hours=3)).astimezone(INDIA).date())
        check("a top-up takes the rent", number_row(urls)["rent_paid_until"] == DUE.date() + timedelta(days=30))
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at + timedelta(hours=3))
        row = number_row(urls)
        check("paid in time: release cancelled and re-attached, answering again", got == {"back": [NUMBER]}
              and mock.writer.owned[NUMBER]["status"] == "active" and mock.writer.owned[NUMBER]["app_id"] == "mock-app"
              and row["release_sent_at"] is None and row["rent_stopped_at"] is None, (got, row, mock.writer.owned))
        check("  no penalty: only the rent was taken", sql(urls, "SELECT count(*) FROM credit_ledger WHERE amount_paise < 0"
                                                               " AND kind NOT IN ('number_rent', 'adjustment')")[0][0] == 0)
        check("  owner told", "answering again" in mailer.sent[-1][1])

        print("\nVobiz renews later than we thought (our time was an estimate)")
        bought(urls, RENEWS, DUE.date())
        sql(urls, "DELETE FROM notices_sent")
        set_balance(urls, ws, 0)
        mock = mock_vobiz(RENEWS + timedelta(hours=3))
        got = await auto_release.run(db, mock, prices, "live", PrintMailer(), url, alert, RELEASE + timedelta(minutes=1))
        check("not released yet; Vobiz's time saved", got == {"not yet": [NUMBER]} and mock.writer.owned[NUMBER]["status"] == "active"
              and number_row(urls)["vobiz_renews_at"] == RENEWS + timedelta(hours=3), (got, number_row(urls)))

        print("\na slow Vobiz: no answer, then the release did go through")
        bought(urls, RENEWS, DUE.date())
        mock = mock_vobiz(RENEWS)
        mock.writer.fail["release"] = Unclear("Vobiz did not answer")
        got = await auto_release.run(db, mock, prices, "live", PrintMailer(), url, alert, RELEASE + timedelta(minutes=1))
        check("no answer, not pending: tried again next time", got == {"unclear": [NUMBER]} and number_row(urls)["release_sent_at"] is None)
        got = await auto_release.run(db, mock, prices, "live", PrintMailer(), url, alert, RELEASE + timedelta(minutes=6))
        check("  next time: released", got == {"released": [NUMBER]})

        print("\nnot paid within 24 h: gone; rent paid too late given back")
        sql(urls, "DELETE FROM credit_ledger WHERE kind = 'number_rent'")  # the scenarios above paid this same period
        bought(urls, RENEWS, DUE.date())
        sql(urls, "DELETE FROM notices_sent")
        set_balance(urls, ws, 0)
        mock, mailer = mock_vobiz(RENEWS), PrintMailer()
        at = RELEASE + timedelta(minutes=1)
        await auto_release.run(db, mock, prices, "live", mailer, url, alert, at)
        mock.writer.fail["cancel_release"] = [VobizError("Vobiz would not cancel the release (HTTP 409)")] * 3
        top_up(urls, ws, RENT, (at + timedelta(hours=23)).astimezone(INDIA).date())
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at + timedelta(hours=23))
        check("paid at 23 h but Vobiz won't take it back: tried again, we are alerted", got == {"retry": [NUMBER]}
              and "couldn't be taken back" in alerts[-1], (got, alerts[-1:]))
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at + timedelta(hours=24, minutes=1))
        row = number_row(urls)
        check("24 h over: given up for good, off its employee", got == {"gone": [NUMBER]} and row["status"] == "released"
              and row["employee_id"] is None and row["rent_stopped_at"] is None, (got, row))
        check("  the rent taken after it stopped is given back", balance(urls, ws) == RENT
              and sql(urls, "SELECT amount_paise FROM credit_ledger WHERE kind = 'refund'") == [(RENT,)])
        check("  owner told it's gone, with the money back", "given up" in mailer.sent[-1][1] and "₹749" in mailer.sent[-1][2])
        got = await auto_release.run(db, mock, prices, "live", mailer, url, alert, at + timedelta(hours=26))
        check("  and nothing after", got == {})
    finally:
        await db.close()


def pages(urls, ids) -> None:
    print("\nthe pages: the red box in the menu")
    sender = FakeSender()
    ws = ids["workspace_id"]
    sql(urls, "UPDATE users SET phone = '+919800000001' WHERE id = %s", ids["user_id"])
    now = datetime.now(timezone.utc)
    bought(urls, now + timedelta(hours=30), (now + timedelta(hours=30)).astimezone(INDIA).date() - timedelta(days=2))
    set_balance(urls, ws, 10000)
    with TestClient(create_app(settings(urls.dashboard, CREDITS="1", AUTO_RELEASE="alert"), sender=sender,
                               mailer=DisabledMailer(), watch_notices=False, watch_releases=False, watch_numbers=False),
                    follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        home = client.get("/").text
        check("unpaid and due: the red countdown, to the release time", 'class="release-timer is-due"' in home
              and "data-deadline=" in home and "Rent unpaid for +91 80000 00001" in home
              and "Released if unpaid" in home and "gone for good" in home and "/billing#add-credits" in home)
        billing = client.get("/billing").text
        check("Numbers & credits: every 30 days", "every 30 days" in billing)
        sql(urls, "UPDATE phone_numbers SET release_sent_at = now() - interval '1 hour', rent_stopped_at = now() - interval '1 hour'")
        home = client.get("/").text
        check("released: 'Number stopped', pay to get it back, no penalty", 'class="release-timer is-stopped"' in home
              and "has stopped" in home and "no penalty" in home)
        check("  Numbers & credits says by when", "Stopped: pay by" in client.get("/billing").text)
        sql(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", ids["user_id"])
        home = client.get("/").text
        check("a viewer sees it too, told to ask the owner", "release-timer" in home and "Ask your workspace owner" in home, home[-2000:])
        sql(urls, "UPDATE memberships SET role = 'owner' WHERE user_id = %s", ids["user_id"])
    with TestClient(create_app(settings(urls.dashboard, CREDITS="1"), sender=sender, mailer=DisabledMailer(),
                               watch_notices=False, watch_releases=False, watch_numbers=False), follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        check("AUTO_RELEASE off: no red box", "release-timer" not in client.get("/").text)


def main() -> None:
    settings_checks()
    vobiz_checks()
    countdown_checks()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email=OWNER, number=NUMBER)
        asyncio.run(flows(urls, ids))
        pages(urls, ids)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
