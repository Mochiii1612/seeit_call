"""Knowledge you can trust (AI Employee 2.0, phase 2; voice_agent/prices.py, dashboard/knowledge_health.py,
migrations/0076), over HTTP against a throwaway database. Covered:
- the price rule (say / ranges / team), for the business or one employee, as the prompt's "# Prices" section;
- with "team", the facts that state a price left out of the published version;
- a fact's topic, its valid-until day (left out once past) and "Mark checked";
- the Knowledge health card;
- questions from calls answered as FAQ facts or dismissed, and a price question noted by the phone agent;
- only an owner or a manager changes any of it, and never another business's.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_knowledge.py
"""

import tempfile
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import compose, knowledge_health  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402
from voice_agent import prices  # noqa: E402
from voice_agent.call_records import record_from  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def pure() -> None:
    print("prices")
    facts = [("", "The price is 1000 for a team.", True), ("", "Cleaning costs ₹800.", True),
             ("", "Up to Rs 6 Lakh of loan.", True), ("", "Course fee: 15,000/-", True), ("prices", "Ask us.", True),
             ("", "EMI from 2,500 a month.", True), ("", "Cost-effective rooftop solar for homes.", False),
             ("", "Up to 300 units of electricity a month.", False), ("", "Open 9 to 6, Monday to Saturday.", False),
             ("", "Rated 4.8 by 500 customers.", False), ("", "The cost depends on the system's size.", False)]
    bad = [t for topic, t, want in facts if prices.is_price_fact(topic, t) != want]
    check("a fact states a price: an amount in rupees, a price word by a number, or filed under Prices", not bad, bad)
    asked = [("what is the fee", True), ("ఫీజు ఎంత", True), ("how much is it", True), ("फीस कितनी है", True),
             ("when does the batch start", False), ("where are you", False)]
    bad = [q for q, want in asked if prices.asked_price(q) != want]
    check("a caller asked the price, in English, Telugu or Hindi", not bad, bad)
    check("the rule: its own, else the business's, else say", (prices.policy_of("team", "say"), prices.policy_of("", "ranges"),
          prices.policy_of("", None), prices.policy_of("odd", "odd")) == ("team", "ranges", "say", "say"))
    check("every rule has a name, a hint and the prompt's words", all(
          prices.NAMES.get(p) and prices.HINTS.get(p) and prices.RULES.get(p) for p in prices.POLICIES))

    print("\nwhich facts reach calls")
    today = date(2026, 12, 29)
    f = lambda **kw: {"enabled": True, "topic": "", "text": "Open 9 to 6.", "expires_on": None, **kw}  # noqa: E731
    states = [knowledge_health.fact_state(f(), "say", today), knowledge_health.fact_state(f(enabled=False), "say", today),
              knowledge_health.fact_state(f(expires_on=today - timedelta(days=1)), "say", today),
              knowledge_health.fact_state(f(expires_on=today), "say", today),
              knowledge_health.fact_state(f(text="Cleaning costs ₹800."), "say", today),
              knowledge_health.fact_state(f(text="Cleaning costs ₹800."), "team", today)]
    check("on, off, past its day, its last day, a price (say), a price (team)",
          states == ["", "off", "expired", "", "", "price"], states)
    now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
    rows = [f(topic="services", verified_at=now), f(text="Cleaning costs ₹800.", topic="prices"),
            f(expires_on=today - timedelta(days=3)), f(expires_on=today + timedelta(days=5), verified_at=now),
            f(flagged=True, verified_at=now - timedelta(days=400))]
    card = knowledge_health.health(rows, [{"kind": "website", "status": "failed", "error": "No answer"}], 2, 1, "team",
                                   today, now, "e1")
    keys = {i["key"]: i for i in card["items"]}
    check("the health card: facts on calls, to check, past their day, expiring, prices kept off, questions, the site",
          {"used", "flagged", "unchecked", "expired", "expiring", "price", "questions", "price_questions", "website"}
          <= keys.keys() and keys["used"]["text"].startswith("3 of 5"), list(keys))
    check("  each links to its place on the Knowledge tab", all(i["href"].startswith("/employees/e1?tab=knowledge#")
                                                             for i in card["items"]))
    check("  and counts what needs a look", card["todo"] == sum(1 for i in card["items"] if i["tone"] != "ok"))
    clean = knowledge_health.health([f(topic=t, verified_at=now) for t in ("services", "hours", "location")], [], 0, 0,
                                    "say", today, now, "e1")
    check("  nothing to look at when all is in order", clean["todo"] == 0, clean)

    print("\nthe phone agent notes a price question")
    call = {"id": "CALL-P", "from": "+919800000001", "to": "+918000000001", "started": 1000.0, "turns": [
        {"at": 1003.0, "transcript": "What is the fee for Java?", "reply": "Our team will explain the fee."},
        {"at": 1010.0, "transcript": "How much is it roughly?", "reply": "The team will call you."},
        {"at": 1020.0, "transcript": "Do you have hostel?", "reply": "I'm not sure.",
         "guards": ["the AI said it doesn't have that fact"]}]}
    team = record_from(call, provider="vobiz", greeting="Hello.", language="en", end_reason="", price_team=True)
    say = record_from(call, provider="vobiz", greeting="Hello.", language="en", end_reason="")
    check("never says prices: the first price question noted for the team, once a call",
          [q[3] if len(q) > 3 else "" for q in team.questions] == ["price", ""] and team.questions[0][1].startswith("What"),
          team.questions)
    check("says prices: only the question it couldn't answer", [len(q) for q in say.questions] == [3], say.questions)


def hire(client: TestClient, urls) -> str:
    r = post(client, "/hire/new", {"words": WORDS, "website": ""})
    eid = r.headers["location"].split("/")[2]
    wait_for_review(client, eid)
    ready_to_go_live(urls.admin, eid)
    form = {"name": "Asha", "business_name": "Example Solar", "city": "Sampletown", "opening_line":
            "Namaskaram, Example Solar nundi Asha. Meeku ela help cheyagalanu?", "voice": "priya",
            "lang_te": "1", "lang_en": "1", "primary": "te", "unknown_action": "message"}
    post(client, f"/hire/{eid}/review", {**form, "action": "next"})
    post(client, f"/hire/{eid}/advance", {"to": "number"})
    post(client, f"/hire/{eid}/number", {"option": "later"})
    post(client, f"/hire/{eid}/publish", {})
    return eid


def latest(urls, eid):
    return db(urls, "SELECT n, system_prompt, settings, fact_ids FROM employee_versions WHERE employee_id = %s"
                    " ORDER BY n DESC LIMIT 1", eid)[0]


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app():
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   NUMBERS="0", HIRE_V2="1", NUMBER_REQUESTS="0"), sender=sender, fetch=fixture_fetch)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000051")
        eid = hire(client, urls)
        page = f"/employees/{eid}"
        tab = f"{page}?tab=knowledge"
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        n, prompt, s, ids = latest(urls, eid)
        check("published: version 1 says prices as its facts give them (# Prices, say)", n == 1
              and f"# Prices\n{prices.RULES['say']}" in prompt and s["price_policy"] == "say", n)

        print("\nthe Knowledge tab")
        db(urls, "INSERT INTO facts (workspace_id, employee_id, text, position) VALUES (%s, %s, %s, 50), (%s, %s, %s, 51)",
           ws, eid, "A 3 kW home system costs ₹1,85,000 before the subsidy.", ws, eid, "Free maintenance in December.")
        price_id, offer_id = [r[0] for r in db(urls, "SELECT id FROM facts WHERE employee_id = %s AND position IN (50, 51)"
                                                     " ORDER BY position", eid)]
        text = client.get(tab).text
        check("Knowledge health, Prices, and each fact's topic, valid-until day and Mark checked",
              all(w in text for w in ("Knowledge health", 'id="prices"', f'name="topic_{price_id}"',
                                      f'name="until_{price_id}"', 'name="check"')))

        facts = db(urls, "SELECT id, text, enabled FROM facts WHERE employee_id = %s", eid)
        form = {f"text_{i}": t for i, t, _ in facts} | {f"on_{i}": "1" for i, _, on in facts if on}
        yesterday = (knowledge_health.today() - timedelta(days=1)).isoformat()
        post(client, f"{page}/facts", {**form, f"topic_{price_id}": "prices", f"until_{offer_id}": yesterday,
                                       f"topic_{offer_id}": "nonsense"})
        check("a topic and a valid-until day saved; a topic it doesn't know is ignored", db(
              urls, "SELECT topic, expires_on FROM facts WHERE id = %s", offer_id)[0] == ("", date.fromisoformat(yesterday))
              and db(urls, "SELECT topic FROM facts WHERE id = %s", price_id)[0][0] == "prices")
        post(client, f"{page}/facts", {**form, "check": str(price_id)})
        check("Mark checked: when and by whom", db(urls, "SELECT verified_at IS NOT NULL, verified_by IS NOT NULL FROM facts"
                                                        " WHERE id = %s", price_id)[0] == (True, True))
        post(client, f"{page}/facts", {**form, f"text_{price_id}": "A 3 kW home system costs ₹1,90,000 before the subsidy."})
        check("  a changed text needs checking again", db(urls, "SELECT verified_at FROM facts WHERE id = %s",
                                                           price_id)[0][0] is None)
        post(client, f"{page}/facts", {**form, "check": "all"})
        check("  Mark all checked: every fact switched on", db(urls, "SELECT count(*) FROM facts WHERE employee_id = %s"
                                                                     " AND enabled AND verified_at IS NULL", eid)[0][0] == 0)
        text = client.get(tab).text
        check("the expired fact says it is left out of calls", "Past its valid-until day: left out of calls" in text)

        print("\nthe price rule")
        r = post(client, f"{page}/prices", {"own": "team", "business": "say"})
        check("Asha never says a price", r.status_code == 303 and "prices=saved" in r.headers["location"] and db(
              urls, "SELECT price_policy FROM employees WHERE id = %s", eid)[0][0] == "team", r.headers.get("location"))
        text = client.get(tab).text
        check("  its price fact is marked kept off calls", "Has a price: kept off calls (your price rule)" in text)
        r = post(client, f"{page}/prices", {"own": "free", "business": "say"})
        check("  a rule it doesn't know: refused", "error=" in r.headers["location"])
        r = post(client, f"{page}/publish", {"tab": "knowledge"})
        n, prompt, s, ids = latest(urls, eid)
        check("published: # Prices says never a price, and neither the price fact nor the expired one is in it",
              n == 2 and f"# Prices\n{prices.RULES['team']}" in prompt and s["price_policy"] == "team"
              and price_id not in ids and offer_id not in ids and ids, (n, len(ids)))
        draft = client.get(f"{page}?tab=instructions&view=draft").text
        check("  the Instructions tab's preview leaves them out too", "1,90,000" not in draft and "Free maintenance" not in draft)
        post(client, f"{page}/prices", {"own": "", "business": "ranges"})
        check("the business's rule: every employee that follows it has a change to publish",
              db(urls, "SELECT price_policy FROM workspaces WHERE id = %s", ws)[0][0] == "ranges"
              and "You have unpublished changes" in client.get(f"{page}?tab=overview").text)
        post(client, f"{page}/publish", {"tab": "knowledge"})
        n, prompt, s, ids = latest(urls, eid)
        check("  published: ranges, and the price fact is back", f"# Prices\n{prices.RULES['ranges']}" in prompt
              and price_id in ids and offer_id not in ids)
        check("  each change in the activity log", db(urls, "SELECT count(*) FROM activity_log WHERE workspace_id = %s AND"
                                                          " action IN ('employee.prices', 'business.prices')", ws)[0][0] == 3)

        print("\nquestions from calls")
        db(urls, "INSERT INTO unanswered_questions (workspace_id, employee_id, question, language) VALUES"
                 " (%s, %s, 'Do you install on tin sheet roofs?', 'en'), (%s, %s, 'Can you install on a tin sheet roof?', 'en'),"
                 " (%s, %s, 'Do you help with net metering?', 'en')", ws, eid, ws, eid, ws, eid)
        db(urls, "INSERT INTO unanswered_questions (workspace_id, employee_id, question, language, kind) VALUES"
                 " (%s, %s, 'How much for 5 kW?', 'en', 'price')", ws, eid)
        text = client.get(tab).text
        check("Asked on calls: alike questions together (asked 2 times), and the price question for the team",
              "Asked on calls" in text and "asked 2 times" in text and "for your team to call back" in text)
        check("  and on the health card", "questions from calls with no answer yet" in text and "asked the price" in text)
        tin = [r[0] for r in db(urls, "SELECT id FROM unanswered_questions WHERE question ILIKE '%%tin sheet%%'")]
        r = post(client, f"{page}/questions", {"questions": " ".join(map(str, tin)), "question": "Do you install on tin sheet roofs?",
                                                "answer": "Yes, we install on tin sheet roofs with special clamps."})
        fact = db(urls, "SELECT topic, source_kind, keywords, verified_at IS NOT NULL FROM facts WHERE employee_id = %s"
                        " AND text LIKE 'Yes, we install on tin%%'", eid)
        check("an answer: an FAQ fact, checked, with the question's words to find it by", "questions=answered" in r.headers["location"]
              and fact and fact[0][0] == "faq" and fact[0][1] == "answer" and "tin" in fact[0][2] and fact[0][3], fact)
        check("  both wordings answered", db(urls, "SELECT count(*) FROM unanswered_questions WHERE id = ANY(%s)"
                                                   " AND resolved_fact_id IS NOT NULL", tin)[0][0] == 2)
        price_q = db(urls, "SELECT id FROM unanswered_questions WHERE kind = 'price'")[0][0]
        r = post(client, f"{page}/questions", {"questions": str(price_q), "action": "dismiss"})
        check("Called back: the price question is closed", "questions=dismissed" in r.headers["location"] and db(
              urls, "SELECT dismissed FROM unanswered_questions WHERE id = %s", price_q)[0][0])
        net = db(urls, "SELECT id FROM unanswered_questions WHERE question LIKE '%%net metering%%'")[0][0]
        owner = dict(client.cookies)

    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000052') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer') RETURNING 1", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000052")
        print("\na viewer")
        text = client.get(tab).text
        check("sees the health card and the price rule, with nothing to change",
              "Knowledge health" in text and 'name="own"' in text and "disabled" in text and 'value="dismiss"' not in text)
        r = post(client, f"{page}/prices", {"own": "say", "business": "say"})
        check("  can't change the price rule", r.status_code == 403 and db(
              urls, "SELECT price_policy FROM workspaces WHERE id = %s", ws)[0][0] == "ranges")
        r = post(client, f"{page}/questions", {"questions": str(net), "action": "dismiss"})
        check("  nor close a question", r.status_code == 403)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000053")
        print("\nsomeone from another business")
        post(client, "/hire/new", {"words": WORDS, "website": ""})
        post(client, f"{page}/questions", {"questions": str(net), "action": "dismiss"})
        post(client, f"{page}/prices", {"own": "say", "business": "team"})
        check("can't close Asha's questions or change her price rule", not db(
              urls, "SELECT dismissed FROM unanswered_questions WHERE id = %s", net)[0][0]
              and db(urls, "SELECT price_policy FROM employees WHERE id = %s", eid)[0][0] == ""
              and db(urls, "SELECT price_policy FROM workspaces WHERE id = %s", ws)[0][0] == "ranges")
        check("  nor see her Knowledge tab", client.get(tab).status_code == 404)

    with TestClient(app(), follow_redirects=False, cookies=owner) as client:
        r = post(client, f"{page}/questions", {"questions": str(net), "action": "dismiss"})
        check("\nthe owner: Not needed closes it", db(urls, "SELECT dismissed FROM unanswered_questions WHERE id = %s",
                                                      net)[0][0])
    check("compose's docstring names # Prices", "# Prices" in compose.__doc__)


def main() -> None:
    pure()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
