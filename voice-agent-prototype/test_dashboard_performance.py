"""The dashboard's Phase 4 page: Performance. Its numbers for a period and an employee, calls
per day, how calls ended, the questions it couldn't answer (grouped, with "Add the answer"),
the busiest hours, costs for owners and managers only, and the empty states. Drives the real
app over HTTP against a throwaway database, with calls written the way the agent writes them
(voice_agent/call_records.py). Needs the laptop's Postgres (dev/compose.yaml). No network, no
API key.

    python test_dashboard_performance.py
"""

import asyncio
import json
import os
import re
import sys
import tempfile
import warnings
from datetime import date, datetime, time, timedelta
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import import_employee, performance  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_leads import RATES  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_cost, call_records  # noqa: E402
from voice_agent.call_records import Route, record_from  # noqa: E402

failures = 0
NUMBER = "+918000000001"
IST = ZoneInfo("Asia/Kolkata")
TODAY = datetime.now(IST).date()
NO_FACT = "said it doesn't have that fact"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def at(days_ago: int, hour: int, minute: int = 0) -> float:
    return datetime.combine(TODAY - timedelta(days=days_ago), time(hour, minute), IST).timestamp()


def call(cid: str, start: float, seconds: int, turns: list, details: dict | None = None) -> dict:
    """An ops record: each turn (question, reply, total_ms or None, unanswered?) 10 s apart."""
    return {"id": cid, "caller": "+919800000" + cid[-3:], "callee": NUMBER, "started": start, "ended": start + seconds,
            "turns": [{"at": start + 5 + 10 * i, "transcript": q, "language": "en", "reply": reply,
                       "timings": {"total_ms": ms} if ms else {}, "guards": [NO_FACT] if unanswered else []}
                      for i, (q, reply, ms, unanswered) in enumerate(turns)],
            "details": [{"key": k, "label": k, "value": v, "check": c} for k, (v, c) in (details or {}).items()]}


# (record, outcome, employee: "a" the imported one, "b" the second)
CALLS = [
    (call("CALL-101", at(0, 10, 0), 120, [("Do you give EMI or a solar loan?", "I don't have that.", 800, True),
                                          ("Okay, Saturday then", "Good.", 1200, False)],
          {"name": ("Asha Rao", "confirmed")}), "booked", "a"),
    (call("CALL-102", at(0, 10, 40), 60, [("Is there EMI on a solar loan", "I don't know that.", 1000, True)],
          {"name": ("Vinod", "unconfirmed")}), "call_back", "a"),
    (call("CALL-103", at(2, 18, 15), 30, [("Which panel brand do you use?", "I don't have that.", 3000, True)],
          {"name": ("Ravi", "unconfirmed")}), "just_asking", "a"),
    (call("CALL-104", at(2, 18, 50), 90, [("Do you give EMI for solar loans", "I don't have that.", 600, True)]),
     "not_interested", "a"),
    (call("CALL-105", at(5, 11, 5), 300, [("Which brand of panels do you use?", "Not sure.", None, True)],
          {"name": ("Kala", "confirmed")}), "booked", "b"),
    (call("CALL-106", at(20, 9, 0), 45, [("Is this the gas agency?", "No, this is Example Solar.", 900, False)]),
     "wrong_number", "a"),
]


def unit() -> None:
    print("periods and question groups")
    p, error = performance.period_of("custom", "2026-12-05", "2026-12-01", date(2026, 12, 9))
    check("custom dates the wrong way round are swapped", (p.first, p.last, error) == (date(2026, 12, 1), date(2026, 12, 5), ""))
    p, error = performance.period_of("custom", "2026-01-01", "2027-03-01", date(2026, 12, 9))
    check("custom dates end today at the latest, and cover at most 92 days",
          p.last == date(2026, 12, 9) and p.days == performance.MAX_DAYS and "92 days" in error, (p, error))
    p, error = performance.period_of("custom", "soon", "", date(2026, 12, 9))
    check("unreadable dates: the last 7 days, and a message", p.key == "7d" and error, (p, error))
    check("today is one day", performance.period_of("today", "", "", date(2026, 12, 9))[0].days == 1)
    same = [("Do you give EMI or a solar loan?", "Is there EMI on a solar loan"),
            ("Which panel brand do you use?", "which BRAND of panels do you use"),
            ("Do you install in Old Town?", "Do you install in Old Twon?"),
            ("మీరు EMI ఇస్తారా?", "మీరు EMI ఇస్తారా")]
    for a, b in same:
        check(f"{a!r} and {b!r} are counted together", performance.similar(performance.words(a), performance.words(b)))
    for a, b in [("Do you give EMI or a solar loan?", "Which panel brand do you use?"),
                 ("What is the price?", "What is the warranty?"), ("Do you install in Old Town?", "Do you install inverters?")]:
        check(f"{a!r} and {b!r} are not", not performance.similar(performance.words(a), performance.words(b)))
    check("a Telugu word keeps its vowel signs", performance.words("ఇస్తారా?") == ("ఇస్తారా",), performance.words("ఇస్తారా?"))
    check("the chart's scale", [performance.nice_ceiling(v) for v in (0, 3, 6, 18, 26, 240)] == [1, 3, 10, 20, 50, 250])
    up, down, missed = performance.percent_change(19, 16), performance.percent_change(4, 5), performance.percent_change(2, 5, True)
    check("Home's cards: +19% up and good, −20% down and bad, fewer missed is good, nothing before is no comparison",
          (up["text"], up["good"], down["text"], down["good"], missed["text"], missed["good"]) == ("+19%", True, "−20%", False, "−60%", True)
          and performance.percent_change(3, 0) is None and performance.percent_change(5, 5)["text"] == "No change")


def numbers(text: str) -> dict:
    labels = re.findall(r'class="stat-label">([^<]+)</span>.*?<span class="stat-value">([^<]+)</span>', text, re.S)
    return {k: unescape(v) for k, v in labels}


def pages(urls, root: Path, ids: dict, emp_b) -> None:
    sender = FakeSender()
    rates = root / "rates.json"
    rates.write_text(json.dumps(RATES))
    call_cost.RATES_FILE = rates
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE users SET phone = '+919800000001' WHERE id = %s", (ids["user_id"],))
        viewer = admin.execute("INSERT INTO users (phone) VALUES ('+919800000002') RETURNING id").fetchone()[0]
        admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')",
                      (ids["workspace_id"], viewer))
        call_ids = {r[0]: r[1] for r in admin.execute("SELECT provider_call_id, id FROM calls")}
        for cid, minutes in (("CALL-101", 2), ("CALL-102", 1)):
            admin.execute("INSERT INTO usage_log (workspace_id, call_id, kind, model, billed_minutes, ok)"
                          " VALUES (%s, %s, 'call_line', 'vobiz', %s, true)", (ids["workspace_id"], call_ids[cid], minutes))
        admin.execute("INSERT INTO usage_log (workspace_id, call_id, kind, model, audio_seconds, ok)"
                      " VALUES (%s, %s, 'call_stt', 'sarvam:saaras:v4', 120, true)", (ids["workspace_id"], call_ids["CALL-101"]))
        for cid, paise in (("CALL-101", 1000), ("CALL-102", 500)):  # what they were charged (CREDITS on)
            admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, note, actor)"
                          " VALUES (%s, 'call_charge', %s, %s, 'Call', 'agent')", (ids["workspace_id"], -paise, call_ids[cid]))
        name_a = admin.execute("SELECT name FROM employees WHERE id = %s", (ids["employee_id"],)).fetchone()[0]
    app = lambda: create_app(settings(urls.dashboard), sender=sender)  # noqa: E731

    with TestClient(app(), follow_redirects=False) as owner:
        sign_in(owner, sender, "9800000001")
        print("\nPerformance, the last 7 days, all employees (the owner)")
        r = owner.get("/performance")
        text = r.text
        check("the page, under Performance in the sidebar, no longer 'not built yet'",
              r.status_code == 200 and 'href="/performance" aria-current="page"' in text and "Not built yet" not in text)
        got = numbers(text)
        check("calls 5, leads 3, conversion 60%, average 2 min, cost, median reply 1.0 s",
              got == {"Calls answered": "5", "Leads created": "3", "Conversion": "60%", "Average call": "2 min 0 s",
                      "Average charge per call": "₹7.50", "Reply speed": "1.0 s"}, got)
        check("the charge's note: what it covers, never our cost", "₹15.00 for 2 calls; 3 not charged" in text
              and "Average cost per call" not in text and "cost-per-call" not in text, text[text.find("charge-per-call"):][:400])
        check("about 0.7 calls a day", "About 0.7 a day" in text)
        check("calls per day: today's bar has 2 calls, both leads", 'title="' + performance.day_label(TODAY) + ': 2 calls, 2 became leads"' in text)
        check("every day of the period has a bar, the table too",
              text.count('class="bar-col" title=') == 7 + 24 and "<td>" + performance.day_label(TODAY - timedelta(days=6)) + "</td>" in text)
        panel = lambda page, key: page[page.index(f'id="{key}"'):][:page[page.index(f'id="{key}"'):].index("</section>")]  # noqa: E731
        ended = dict(re.findall(r'<span class="outcome-row"><span>([^<]+)</span><span class="outcome-n">(\d+)',
                                panel(text, "ended")))
        check("how calls ended", ended == {"Booked": "2", "Call back": "1", "Just asking": "1", "Not interested": "1",
                                           "Wrong number": "0"}, ended)
        check("busiest hour, in the workspace's time zone: 10 am (2 calls; 6 pm has 2 too, later)",
              "Most calls: 10 am – 11 am (2)" in text and "<td>6 pm – 7 pm</td><td>2</td>" in text)
        gaps = re.findall(r'<span class="gap-q">([^<]+)(?:<span class="gap-who">([^<]+)</span>)?</span>\s*'
                          r'<span class="gap-n">Asked (\d+) time', text)
        check("questions: the three about EMI counted together, the panel brand once per employee",
              [(unescape(q), who, n) for q, who, n in gaps] == [
                  ("Is there EMI on a solar loan", f"Asked of {name_a}", "3"),  # each asked once: the newest wording
                  ("Which panel brand do you use?", f"Asked of {name_a}", "1"),
                  ("Which brand of panels do you use?", "Asked of Kiran", "1")], gaps)
        check("'Add the answer' on each", text.count("Add the answer</summary>") == 3)
        check("no inline style anywhere (the Content-Security-Policy refuses it)", 'style="' not in text)
        funnel = dict(re.findall(r'<span class="outcome-row"><span>([^<]+)</span><span class="outcome-n">(\d+)',
                                 panel(text, "funnel")))
        check("from call to booking: 5 calls, 3 leads, 2 booked", funnel.get("Calls answered") == "5"
              and funnel.get("Became leads") == "3" and funnel.get("Booked") == "2", funnel)
        langs = dict(re.findall(r'<span class="outcome-row"><span>([^<]+)</span><span class="outcome-n">(\d+)',
                                panel(text, "langs")))
        check("languages callers spoke add up to the calls", sum(int(n) for n in langs.values()) == 5, langs)
        board = panel(text, "leaderboard")
        check("the leaderboard: both employees, the busier first, with what they were charged for the owner",
              board.index(name_a) < board.index("Kiran") and "<th scope=\"col\" class=\"num\">Charged</th>" in board
              and "₹15.00" in board and ">Cost<" not in board
              and "employee=" + str(emp_b) in board, board[:0])
        check("compared with the 7 days before: none then, so +5", "▲ +5</span> <span class=\"delta-note\">vs the 7 days before" in text)
        check("the live line", "in the last hour" in text and "in the last 24 hours" in text)
        check("the period tabs, 90 days among them", 'href="/performance?period=90d"' in text
              and 'href="/performance?period=7d" aria-current="page"' in text)

        print("\nfilters")
        kiran = numbers(owner.get("/performance", params={"employee": str(emp_b)}).text)
        check("one employee: Kiran's call only", kiran["Calls answered"] == "1" and kiran["Conversion"] == "100%", kiran)
        k_text = owner.get("/performance", params={"employee": str(emp_b)}).text
        check("its questions under its name", "Questions Kiran couldn't answer" in k_text and "Asked of" not in k_text)
        check("an employee of another workspace or nonsense: all employees",
              numbers(owner.get("/performance", params={"employee": "nope"}).text)["Calls answered"] == "5")
        today = numbers(owner.get("/performance", params={"period": "today"}).text)
        check("today: 2 calls", today["Calls answered"] == "2" and today["Leads created"] == "2", today)
        check("90 days: the 6 calls too", numbers(owner.get("/performance", params={"period": "90d"}).text)[
            "Calls answered"] == "6")
        month = owner.get("/performance", params={"period": "30d"}).text
        check("30 days: 6 calls, the wrong number among them",
              numbers(month)["Calls answered"] == "6" and '<span>Wrong number</span><span class="outcome-n">1' in month)
        day20 = (TODAY - timedelta(days=20)).isoformat()
        custom = owner.get("/performance", params={"period": "custom", "from": day20, "to": day20}).text
        check("custom dates: that day's one call", numbers(custom)["Calls answered"] == "1"
              and 'name="from" value="' + day20 + '"' in custom)
        bad = owner.get("/performance", params={"period": "custom", "from": "x"}).text
        check("bad dates: a message, and the last 7 days", "Pick both a start and an end date." in bad
              and numbers(bad)["Calls answered"] == "5")
        quiet = owner.get("/performance", params={"employee": str(emp_b), "period": "today"}).text
        check("no calls in the period: says so, and offers 30 days",
              "No calls today" in quiet and "period=30d&amp;employee=" in quiet and "Calls per day" not in quiet)

        print("\nAdd the answer")
        emi = re.search(r'name="employee" value="([^"]+)">\s*<input type="hidden" name="questions" value="([^"]+)">', text)
        employee_a, emi_ids = emi.group(1), emi.group(2).split()
        check("the form names the employee and the group's three questions",
              employee_a == str(ids["employee_id"]) and len(emi_ids) == 3, emi.groups())
        with psycopg.connect(urls.admin) as conn:
            kiran_q = str(conn.execute("SELECT id FROM unanswered_questions WHERE employee_id = %s", (emp_b,)).fetchone()[0])
        r = post(owner, "/performance/answer", {"employee": employee_a, "questions": " ".join(emi_ids + [kiran_q]),
                                                "answer": "We offer EMI through partner banks, from 12 to 60 months.",
                                                "back": "/performance?period=7d"})
        check("adds it and comes back to the same view", r.status_code == 303 and r.headers["location"].startswith(
            "/performance?period=7d&answered=" + employee_a), r.headers.get("location"))
        with psycopg.connect(urls.admin) as conn:
            fact = conn.execute("SELECT id, text, enabled FROM facts WHERE employee_id = %s AND text LIKE 'We offer EMI%%'",
                                (ids["employee_id"],)).fetchone()
            resolved = conn.execute("SELECT employee_id, resolved_fact_id FROM unanswered_questions").fetchall()
            logged = conn.execute("SELECT action, target FROM activity_log ORDER BY at DESC LIMIT 1").fetchone()
        check("a fact on that employee", fact is not None and fact[2], fact)
        check("its three questions answered by it; another employee's question untouched",
              sorted(str(e) == employee_a and f == fact[0] for e, f in resolved) == [False, False, True, True, True]
              and all(f is None for e, f in resolved if e == emp_b), resolved)
        check("in the activity log", logged == ("employee.edited", f"{name_a}: knowledge"), logged)
        after = owner.get(r.headers["location"].split("#")[0]).text
        check("the page says so, and that it needs publishing",
              f"Added to {name_a}'s knowledge. Calls use it once you publish" in after
              and f'/employees/{employee_a}?tab=knowledge">Publish changes' in after)
        check("the EMI questions are gone from the list", "EMI on a solar loan" not in after and "Which panel brand" in after)
        r = post(owner, "/performance/answer", {"employee": employee_a, "questions": "", "answer": "no",
                                                "back": "https://example.com/"})
        check("too short an answer: refused, back on Performance (not another site) with why",
              r.status_code == 303 and r.headers["location"].startswith("/performance?error="), r.headers.get("location"))
        check("the employee page shows the change waiting to be published",
              "You have changes that aren't live yet" in owner.get(f"/employees/{employee_a}?tab=knowledge").text)

    with TestClient(app(), follow_redirects=False) as viewing:
        sign_in(viewing, sender, "9800000002")
        print("\na viewer")
        text = viewing.get("/performance").text
        got = numbers(text)
        check("sees the numbers but not the charges", "Average charge per call" not in got and got["Calls answered"] == "5", got)
        check("and no 'Add the answer'", "Add the answer" not in text and "Which panel brand" in text)
        check("may not add one", post(viewing, "/performance/answer", {"employee": str(ids["employee_id"]),
                                                                       "answer": "Something true to say."}).status_code == 403)

    with TestClient(app(), follow_redirects=False) as newcomer:
        sign_in(newcomer, sender, "9800000003")  # their own, empty workspace
        print("\na new workspace")
        text = newcomer.get("/performance").text
        check("nothing yet: how to get started, no filters or numbers",
              "Nothing to show yet" in text and 'href="/hire"' in text and "stat-value" not in text
              and "data-perf-filters" not in text and "EMI" not in text)
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            ws = admin.execute("SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                               " WHERE u.phone = '+919800000003'").fetchone()[0]
            admin.execute("INSERT INTO employees (workspace_id, name) VALUES (%s, 'Nila')", (ws,))
        text = newcomer.get("/performance").text
        check("an employee, no calls yet: says what will show", "No calls yet" in text and "When Nila answers" in text)


def main() -> None:
    unit()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        example_employee(root / "employees")
        os.environ["EMPLOYEES_DIR"] = str(root / "employees")
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="owner@example.com",
                                   number=NUMBER)
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            emp_b = admin.execute("INSERT INTO employees (workspace_id, name) VALUES (%s, 'Kiran') RETURNING id",
                                  (ids["workspace_id"],)).fetchone()[0]
        for record, outcome, who in CALLS:
            route = Route(ids["workspace_id"], ids["phone_number_id"], emp_b) if who == "b" else None
            said = asyncio.run(call_records.write(urls.agent, record_from(
                record, provider="vobiz", greeting="Hello, this is Example Solar.", language="en",
                end_reason="hung up", summary="", outcome=outcome, route=route)))
            assert said.startswith("written"), said
        pages(urls, root, ids, emp_b)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
