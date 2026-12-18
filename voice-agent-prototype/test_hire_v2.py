"""Hire flow v2 over HTTP against a throwaway database: describe the business (and a website),
the drafting page, the review (facts beside their sources, "needs your answer", who it is),
redoing the draft, and Go live; viewers and other workspaces kept out.

The rule checked on every draft that reaches the database: every number in a fact is in the
owner's words or the website (test_grounding.py checks the guard on its own).

No network, no API key, no paid request: the website is test_dashboard_hire's fixture, the
assistant is the stand-in (ASSISTANT=fake, the rules), off, or a fixed reply in place of the
model. Needs the laptop's Postgres (dev/compose.yaml).

    python test_hire_v2.py
"""

import dataclasses
import json
import re
import sys
import tempfile
import time
import warnings
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import assistant, drafting, grounding, knowledge  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import EXAMPLES, create_app, guided_words  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import PAGES, fixture_fetch  # noqa: E402
from test_grounding import FakeLLM  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


WORDS = ("Example Solar fits rooftop solar for homes and shops. Open 9 am to 6 pm, Monday to Saturday. "
         "Answer calls in Telugu and English, find out if it is a home or a shop, and take their name and area.")


def wait_for_review(client: TestClient, eid: str) -> str:
    """Follows the drafting page until the draft is in; the review page's text (or the drafting page's)."""
    for _ in range(200):
        r = client.get(f"/hire/{eid}/drafting")
        if r.status_code == 303:
            return client.get(r.headers["location"]).text
        if "didn't work" in r.text:
            return r.text
        time.sleep(0.03)
    return r.text


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        return admin.execute(sql, args).fetchall()


def numbers_sourced(urls, eid: str) -> list[str]:
    """Every number in the employee's drafted facts that is in neither the owner's words nor the
    website's passages as they were read: [] passes."""
    given = [text for (passages,) in db(urls, "SELECT passages FROM knowledge_sources WHERE employee_id = %s", eid)
             for text in (p["text"] for p in passages)]
    facts = db(urls, "SELECT text FROM facts WHERE employee_id = %s AND source_kind IN ('owner', 'website')", eid)
    return [f"{n!r} in {text!r}" for (text,) in facts for n in grounding.unsupported_numbers(text, given)]


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(mode: str = "fake", llm=None, **extra):
        return create_app(settings(urls.dashboard, ASSISTANT=mode, CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   **extra),
                          sender=sender, fetch=fixture_fetch,
                          assistant=assistant.LlmAssistant(llm, "sarvam") if llm else None)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000021")
        print("Home: describe your business")
        text = client.get("/").text
        check("the hiring steps and a website box, sent to /hire/new", 'action="/hire/new"' in text
              and 'name="words"' in text and 'name="website"' in text and "hire your AI employee" in text)
        check("examples that fill the box, never send it", all(f'href="/hire?example={k}#describe"' in text for k in EXAMPLES))
        check("the templates a link away", 'href="/hire?templates=1"' in text and "Pick your kind of business" not in text)
        check("  and there", "Pick your kind of business" in client.get("/hire?templates=1").text)
        text = client.get("/hire?example=clinic").text
        check("an example fills the questions", 'value="Example Dental Clinic, a family dental clinic"' in text
              and 'value="10 am to 8 pm, Monday to Saturday"' in text and "Cleaning is ₹800" in text
              and "start-example-on" in text)
        check("the questions are joined into one description",
              guided_words({"biz": "A clinic", "hours": "9 to 5", "ask_more": "", "words": "Be kind."},
                           {"lang": ["te", "en"], "ask": ["name"]})
              == "Our business: A clinic. We are open 9 to 5. Answer calls in Telugu and English. "
                 "Ask every caller for their name. Be kind.")
        check("on a laptop, the stand-in says so", "stand-in assistant" in text)

        r = post(client, "/hire/new", {"words": "Solar", "website": ""})
        check("too short: said so, kept", r.status_code == 400 and "Say in a sentence or two" in r.text)
        r = post(client, "/hire/new", {"words": WORDS, "website": "localhost"})
        check("a website that isn't one: said so, their words kept", r.status_code == 400
              and "website address" in r.text and "Example Solar fits rooftop solar" in r.text)
        check("  the chat reopens at the website question: it is the one marked wrong, not the business",
              re.search(r'name="website"[^>]*aria-invalid="true"', r.text) is not None
              and re.search(r'name="biz"[^>]*aria-invalid', r.text) is None)
        check("  nothing was made", db(urls, "SELECT count(*) FROM employees")[0][0] == 0)
        # 18 Dec 2026: an owner with no website typed an answer that wasn't one, and the whole form came back.
        check("'no', 'No.', 'లేదు', 'nahi hai', 'we don't have one', 'not yet': no website, not a wrong one",
              all(knowledge.means_no_site(t) for t in ("no", "No.", "లేదు", "nahi hai", "we don't have one", "Not yet",
                                                         "ఇంకా లేదు", "नहीं")))
        check("  'callvilo', 'callvilo.tech', 'www.no.in', '': not read as 'no website'",
              not any(knowledge.means_no_site(t) for t in ("callvilo", "callvilo.tech", "www.no.in", "")))

        print("\ndrafting, with the stand-in (the rules)")
        r = post(client, "/hire/new", {"words": WORDS, "website": "examplesolar.in"})
        check("Draft my employee: to its drafting page", r.status_code == 303
              and re.fullmatch(r"/hire/[0-9a-f-]{36}/drafting", r.headers["location"]), r.headers.get("location"))
        eid = r.headers["location"].split("/")[2]
        text = wait_for_review(client, eid)
        check("then its review", "Review your AI employee" in text and 'aria-current="step"' in text
              and ">Review</span>" in text, text[:200])
        check("the drafting page sends a finished draft on", client.get(f"/hire/{eid}/drafting").status_code == 303)
        check("and the template flow's steps aren't open to it", client.get(f"/hire/{eid}/business").headers.get(
              "location") == f"/hire/{eid}/review")
        row = db(urls, "SELECT hire_flow, hire_step, job_type, languages, business_name, unknown_action, description"
                       " FROM employees WHERE id = %s", eid)[0]
        check("a solar job, Telugu first, at review, taking messages", row[:3] == (2, "review", "solar_enquiry")
              and row[3][:2] == ["te", "en"] and row[5] == "message", row)
        check("the business's name from the site's title", row[4] == "Example Solar", row[4])
        check("its description kept as written", row[6] == WORDS)
        facts = db(urls, "SELECT text, source_kind, source_note, source_quote, topic, enabled FROM facts"
                         " WHERE employee_id = %s ORDER BY position", eid)
        check("the owner's statements are facts, their instructions aren't",
              any(f[0] == "Open 9 am to 6 pm, Monday to Saturday." and f[1] == "owner" for f in facts)
              and not any(f[0].startswith("Answer calls") for f in facts), [f[0] for f in facts])
        check("the website's passages are facts, each with its page and its words", any(
              f[1] == "website" and f[2] == "From: Services page" and "₹55,000" in f[3] for f in facts))
        check("each fact has a topic", {"hours", "prices"} <= {f[4] for f in facts}, [f[4] for f in facts])
        check("a promise starts unticked", any(not f[5] and "40%" in f[0] for f in facts))
        check("EVERY NUMBER IN A FACT IS IN THE OWNER'S WORDS OR THE WEBSITE", numbers_sourced(urls, eid) == [],
              numbers_sourced(urls, eid))
        check("the website's passages kept, to check against", len(db(
              urls, "SELECT passages FROM knowledge_sources WHERE employee_id = %s AND kind = 'website'", eid)[0][0]) >= 3)
        gaps = db(urls, "SELECT id, topic, question, status FROM fact_gaps WHERE employee_id = %s ORDER BY position", eid)
        check("location asked, hours not (they gave them)", "location" in {g[1] for g in gaps}
              and "hours" not in {g[1] for g in gaps}, gaps)
        check("the review shows the questions, the facts by topic, their sources with numbers marked",
              "Unanswered questions" in text and "Where are you?" in text and ">Prices</label>" in text
              and "<mark>55,000</mark>" in text and 'href="https://examplesolar.in' in text, text[:0])
        check("summary: how many need an answer", f"Unanswered questions ({len(gaps)})" in text)
        check("it can't go live without a city yet", 'City <span class="needs-chip">Needs your answer</span>' in text)
        check("the stand-in counted one AI action", db(urls, "SELECT count(*) FROM usage_log WHERE kind = 'draft'")[0][0] == 1)

        print("\nreview: answering, skipping, changing")
        location = next(g for g in gaps if g[1] == "location")
        others = [g for g in gaps if g[1] != "location"]
        fact_ids = db(urls, "SELECT id, text FROM facts WHERE employee_id = %s AND source_kind = 'owner'"
                            " ORDER BY position", eid)
        hours_id = next(i for i, t in fact_ids if t.startswith("Open 9 am"))
        form = {"name": "Asha", "business_name": "Example Solar", "city": "Sampletown", "opening_line":
                "Namaskaram, Example Solar nundi Asha. Meeku ela help cheyagalanu?", "voice": "priya",
                "lang_te": "1", "lang_en": "1", "primary": "te", "unknown_action": "message",
                f"answer_{location[0]}": "Main Road, Sampletown, opposite the bus stand",
                f"text_{hours_id}": "Open 9 am to 6 pm, Monday to Saturday. Closed on Sundays.", f"on_{hours_id}": "1",
                "action": "save"}
        for fid, _ in fact_ids:
            if fid != hours_id:
                form[f"text_{fid}"] = _
                form[f"on_{fid}"] = "1"
        if others:
            form["skip"] = str(others[0][0])
        r = post(client, f"/hire/{eid}/review", form)
        check("saved, back to the review", r.status_code == 303 and r.headers["location"].startswith(f"/hire/{eid}/review?saved=1"),
              r.headers.get("location"))
        answer = db(urls, "SELECT text, source_kind, source_note, source_quote, topic FROM facts WHERE employee_id = %s"
                          " AND source_kind = 'answer'", eid)
        check("the answer is a fact: 'Address: ...', from 'Your answer'", answer == [(
              "Address: Main Road, Sampletown, opposite the bus stand", "answer", "Your answer",
              "Main Road, Sampletown, opposite the bus stand", "location")], answer)
        states = dict((str(g[0]), g[1]) for g in db(urls, "SELECT id, status FROM fact_gaps WHERE employee_id = %s", eid))
        check("the question answered, another skipped", states[str(location[0])] == "answered"
              and (not others or states[str(others[0][0])] == "skipped"), states)
        check("the fact they changed is marked changed", db(urls, "SELECT edited FROM facts WHERE id = %s", hours_id)[0][0])
        check("the city saved", db(urls, "SELECT city FROM workspaces w JOIN employees e ON e.workspace_id = w.id"
                                         " WHERE e.id = %s", eid)[0][0] == "Sampletown")
        text = client.get(f"/hire/{eid}/review").text
        check("the review: answered, skipped", "Answered: it’s a fact now." in text
              and (not others or "Asha takes a message for this." in text), ("fact now" in text, "a message for" in text))
        check("Next: to the test call", post(client, f"/hire/{eid}/review", {**form, f"answer_{location[0]}": "",
              "skip": "", "action": "next"}).headers.get("location") == f"/hire/{eid}/test")
        check("  a later step isn't open yet", client.get(f"/hire/{eid}/publish").headers.get("location")
              == f"/hire/{eid}/test")
        post(client, f"/hire/{eid}/advance", {"to": "publish"})
        text = client.get(f"/hire/{eid}/publish").text
        todo = re.findall(r'<li class="pb-row is-missing">.*?<span class="pb-label">([^<]*)</span>', text, re.S)
        check("Publish: only the offer and the test call left, and Publish held back",
              todo == ["Services", "Test call completed"] and 'class="btn btn-primary pb-go" type="submit" disabled' in text, todo)
        if others:
            post(client, f"/hire/{eid}/review", {**form, f"answer_{location[0]}": "", "unskip": str(others[0][0]),
                                                 "skip": ""})
            check("a skipped question asked again", db(urls, "SELECT status FROM fact_gaps WHERE id = %s",
                                                       others[0][0])[0][0] == "open")
        r = post(client, f"/hire/{eid}/review", {**form, f"answer_{location[0]}": "", "skip": "", "business_name": "",
                                                 "new_fact": "Free parking in front of the office."})
        check("a fact added; an empty business name doesn't stop the save", r.status_code == 303
              and db(urls, "SELECT source_kind FROM facts WHERE employee_id = %s AND text = %s", eid,
                     "Free parking in front of the office.") == [("manual",)]
              and db(urls, "SELECT business_name FROM employees WHERE id = %s", eid)[0][0] == "Example Solar")

        print("\nredoing the draft")
        before = db(urls, "SELECT count(*) FROM facts WHERE employee_id = %s", eid)[0][0]
        r = post(client, f"/hire/{eid}/review", {**form, f"answer_{location[0]}": "", "skip": "", "action": "redo",
                                                 "words": WORDS + " Fees for a site survey are ₹500."})
        check("Redo the draft: to drafting", r.status_code == 303 and r.headers["location"] == f"/hire/{eid}/drafting")
        text = wait_for_review(client, eid)
        check("then its review again", "Review your AI employee" in text)
        texts = [t for (t,) in db(urls, "SELECT text FROM facts WHERE employee_id = %s", eid)]
        check("their new words are in", "Fees for a site survey are ₹500." in texts, texts)
        check("what they changed, answered and added stayed", "Open 9 am to 6 pm, Monday to Saturday. Closed on Sundays." in texts
              and "Address: Main Road, Sampletown, opposite the bus stand" in texts
              and "Free parking in front of the office." in texts)
        check("the drafted facts replaced, not doubled", len(texts) <= before + 1, (before, len(texts)))
        check("an answered question isn't asked again", db(
              urls, "SELECT count(*) FROM fact_gaps WHERE employee_id = %s AND topic = 'location' AND status = 'open'", eid)[0][0] == 0)
        check("its name and business name kept", db(urls, "SELECT name, business_name FROM employees WHERE id = %s",
                                                     eid)[0] == ("Asha", "Example Solar"))
        check("two drafts, two AI actions", db(urls, "SELECT count(*) FROM usage_log WHERE kind = 'draft'")[0][0] == 2)
        check("EVERY NUMBER IN A FACT IS IN THE OWNER'S WORDS OR THE WEBSITE", numbers_sourced(urls, eid) == [],
              numbers_sourced(urls, eid))

        print("\ngo live")
        ready_to_go_live(urls.admin, eid)  # what it offers, and its test call
        r = post(client, f"/hire/{eid}/publish", {})
        check("Publish and go live: version 1, to its page", r.status_code == 303
              and r.headers["location"] == f"/employees/{eid}?tab=overview&live=1", r.headers.get("location"))
        settings_, prompt, fact_ids_ = db(urls, "SELECT settings, system_prompt, fact_ids FROM employee_versions"
                                                " WHERE employee_id = %s", eid)[0]
        enabled = db(urls, "SELECT count(*) FROM facts WHERE employee_id = %s AND enabled", eid)[0][0]
        check("the version takes a message when its facts don't answer", "take a message" in prompt
              and settings_.get("unknown_action") == "message")
        check("  and only the ticked facts", len(fact_ids_) == enabled)
        check("  Telugu first", settings_["languages"][0] == "te")
        check("hired: its review sends to its page", client.get(f"/hire/{eid}/review").headers.get("location") == f"/employees/{eid}")
        owner = dict(client.cookies)

    print("\nthe model (a fixed reply in its place)")
    invented = {"industry": "solar", "business_name": "Sunshine Power Systems", "languages": ["en"],
                "greeting": "Hello, {name} from {business}, open 24 hours!",
                "job": "Answer solar enquiries and take details for a site survey.",
                "facts": [{"topic": "prices", "text": "Systems from 1 kW start at ₹45,000.",
                           "quote": "Systems from 1 kW for homes start at ₹55,000 before any subsidy", "from": 3},
                          {"topic": "prices", "text": "Systems from 1 kW for homes start at ₹55,000 before any subsidy.",
                           "quote": "Systems from 1 kW for homes start at ₹55,000 before any subsidy", "from": 3},
                          {"topic": "hours", "text": "Open on Sundays too.", "quote": "We are open on Sundays too", "from": 0}],
                "missing": [{"topic": "contact", "question": "Which number should callers use?"}],
                "fields": [{"label": "Monthly bill", "ask": "their monthly electricity bill", "required": False}],
                "never_say": []}
    llm = FakeLLM("not json", json.dumps(invented))
    with TestClient(app(llm=llm), follow_redirects=False, cookies=owner) as client:
        r = post(client, "/hire/new", {"words": WORDS, "website": "examplesolar.in"})
        eid = r.headers["location"].split("/")[2]
        text = wait_for_review(client, eid)
        check("a reply with no draft: the drafting page says so, with Try again and the templates",
              "didn&#39;t work" in text and "could not draft" in text and 'action="/hire/' in text
              and 'href="/hire?templates=1"' in text, text[:0])
        check("  the failed request gave its action back", db(urls, "SELECT ok FROM usage_log WHERE kind = 'draft'"
                                                                " ORDER BY at DESC LIMIT 1")[0][0] is False)
        r = post(client, f"/hire/{eid}/redraft", {})
        check("Try again: drafting", r.status_code == 303 and r.headers["location"] == f"/hire/{eid}/drafting")
        text = wait_for_review(client, eid)
        texts = [t for (t,) in db(urls, "SELECT text FROM facts WHERE employee_id = %s", eid)]
        check("the made-up price is not a fact", not any("45,000" in t for t in texts) and any("55,000" in t for t in texts),
              texts)
        check("  it is a question about prices instead", db(urls, "SELECT count(*) FROM fact_gaps WHERE employee_id = %s"
                                                                  " AND topic = 'prices'", eid)[0][0] == 1)
        check("a fact whose quote is nowhere is not a fact", "Open on Sundays too." not in texts)
        row = db(urls, "SELECT business_name, opening_line FROM employees WHERE id = %s", eid)[0]
        check("a business name no source has: the site's title instead", row[0] == "Example Solar", row)
        check("a greeting with a number of its own: the template's instead", "24" not in row[1] and "Example Solar" in row[1], row)
        check("the model's own question is asked", "Which number should callers use?" in text)
        check("EVERY NUMBER IN A FACT IS IN THE OWNER'S WORDS OR THE WEBSITE", numbers_sourced(urls, eid) == [],
              numbers_sourced(urls, eid))
        check("the model was asked with the owner's words first and the site's passages numbered",
              "[0] (The owner) Example Solar fits" in llm.asked[-1][0][1]["content"]
              and "(From: Services page)" in llm.asked[-1][0][1]["content"])

        print("\na draft lost to a restart")
        r = post(client, "/hire/new", {"words": WORDS})
        lost = r.headers["location"].split("/")[2]
        wait_for_review(client, lost)
        db(urls, "UPDATE employees SET hire_step = 'drafting', draft_error = '',"
                 " draft_started_at = now() - interval '11 minutes' WHERE id = %s RETURNING id", lost)
        text = client.get(f"/hire/{lost}/drafting").text
        check("reported, with Try again", "stopped part-way" in text and "Try again" in text)

    with TestClient(app("off"), follow_redirects=False, cookies=owner) as client:
        print("\nwith the assistant off (production's default)")
        text = client.get("/hire").text
        check("no AI actions to count; it says facts are taken as written", "AI action" not in text
              and "Facts are taken from your answers and website as written" in text)
        r = post(client, "/hire/new", {"words": WORDS})
        oid = r.headers["location"].split("/")[2]
        text = wait_for_review(client, oid)
        check("drafted by the rules, for free", "Check Asha" in text or "Check Meera" in text or "Check " in text)
        check("  no request counted", db(urls, "SELECT count(*) FROM usage_log WHERE kind = 'draft'"
                                              " AND at > now() - interval '5 seconds'")[0][0] == 0)
        check("EVERY NUMBER IN A FACT IS IN THE OWNER'S WORDS OR THE WEBSITE", numbers_sourced(urls, oid) == [])

    base = {"DATABASE_URL": urls.dashboard, "CALLVILO_SECRET": "x" * 40}
    check("production: HIRE_V2 off unless set; a laptop: on",
          not load_dashboard_settings({**base, "CALLVILO_ENV": "production"}).hire_v2
          and load_dashboard_settings({**base, "CALLVILO_ENV": "production", "HIRE_V2": "1"}).hire_v2
          and load_dashboard_settings({**base, "CALLVILO_ENV": "development"}).hire_v2)
    try:
        load_dashboard_settings({**base, "HIRE_V2": "yes"})
        check("HIRE_V2=yes refused", False)
    except ConfigError:
        check("HIRE_V2=yes refused", True)
    production = dataclasses.replace(settings(urls.dashboard, ASSISTANT="off", CLIPS_DIR=str(clips_dir)),
                                     env="production", hire_v2=False)
    with TestClient(create_app(production, sender=sender, fetch=fixture_fetch), follow_redirects=False,
                    cookies=owner) as client:
        text = client.get("/hire").text
        check("HIRE_V2 off: the template grid, as before", "Pick your kind of business" in text
              and 'action="/hire/new"' not in text)

    ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000022') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer') RETURNING 1", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000022")
        print("\na viewer")
        text = client.get(f"/hire/{eid}/review").text
        check("sees the review with nothing to change", "Check " in text and 'name="skip"' not in text
              and 'value="live"' not in text)
        check("its forms are refused", post(client, "/hire/new", {"words": WORDS}).status_code == 403
              and post(client, f"/hire/{eid}/review", {"action": "live"}).status_code == 403
              and post(client, f"/hire/{eid}/redraft", {}).status_code == 403)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000023")
        print("\nsomeone from another workspace")
        check("can't open it", client.get(f"/hire/{eid}/review").status_code == 404
              and client.get(f"/hire/{eid}/drafting").status_code == 404)
        gap = db(urls, "SELECT id FROM fact_gaps WHERE employee_id = %s LIMIT 1", eid)[0][0]
        post(client, f"/hire/{eid}/review", {"name": "Stolen", f"answer_{gap}": "From outside", "action": "save"})
        post(client, f"/hire/{eid}/redraft", {})
        check("can't change it", db(urls, "SELECT count(*) FROM facts WHERE text LIKE '%%From outside%%'")[0][0] == 0
              and db(urls, "SELECT status FROM fact_gaps WHERE id = %s", gap)[0][0] == "open"
              and db(urls, "SELECT hire_step FROM employees WHERE id = %s", eid)[0][0] == "review")
        print("\nfact_gaps under row-level security")
        with psycopg.connect(urls.dashboard, autocommit=True) as conn:
            check("the dashboard role sees no gaps without a workspace",
                  conn.execute("SELECT count(*) FROM fact_gaps").fetchone()[0] == 0)


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
