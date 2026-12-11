"""Credits and charging (Phase 5a): prices from pricing.json, call charges written with the call's
record, the busy line's routing at zero balance, number rent, manual top-ups, the Numbers &
credits page, low-credit banners and emails, and who may see money. Needs the laptop's
Postgres (dev/compose.yaml); makes and drops its own database. No network, no paid request.

    python test_credits.py
"""

import asyncio
import csv
import io
import json
import os
import sys
import tempfile
import time
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import add_credits, credits, import_employee, onboarding  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.mailer import DisabledMailer, PrintMailer  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings, sign_in  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_records, pricing  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.credits import charge_rent  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

NUMBER = "+918000000001"
OWNER = "owner@example.com"
INDIA = ZoneInfo("Asia/Kolkata")
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def balance(admin_url: str, ws) -> int:
    with psycopg.connect(admin_url) as conn:
        return conn.execute("SELECT coalesce(sum(amount_paise), 0) FROM credit_ledger WHERE workspace_id = %s",
                            (ws,)).fetchone()[0]


def ledger(admin_url: str, ws) -> list[tuple]:
    with psycopg.connect(admin_url) as conn:
        return conn.execute("SELECT kind, amount_paise, actor, note FROM credit_ledger WHERE workspace_id = %s"
                            " ORDER BY created_at, id", (ws,)).fetchall()


def record(cid: str, seconds: float, **kw) -> call_records.CallRecord:
    now = time.time()
    return call_records.CallRecord(
        provider="vobiz", provider_call_id=cid, direction="inbound", from_number="+919000000123", to_number=NUMBER,
        started_at=now - seconds, ended_at=now, language="en", languages=("en",), end_reason="caller hung up",
        recording_path="", summary="", outcome=kw.pop("outcome", "just_asking"),
        turns=(call_records.Turn("agent", "Namaste!"), call_records.Turn("caller", "Hello")),
        caller_spoke=kw.pop("caller_spoke", True), **kw)


async def routing_and_charges(urls, ids, settings_, trana) -> None:
    ws = ids["workspace_id"]

    def router(**kw):
        return Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings_,
                      clip=exotel_app.recorded_clip, credits=True, **kw)

    print("the busy line at zero balance (CREDITS=1)")
    picked = await router().pick(NUMBER)
    check("no credit: its own employee still answers, flagged for the busy line",
          picked.from_database and picked.no_credit and picked.balance_paise == 0, (picked.how, picked.no_credit))
    off = await Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings_,
                       clip=exotel_app.recorded_clip).pick(NUMBER)
    check("credits off: answered as before, whatever the balance", off.from_database and not off.no_credit
          and off.balance_paise is None)
    quick = router(failed_cache_s=0.05)
    await quick.pick(NUMBER)
    done = add_credits.add(urls.admin, OWNER, "", "500", "UPI ref 1234")
    check("./deploy.sh add-credits: ₹500 added, the balance is the ledger's sum",
          done["added"] == 50000 and done["balance"] == 50000 and balance(urls.admin, ws) == 50000, done)
    await asyncio.sleep(0.1)
    again = await quick.pick(NUMBER)
    check("a no-credit answer is cached only briefly: after the top-up, the next call is answered",
          not again.no_credit and again.balance_paise == 50000 and quick.lookups == 2, (again.no_credit, quick.lookups))

    print("\ncall charges, with the call's record (voice_agent/call_records.py)")
    route = picked.route
    out = await call_records.write(urls.agent, record("CALL-1", 95, route=route, version_used=True, charge=True,
                                                      voice_backend="sarvam"))
    check("a 95 s call in a standard voice: ₹7.92 (₹5 a minute, by the second)",
          "charged ₹7.92" in out and ledger(urls.admin, ws)[-1][:3] == ("call_charge", -792, "agent"), out)
    out = await call_records.write(urls.agent, record("CALL-1", 95, route=route, version_used=True, charge=True,
                                                      voice_backend="sarvam"))
    check("the same call again: not written, not charged twice",
          out == "already written" and [r[0] for r in ledger(urls.admin, ws)].count("call_charge") == 1, out)
    await call_records.write(urls.agent, record("CALL-2", 61, route=route, version_used=True, charge=True,
                                                voice_backend="cartesia"))
    check("61 s in a premium (Cartesia) voice: ₹7.12", ledger(urls.admin, ws)[-1][1] == -712)
    await call_records.write(urls.agent, record("CALL-3", 30, route=route, version_used=True, charge=False,
                                                voice_backend="sarvam"))
    await call_records.write(urls.agent, record("CALL-4", 30, route=route, version_used=False, charge=True,
                                                voice_backend="sarvam"))
    check("not charged: credits off, or EMPLOYEE answered instead of the workspace's own",
          [r[0] for r in ledger(urls.admin, ws)].count("call_charge") == 2)
    with psycopg.connect(urls.admin) as conn:
        call_id = conn.execute("SELECT id FROM calls WHERE provider_call_id = 'CALL-1'").fetchone()[0]
        try:
            conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, actor)"
                         " VALUES (%s, 'call_charge', -792, %s, 'agent')", (ws, call_id))
            second = True
        except psycopg.errors.UniqueViolation:
            second = False
    check("Postgres itself refuses a second charge for one call", not second)

    out = await call_records.write(urls.agent, record("CALL-5", 8, route=route, version_used=True, charge=True,
                                                      voice_backend="sarvam", no_credit=True, outcome="",
                                                      caller_spoke=False))
    with psycopg.connect(urls.admin) as conn:
        lead = conn.execute("SELECT l.outcome, l.caller_number, c.outcome FROM leads l JOIN calls c ON c.id = l.call_id"
                            " WHERE c.provider_call_id = 'CALL-5'").fetchone()
    check("a call the busy line answered: a lead \"Missed – no credit\" with the caller's number, even though "
          "they said nothing", lead == ("no_credit", "+919000000123", "no_credit"), lead)
    check("and it is not charged", [r[0] for r in ledger(urls.admin, ws)].count("call_charge") == 2 and "charged" not in out,
          out)

    print("\nnumber rent (charge_number_rent, migrations/0012)")
    today = datetime.now(INDIA).date()
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("UPDATE phone_numbers SET rent_paid_until = NULL WHERE workspace_id = %s", (ws,))
    first = await charge_rent(urls.agent)
    check("a number with no rent date (every number from before 0012) is not charged",
          first == {"months_charged": 0, "numbers_due": 0}, first)
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("UPDATE phone_numbers SET rent_paid_until = %s WHERE workspace_id = %s", (today, ws))
    before = balance(urls.admin, ws)  # ₹500 - ₹7.92 - ₹7.12 = ₹484.96, under ₹649
    due = await charge_rent(urls.agent)
    with psycopg.connect(urls.admin) as conn:
        number = conn.execute("SELECT status, rent_due_since, rent_paid_until FROM phone_numbers WHERE workspace_id = %s",
                              (ws,)).fetchone()
    check("the balance can't cover ₹649: marked rent due, not charged, and NOT released",
          due == {"months_charged": 0, "numbers_due": 1} and number == ("active", today, today)
          and balance(urls.admin, ws) == before, (due, number))
    picked = await router().pick(NUMBER)
    check("a number with rent due keeps answering", picked.from_database and not picked.no_credit)
    done = add_credits.add(urls.admin, OWNER, "Example Solar", "₹1,000", "UPI ref 5678")
    with psycopg.connect(urls.admin) as conn:
        number = conn.execute("SELECT rent_due_since, rent_paid_until FROM phone_numbers WHERE workspace_id = %s",
                              (ws,)).fetchone()
    check("a top-up pays the rent that was due, at once", done["rent_months"] == 1 and number[0] is None
          and number[1] > today and ledger(urls.admin, ws)[-1][:3] == ("number_rent", -64900, "rent"), (done, number))
    again = await charge_rent(urls.agent)
    check("and the daily run charges nothing more this month", again == {"months_charged": 0, "numbers_due": 0}, again)
    check("the rent row says which number and which month", "Rent for +91 80000 00001, " in ledger(urls.admin, ws)[-1][3],
          ledger(urls.admin, ws)[-1][3])

    print("\nretention: a charged call pruned after 90 days keeps its charge")
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("UPDATE calls SET started_at = now() - interval '100 days' WHERE provider_call_id = 'CALL-2'")
    kept = balance(urls.admin, ws)
    pruned = await call_records.prune_database(urls.agent)
    with psycopg.connect(urls.admin) as conn:
        orphan = conn.execute("SELECT count(*) FROM credit_ledger WHERE kind = 'call_charge' AND call_id IS NULL").fetchone()[0]
    check("the call goes, the ledger row stays (call_id emptied) and the balance does not move",
          pruned["calls_deleted"] >= 1 and orphan == 1 and balance(urls.admin, ws) == kept, (pruned, orphan))


def top_ups(urls) -> None:
    print("\n./deploy.sh add-credits refuses, changing nothing")
    for label, args in (("an amount that isn't one", ("abc", "x")), ("₹0", ("0", "x")),
                        ("over ₹1,00,000 at once", ("100001", "x")), ("no note", ("500", "  ")),
                        ("an address with no workspace", ("500", "x"))):
        email = "nobody@example.com" if "address" in label else OWNER
        try:
            add_credits.add(urls.admin, email, "", *args)
            check(f"refused: {label}", False)
        except add_credits.Refused:
            check(f"refused: {label}", True)
    check("paise are allowed: 499.50", add_credits.paise_of("499.50") == 49950 and add_credits.paise_of("₹1,250.5") == 125050)
    with psycopg.connect(urls.admin) as conn:
        row = conn.execute("SELECT actor, target, after FROM activity_log WHERE action = 'credits.added'"
                           " ORDER BY at LIMIT 1").fetchone()
    check("each top-up is in the workspace's Activity", row == ("Callvilo", "+₹500", "UPI ref 1234"), row)


def pages(urls, ids) -> None:
    ws = ids["workspace_id"]
    sender = FakeSender()
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE users SET phone = '+919800000001' WHERE id = %s", (ids["user_id"],))
        for phone, role in (("+919800000002", "viewer"), ("+919800000004", "manager")):
            user = admin.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (phone,)).fetchone()[0]
            admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", (ws, user, role))

    def app(credits_on: str = "1"):  # CREDITS=1: calls are charged, so the warnings are true
        return create_app(settings(urls.dashboard, CREDITS=credits_on), sender=sender,
                          mailer=DisabledMailer())  # emails: below

    print("\nthe Numbers & credits page")
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        text = client.get("/billing").text
        now = balance(urls.admin, ws)
        check("the balance, from the ledger", f'id="balance">{pricing.rupees(now)}<' in text, pricing.rupees(now))
        check("the sidebar shows the same balance", text.count(pricing.rupees(now)) >= 2)
        check("the ledger: top-ups, call charges and rent, newest first",
              all(w in text for w in ("Top-up", "Call", "Number rent", "UPI ref 5678", "-₹7.92", "+₹1,000"))
              and text.index("Number rent") < text.index("UPI ref 1234"))
        check("a call charge links to its conversation", '<a href="/conversations/' in text)
        check("the rates", "₹5 a minute" in text and "₹7 a minute" in text and "₹649 a month" in text)
        check("the number, with its next rent date", "+91 80000 00001" in text and "next rent" in text)
        only_rent = client.get("/billing", params={"kind": "number_rent"}).text
        check("filtered to rent: no top-ups", "Rent for" in only_rent and "UPI ref 1234" not in only_rent)
        tomorrow = (datetime.now(INDIA).date() + timedelta(days=1)).isoformat()
        future = client.get("/billing", params={"from": tomorrow}).text
        check("dates with nothing in them say so", "Nothing in these dates" in future)
        check("a date that isn't one is ignored", client.get("/billing", params={"from": "2026-13-45"}).status_code == 200)
        r = client.get("/billing.csv")
        rows = list(csv.reader(io.StringIO(r.text)))
        check("CSV of the ledger", r.status_code == 200 and rows[0][:3] == ["Date", "Time", "Type"]
              and len(rows) == 1 + len(ledger(urls.admin, ws)) and "attachment" in r.headers["content-disposition"],
              len(rows))
        check("its balance column ends at today's balance", rows[1][5] == f"{now / 100:.2f}", rows[1])

        leads_page = client.get("/leads").text
        check("Leads lists who called while there was no credit, as \"Missed – no credit\"",
              'chip-no_credit">Missed – no credit<' in leads_page, leads_page.count("no_credit"))

        print("\nlow credit")
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES"
                          " (%s, 'adjustment', %s, 'test: down to ₹80')", (ws, 8000 - now))
        home = client.get("/").text
        check("under ₹100: a banner on Home and the sidebar card goes amber",
              "Only ₹80 of credit left" in home and 'class="credits is-low"' in home and "running low" in home)
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES"
                          " (%s, 'adjustment', -8000, 'test: down to ₹0')", (ws,))
        home = client.get("/").text
        check("at ₹0: \"No credit left\", and that callers hear the busy line",
              "No credit left" in home and 'class="credits is-empty"' in home and "busy" in home)
        check("the balance card on the page too", 'stat-balance is-empty' in client.get("/billing").text)

    with TestClient(app(credits_on=""), follow_redirects=False) as manager:  # CREDITS off: still at ₹0
        sign_in(manager, sender, "9800000004")
        check("a manager sees money too", manager.get("/billing").status_code == 200
              and 'id="balance"' in manager.get("/billing").text)
        home, page = manager.get("/").text, manager.get("/billing").text
        check("CREDITS off, at ₹0: no \"No credit left\" and no busy line, because calls go through",
              "No credit left" not in home and "busy" not in home and 'class="credits is-free"' in home)
        check("and the sidebar and the page say calls aren't charged yet",
              "Calls aren’t charged yet" in home and "Calls aren’t charged yet" in page and "No credit left" not in page)

    with TestClient(app(), follow_redirects=False) as viewer:
        sign_in(viewer, sender, "9800000002")
        r = viewer.get("/billing")
        home = viewer.get("/").text
        check("a viewer: no balance, no ledger (403, saying who can)", r.status_code == 403
              and "Only owners and managers see credits" in r.text and 'id="balance"' not in r.text and "Top-up" not in r.text)
        check("no credits card or banner for a viewer", 'class="credits' not in home and "No credit left" not in home)
        check("nor the CSV", viewer.get("/billing.csv").status_code == 403)


async def emails(urls, ids) -> None:
    print("\nlow-credit emails (dashboard/credits.py, mailer.py)")
    ws = ids["workspace_id"]
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE users SET email = %s WHERE id = %s", (OWNER, ids["user_id"]))
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES"
                      " (%s, 'adjustment', 2000, 'test: ₹20')", (ws,))
    db = Database(urls.dashboard)
    await db.open()
    try:
        prices = pricing.load_pricing()
        off = await credits.send_alerts(db, DisabledMailer(), prices, "https://app.example")
        with psycopg.connect(urls.admin) as conn:
            claimed = conn.execute("SELECT count(*) FROM credit_alerts").fetchone()[0]
        check("email off: nothing sent, and nothing claimed as sent", off == 0 and claimed == 0)
        mailer = PrintMailer()
        today = datetime(2026, 12, 10, 10, tzinfo=INDIA)
        sent = await credits.send_alerts(db, mailer, prices, "https://app.example", now=today)
        check("₹20 is under both ₹100 and ₹25: one email to the owner, for the lower",
              sent == 1 and mailer.sent[0][0] == OWNER and "only ₹20 of credit left" in mailer.sent[0][1]
              and "under ₹25" in mailer.sent[0][2], mailer.sent)
        check("it links to Numbers & credits", "https://app.example/billing" in mailer.sent[0][2])
        again = await credits.send_alerts(db, mailer, prices, "https://app.example", now=today + timedelta(hours=3))
        check("once a day: the second look the same day sends nothing", again == 0 and len(mailer.sent) == 1)
        tomorrow = await credits.send_alerts(db, mailer, prices, "https://app.example", now=today + timedelta(days=1))
        check("the next day, if still low, once more", tomorrow == 1 and len(mailer.sent) == 2)
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            other = admin.execute("INSERT INTO workspaces (name) VALUES ('Never Topped Up') RETURNING id").fetchone()[0]
        none = await credits.send_alerts(db, mailer, prices, "https://app.example", now=today + timedelta(days=2))
        with psycopg.connect(urls.admin) as conn:
            mine = conn.execute("SELECT count(*) FROM credit_alerts WHERE workspace_id = %s", (other,)).fetchone()[0]
        check("a workspace that never had credit is not emailed", mine == 0 and none == 1)
    finally:
        await db.close()


async def trial(urls) -> None:
    print("\na new workspace's trial credit (pricing.json trial_credit_paise)")
    db = Database(urls.dashboard)
    await db.open()
    with tempfile.TemporaryDirectory() as tmp:
        raw = json.loads(pricing.PRICING_FILE.read_text())
        path = Path(tmp) / "pricing.json"
        try:
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                users = [admin.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (p,)).fetchone()[0]
                         for p in ("+919800000011", "+919800000012")]
            path.write_text(json.dumps({**raw, "trial_credit_paise": 0}))
            onboarding.load_pricing = lambda: pricing.load_pricing(path)
            none = await onboarding.ensure_workspace(db, users[0], "No Trial")
            path.write_text(json.dumps({**raw, "trial_credit_paise": 5000}))
            os.utime(path, (time.time() + 5, time.time() + 5))
            some = await onboarding.ensure_workspace(db, users[1], "With Trial")
            check("₹0 (the default): no row at all", ledger(urls.admin, none) == [])
            check("₹50 set: the new workspace starts with it", ledger(urls.admin, some) == [
                ("adjustment", 5000, "trial", "Free trial credit")], ledger(urls.admin, some))
            async with db.workspace(some, users[1]) as q:
                twice = await credits.start_trial(q, pricing.load_pricing(path))
            check("only once per workspace", twice is False and balance(urls.admin, some) == 5000)
        finally:
            onboarding.load_pricing = pricing.load_pricing
            await db.close()


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        settings_ = load_settings()
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email=OWNER, number=NUMBER)
        asyncio.run(routing_and_charges(urls, ids, settings_, load_employee(settings_, "default")))
        top_ups(urls)
        pages(urls, ids)
        asyncio.run(emails(urls, ids))
        asyncio.run(trial(urls))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
