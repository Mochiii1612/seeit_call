"""The employee's page (hire flow v2, part 7b) over HTTP against a throwaway database: the tabs
Overview, Knowledge, Behaviour, Voice & language, Phone number and Calls & leads; the old tabs'
links landing where each part now is; and the rule that an employee is never shown as live
without a phone number: published with none it is "Ready: needs a phone number", and the hire's
last button is "Finish hiring", beside "Get a number (coming soon)" until NUMBERS is on.

No network, no API key, no paid request: the stand-in assistant (ASSISTANT=fake, the rules) and
stand-in greeting clips. Needs the laptop's Postgres (dev/compose.yaml).

    python test_employee_page.py
"""

import json
import re
import tempfile
import time
import uuid
import warnings
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import employees  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402

failures = 0

WORDS = ("Example Solar fits rooftop solar for homes and shops. Open 9 am to 6 pm, Monday to Saturday. "
         "Answer calls in Telugu and English, find out if it is a home or a shop, and take their name and area.")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        return admin.execute(sql, args).fetchall()


def wait_for_review(client: TestClient, eid: str) -> str:
    for _ in range(200):
        r = client.get(f"/hire/{eid}/drafting")
        if r.status_code == 303:
            return client.get(r.headers["location"]).text
        time.sleep(0.03)
    return r.text


def shown_states() -> None:
    print("what an employee is shown as")
    cases = [(("live", "done", "+918000000001"), "live"), (("live", "done", None), "ready"),
             (("paused", "done", "+918000000001"), "paused"), (("paused", "done", None), "paused"),
             (("live", "review", None), "draft"), (("live", "business", "+918000000001"), "draft")]
    for args, want in cases:
        check(f"{args} -> {want}", employees.shown_state(*args) == want, employees.shown_state(*args))
    check("never live without a number", all(employees.shown_state(s, "done", None) != "live" for s in ("live", "paused")))
    check("ready reads 'Ready: needs a phone number'", employees.STATE_NAMES["ready"] == "Ready: needs a phone number")


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(**extra):
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   **{"NUMBERS": "0", "HIRE_V2": "1", "NUMBER_REQUESTS": "0", **extra}),
                          sender=sender, fetch=fixture_fetch)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000031")
        print("\nthe hire's last button, with no number")
        r = post(client, "/hire/new", {"words": WORDS, "website": ""})
        eid = r.headers["location"].split("/")[2]
        page = f"/employees/{eid}"
        text = wait_for_review(client, eid)
        ready_to_go_live(urls.admin, eid)  # what it offers, hours, address, its test call
        text = client.get(f"/hire/{eid}/review").text
        check("the review's last button: Next: Test call", "Next: Test call" in text
              and ">Go live</button>" not in text)
        form = {"name": "Asha", "business_name": "Example Solar", "city": "Sampletown", "opening_line":
                "Namaskaram, Example Solar nundi Asha. Meeku ela help cheyagalanu?", "voice": "priya",
                "lang_te": "1", "lang_en": "1", "primary": "te", "unknown_action": "message"}
        r = post(client, f"/hire/{eid}/review", {**form, "action": "next"})
        check("  to the Test call step", r.headers.get("location") == f"/hire/{eid}/test", r.headers.get("location"))
        check("  its call counted: Test call complete on", "data-test-call-done >" in client.get(f"/hire/{eid}/test").text)
        r = post(client, f"/hire/{eid}/advance", {"to": "number"})
        check("  Test call complete: to the Phone number step", r.headers.get("location") == f"/hire/{eid}/number")
        text = client.get(f"/hire/{eid}/number").text
        check("no number to give and asking off: every choice off, Continue means later",
              text.count('type="radio" name="option"') == 3 and text.count("disabled>") >= 3
              and 'type="submit" name="option" value="later">Continue' in text)
        r = post(client, f"/hire/{eid}/number", {"option": "later"})
        check("  on to Publish", r.headers.get("location") == f"/hire/{eid}/publish")
        text = client.get(f"/hire/{eid}/publish").text
        check("Publish: Publish and go live, the phone number 'None yet'", "Publish and go live</button>" in text
              and "None yet" in text and "is-missing" not in text)
        r = post(client, f"/hire/{eid}/publish", {})
        check("Publish and go live: to Overview", r.status_code == 303 and r.headers["location"] == f"{page}?tab=overview&live=1",
              r.headers.get("location"))
        check("  published, its stored status 'live' (routing and assign-number need it)", db(
              urls, "SELECT status, hire_step, live_version_id IS NOT NULL FROM employees WHERE id = %s", eid)[0]
              == ("live", "done", True))
        text = client.get(r.headers["location"]).text
        check("Overview: ready, never live", "Asha is ready, as version 1" in text and "Ready: needs a phone number" in text
              and "chip-ready" in text and "chip-live" not in text and "is live" not in text, text[:0])
        check("  Get a number (coming soon), off, and no Pause with no number",
              "Get a number (coming soon)</button>" in text and "Pause employee" not in text and "Resume employee" not in text)
        check("  no phone test call (test calls are in the browser)", "Test call my phone" not in text)
        versions = client.get(f"{page}?tab=versions").text
        check("  the version is 'Current', not 'Live'", ">Current</span>" in versions and ">Live</span>" not in versions)
        settings_tab = client.get(f"{page}?tab=behaviour").text
        check("  name, business name and delete are under Call settings, versions on Versions", all(
              w in settings_tab for w in ('name="name"', 'name="business_name"', f'href="{page}/delete"'))
              and "Version 1" in versions)
        check("  the last 7 days: calls, leads, bookings and call-backs, against the week before",
              all(f"ep-kpi-{k}" in text for k in ("calls", "leads", "booked", "callbacks")) and "Calls over the last 14 days" in text
              and "Call outcomes" in text and "Recent conversations" in text and "Insights" in text
              and "Knowledge status" in text and "Performance" in text)

        listing = client.get("/employees").text
        check("All employees: Ready, with its count", "Ready: needs a phone number" in listing
              and re.search(r'\?show=ready"[^>]*>Ready <span class="seg-count">1</span>', listing) is not None)
        check("  not under Live", "Asha" not in client.get("/employees?show=live").text
              and "Asha" in client.get("/employees?show=ready").text)
        check("Home: ready, not live", "chip-ready" in client.get("/").text)

        print("\nthe tabs")
        # 30 Dec 2026: Runtime (RUNTIME_TAB, on on a laptop) after Instructions, and Actions is now "Tools & Actions".
        tabs = {"overview": "Status", "knowledge": "what Asha can say", "instructions": "What Asha is told",
                "runtime": "What Asha runs on", "actions": "What Asha does", "behaviour": "How the call goes",
                "versions": "Each version is frozen", "calls": "No calls yet"}
        text = client.get(f"{page}?tab=overview").text
        check("eight tabs, in order", re.findall(r'\?tab=(\w+)"(?: aria-current="page")?>', text)[:8] == list(tabs),
              re.findall(r'\?tab=(\w+)"(?: aria-current="page")?>', text))
        check("  the Actions tab is named Tools & Actions", ">Tools &amp; Actions<" in text)
        check("  Call settings has the voice, languages and phone number; their old links open it",
              all(w in client.get(f"{page}?tab={t}").text for t in ("behaviour", "voice", "phone")
                  for w in ("Opens in", 'id="phone-number"', "Get a number (coming soon)")))
        for tab, words in tabs.items():
            r = client.get(f"{page}?tab={tab}")
            check(f"{tab}: shows {words!r}", r.status_code == 200 and words in r.text, r.status_code)
        text = client.get(f"{page}?tab=behaviour").text
        check("Behaviour: script, details, never-say, always on, booking hours, when it doesn't know", all(
              w in text for w in ('id="steps"', 'id="details"', 'id="never"', 'id="always"', 'id="booking"',
                                  "When the AI does not know", 'value="message" checked')))
        check("  always on: a solar job keeps its subsidy line", "Never promise the subsidy" in text)
        check("  script style: Professional chosen, and saved when another is picked", 'value="professional" checked' in text
              and all(w in text for w in ("Friendly", "Brief", "Transfer to a person")))
        check("  details: Required, If they share, Noted, Don't collect for each detail", 'type="radio" name="mode_name"' in text
              and text.count('name="mode_name"') == 4 and "Don't collect" in text and "Noted, never asked" in text)
        check("Voice & languages: the voice, the languages it speaks and the one it opens in",
              all(w in client.get(f"{page}?tab=voice").text for w in ('id="voice-pick"', 'name="lang_en"', 'id="primary-lang"')))
        text = client.get(f"{page}?tab=knowledge").text
        check("Knowledge: each fact as its words only (the hiring review shows where it came from)",
              'class="fact-quote' not in text and "Open 9 am to 6 pm" in text and "From: " not in text)
        open_gaps = db(urls, "SELECT id, question FROM fact_gaps WHERE employee_id = %s AND status = 'open'"
                             " ORDER BY position", eid)
        check("  and the questions that need an answer, in a form to /gaps", bool(open_gaps)
              and "Needs your answer" in text and f'action="{page}/gaps"' in text, open_gaps)

        print("\nold links and forms land where each part now is")
        for old, new in [("script", "?tab=behaviour"), ("details", "?tab=behaviour#details"),
                         ("rules", "?tab=behaviour#never"), ("settings", "?tab=overview"), ("nonsense", "?tab=overview"),
                         ("script&saved=1", "?tab=behaviour&saved=1")]:
            r = client.get(f"{page}?tab={old}")
            check(f"?tab={old} -> {new}", r.status_code == 303 and r.headers["location"] == page + new,
                  r.headers.get("location"))
        check("no tab: Overview", client.get(page).status_code == 200 and "Status" in client.get(page).text)
        r = post(client, f"{page}/save/details", {"label_name": "Name", "ask_name": "your name", "mode_name": "required"})
        check("details saved: back to Behaviour, at the details", r.headers["location"] == f"{page}?tab=behaviour&saved=1#details",
              r.headers["location"])
        r = post(client, f"{page}/save/details", {"new_label": "Objections", "new_ask": "any doubts they raised",
                                                   "new_mode": "noted"})
        check("a detail only noted from the call (29 Dec 2026): saved as noted, never required",
              db(urls, "SELECT noted, required FROM employee_fields WHERE employee_id = %s AND label = 'Objections'", eid)
              == [(True, False)])
        key = db(urls, "SELECT key FROM employee_fields WHERE employee_id = %s AND label = 'Objections'", eid)[0][0]
        post(client, f"{page}/save/details", {f"label_{key}": "Objections", f"ask_{key}": "any doubts they raised",
                                              f"mode_{key}": "optional"})
        check("  changed to If they share: asked again", db(urls, "SELECT noted FROM employee_fields WHERE"
                                                              " employee_id = %s AND key = %s", eid, key) == [(False,)])
        post(client, f"{page}/save/details", {f"mode_{key}": "off"})
        r = post(client, f"{page}/save/rules", {"new_rule": "Discounts on old panels"})
        check("a rule added: at never-say", r.headers["location"] == f"{page}?tab=behaviour&saved=1#never",
              r.headers["location"])
        r = post(client, f"{page}/save/settings", {"name": "Asha"})
        check("renamed: back to Overview", r.headers["location"].startswith(f"{page}?tab=overview"), r.headers["location"])
        r = post(client, f"{page}/booking", {"on": "1", "day_0": "1", "start": "18:00", "end": "09:00", "slot": "30",
                                             "ahead": "7", "notice": "60", "per_slot": "1"})
        check("booking hours refused: the error, then the anchor", r.headers["location"].startswith(
              f"{page}?tab=behaviour&error=") and r.headers["location"].endswith("#booking"), r.headers["location"])
        r = post(client, f"{page}/booking", {"on": "1", "day_0": "1", "start": "09:00", "end": "18:00", "slot": "30",
                                             "ahead": "7", "notice": "60", "per_slot": "1"})
        check("booking hours saved: at the booking hours", r.headers["location"] == f"{page}?tab=behaviour&saved=1#booking",
              r.headers["location"])
        post(client, f"{page}/save/script", {"unknown_action": "confirm"})
        check("when it doesn't know: saved", db(urls, "SELECT unknown_action FROM employees WHERE id = %s", eid)[0][0]
              == "confirm")
        post(client, f"{page}/save/script", {"script_style": "friendly"})
        check("script style: friendly saved, and shown chosen", db(urls, "SELECT script_style FROM employees WHERE id = %s", eid)[0][0]
              == "friendly" and 'value="friendly" checked' in client.get(f"{page}?tab=behaviour").text)
        post(client, f"{page}/save/script", {"script_style": "nonsense"})
        check("  an unknown style changes nothing", db(urls, "SELECT script_style FROM employees WHERE id = %s", eid)[0][0] == "friendly")
        post(client, f"{page}/save/script", {"script_style": "professional"})
        for add in ("Nellore", "Kavali", "nellore"):
            r = post(client, f"{page}/save/knowledge", {"add_area": add, "from": ""})
        check("areas: one added at a time (the same name again once)", db(
              urls, "SELECT service_areas FROM employees WHERE id = %s", eid)[0][0] == ["Nellore", "Kavali"]
              and r.headers["location"].startswith(f"{page}?tab=knowledge"), r.headers.get("location"))
        text = client.get(f"{page}?tab=knowledge").text
        check("  shown as chips, each with its own remove button", text.count('class="kn-area"') == 2
              and 'name="remove_area" value="0"' in text and 'name="remove_area" value="1"' in text)
        post(client, f"{page}/save/knowledge", {"remove_area": "0", "from": ""})
        check("  one removed by its place", db(urls, "SELECT service_areas FROM employees WHERE id = %s", eid)[0][0] == ["Kavali"])
        fact_ids = [str(r[0]) for r in db(urls, "SELECT id FROM facts WHERE employee_id = %s ORDER BY position, created_at", eid)]
        if len(fact_ids) >= 2:
            flipped = list(reversed(fact_ids))
            r = post(client, f"{page}/facts/order", {"order": ",".join(flipped + ["not-an-id"])})
            check("facts dragged into a new order: saved, unknown ids ignored", r.status_code == 204 and [
                  str(x[0]) for x in db(urls, "SELECT id FROM facts WHERE employee_id = %s ORDER BY position, created_at", eid)]
                  == flipped, r.status_code)
            text = client.get(f"{page}?tab=knowledge").text
            check("  shown in that order, each with a handle, its words, a switch and a bin", text.index(f'data-id="{flipped[0]}"')
                  < text.index(f'data-id="{fact_ids[0]}"') and "kn-grip" in text and "kn-trash" in text
                  and 'class="fact-quote' not in text)
        gap_id, _ = open_gaps[0]
        r = post(client, f"{page}/gaps", {f"answer_{gap_id}": "Main Road, Sampletown, opposite the bus stand"})
        check("a question answered from Knowledge: a fact, back at the questions", r.headers["location"]
              == f"{page}?tab=knowledge#needs" and db(urls, "SELECT status FROM fact_gaps WHERE id = %s", gap_id)[0][0]
              == "answered", r.headers["location"])
        check("  waiting to be published", "Publish changes" in client.get(f"{page}?tab=knowledge").text)
        text = client.get(f"{page}/delete").text
        check("ready, so it can be deleted without pausing first", "What happens" in text
              and "is answering calls" not in text)

        print("\nwith a phone number: live")
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918000000077', %s)"
                 " RETURNING id", ws, eid)
        text = client.get(f"{page}?tab=overview").text
        check("Live, answering its number", "chip-live" in text and "+91 80000 00077" in text
              and "Ready: needs a phone number" not in text and 'id="status-heading"' not in text, text[:0])
        check("  Pause is there; the version is 'Live'", "Pause employee</button>" in text and ">Live</span>" in text)
        check("  Phone number: the number, no Get a number", "+91 80000 00077" in client.get(f"{page}?tab=phone").text
              and "Get a number" not in client.get(f"{page}?tab=phone").text)
        check("  All employees: Live", "Asha" in client.get("/employees?show=live").text)
        check("  delete asks to pause first", "is answering calls" in client.get(f"{page}/delete").text)
        r = post(client, f"{page}/delete", {})
        check("  and won't delete it", "error=" in r.headers["location"]
              and db(urls, "SELECT count(*) FROM employees WHERE id = %s", eid)[0][0] == 1)
        post(client, f"{page}/status", {"status": "paused", "tab": "overview"})
        text = client.get(f"{page}?tab=overview").text
        check("paused: Paused, with Resume", "chip-paused" in text and "Resume employee</button>" in text and "chip-live" not in text)
        post(client, f"{page}/status", {"status": "live", "tab": "overview"})

        print("\ncalls & leads")
        call = db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number,"
                        " to_number, started_at, summary, outcome) VALUES (%s, %s, 'vobiz', %s, 'inbound', '+919811112222',"
                        " '+918000000077', now(), 'Wants a survey for a 3 kW system.', 'booked') RETURNING id",
                  ws, eid, uuid.uuid4().hex)[0][0]
        db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome) VALUES"
                 " (%s, %s, %s, '+919811112222', %s, 'booked') RETURNING id", ws, call, eid, json.dumps({"name": "Ravi"}))
        db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                 " started_at, summary) VALUES (%s, 'vobiz', %s, 'inbound', '+919833334444', '+918000000077', now(),"
                 " 'Asked for the other branch.') RETURNING id", ws, uuid.uuid4().hex)
        text = client.get(f"{page}?tab=calls").text
        check("its call and its lead", "Wants a survey for a 3 kW system." in text and "Ravi" in text
              and f'href="/conversations/{call}"' in text)
        check("  not a call it didn't take", "Asked for the other branch." not in text)
        check("  and links to all of them, filtered to it", f'href="/conversations?employee={eid}"' in text
              and f'href="/leads?employee={eid}"' in text)
        check("Overview counts its call", re.search(r'ep-kpi-calls">.*?<strong class="ep-kpi-n">1</strong>', client.get(
              f"{page}?tab=overview").text, re.S) is not None)

        print("\ndiscarding changes")
        post(client, f"{page}/facts/add", {"text": "A fact added after publishing, to be discarded.", "from": ""})
        fid = db(urls, "SELECT id FROM facts WHERE employee_id = %s ORDER BY position, created_at LIMIT 1", eid)[0][0]
        post(client, f"{page}/facts", {f"text_{fid}": "Words changed after publishing.", f"on_{fid}": "1", "from": ""})
        post(client, f"{page}/save/script", {"script_style": "brief"})
        text = client.get(f"{page}?tab=overview").text
        check("changes waiting: the bar offers Discard changes beside Publish changes",
              "Discard changes</button>" in text and "Publish changes" in text and "You have unpublished changes" in text
              and f'formaction="{page}/discard"' in text)
        snap = db(urls, "SELECT snapshot FROM employee_versions WHERE employee_id = %s ORDER BY n DESC LIMIT 1", eid)[0][0]
        r = post(client, f"{page}/discard", {"tab": "overview"})
        check("Discard: back to the page, saying so", r.status_code == 303 and r.headers["location"] == f"{page}?tab=overview&discarded=1",
              r.headers.get("location"))
        e = snap["employee"]
        now = db(urls, "SELECT name, opening_line, never_say, script_style, unknown_action, service_areas, languages FROM employees"
                       " WHERE id = %s", eid)[0]
        check("  the employee's settings are the version's", now == (e["name"], e["opening_line"], e["never_say"], e["script_style"],
                                                                   e["unknown_action"], e["service_areas"], e["languages"]), (now, e))
        facts_now = {str(x[0]): x[1] for x in db(urls, "SELECT id, text FROM facts WHERE employee_id = %s", eid)}
        check("  its facts are the version's: the added one gone, the changed one as it was",
              facts_now == {f["id"]: f["text"] for f in snap["facts"]})
        fields_now = [(x[0], x[1], x[2], x[3]) for x in db(urls, "SELECT key, label, ask, required FROM employee_fields"
                                                          " WHERE employee_id = %s ORDER BY position, key", eid)]
        check("  and its details to collect", fields_now == [(f["key"], f["label"], f["ask"], f["required"]) for f in snap["fields"]])
        text = client.get(f"{page}?tab=overview&discarded=1").text
        check("  nothing waiting to publish, and the notice", "You have unpublished changes" not in text and "Changes discarded" in text)
        post(client, f"{page}/save/script", {"script_style": "friendly"})
        db(urls, "UPDATE employee_versions SET snapshot = NULL WHERE employee_id = %s RETURNING 1", eid)
        text = client.get(f"{page}?tab=overview").text
        check("a version published before snapshots: Discard is there but off, saying why", re.search(
              r'<button[^>]*formaction="[^"]*/discard"[^>]*disabled', text) is not None and "Available after the next publish" in text)
        r = post(client, f"{page}/discard", {"tab": "overview"})
        check("  and refused if posted anyway", r.status_code == 303 and "error=" in r.headers["location"]
              and db(urls, "SELECT script_style FROM employees WHERE id = %s", eid)[0][0] == "friendly", r.headers.get("location"))
        db(urls, "UPDATE employee_versions SET snapshot = %s WHERE employee_id = %s RETURNING 1", json.dumps(snap), eid)

        owner = dict(client.cookies)

    print("\nwith NUMBERS on")
    # Released, not just freed: a free number of the workspace's would be offered first (part 7d).
    db(urls, "UPDATE phone_numbers SET employee_id = NULL, status = 'released' WHERE employee_id = %s RETURNING id", eid)
    with TestClient(app(NUMBERS="1"), follow_redirects=False, cookies=owner) as client:
        text = client.get(f"{page}?tab=phone").text
        check("no number: Get a number, to the Numbers page (this employee chosen)",
              f'<a class="btn btn-teal" href="/numbers?for={eid}">Get a number</a>' in text and "coming soon" not in text)
        check("  Overview too", f'href="/numbers?for={eid}">Get a number</a>' in client.get(f"{page}?tab=overview").text)
        r = post(client, "/hire/new", {"words": WORDS, "website": ""})
        other = r.headers["location"].split("/")[2]
        text = wait_for_review(client, other)
        post(client, f"/hire/{other}/advance", {"to": "number"})
        text = client.get(f"/hire/{other}/number").text
        check("a hire's Phone number step: Buy a number, to the Numbers page", 'href="/numbers">Buy a number' in text
              and "coming soon" not in text)

    print("\nwith HIRE_V2 off: the tabs as they were, the status rule still")
    with TestClient(app(HIRE_V2="0"), follow_redirects=False, cookies=owner) as client:
        text = client.get(page).text
        check("Call script first, Settings last", ">Call script</a>" in text and ">Settings</a>" in text
              and ">Overview</a>" not in text)
        check("  ready, not live", "Ready: needs a phone number" in text and "chip-live" not in text)
        r = client.get(f"{page}?tab=overview")
        check("  a new tab's link: the old tab", r.status_code == 303 and r.headers["location"] == f"{page}?tab=settings",
              r.headers.get("location"))
        r = client.get(f"{page}?tab=phone")
        check("  Phone number: on Settings", r.headers.get("location") == f"{page}?tab=settings#phone-number",
              r.headers.get("location"))
        check("  no Calls & leads, no questions form", "/gaps" not in client.get(f"{page}?tab=knowledge").text)

    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000032') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer') RETURNING 1", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000032")
        print("\na viewer")
        text = client.get(f"{page}?tab=overview").text
        check("sees Overview, with nothing to change or delete", "Status" in text and f"{page}/delete" not in text
              and "Rename" not in text and "Pause employee" not in text)
        check("  sees Calls & leads", "Ravi" in client.get(f"{page}?tab=calls").text)
        check("  and no Discard changes", "Discard changes" not in client.get(f"{page}?tab=overview").text)
        gap = db(urls, "SELECT id FROM fact_gaps WHERE employee_id = %s AND status = 'open' LIMIT 1", eid)
        if gap:
            r = post(client, f"{page}/gaps", {f"answer_{gap[0][0]}": "From a viewer"})
            check("  can't answer a question", r.status_code == 403)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000033")
        print("\nsomeone from another workspace")
        check("can't open any tab", all(client.get(f"{page}?tab={t}").status_code == 404 for t in tabs))
        gap = db(urls, "SELECT id FROM fact_gaps WHERE employee_id = %s LIMIT 1", eid)[0][0]
        post(client, f"{page}/gaps", {f"answer_{gap}": "From outside"})
        check("can't answer its questions", db(urls, "SELECT count(*) FROM facts WHERE text LIKE '%%From outside%%'")[0][0]
              == 0)

    with TestClient(app(), follow_redirects=False, cookies=owner) as client:
        print("\ndeleting a ready employee")
        r = post(client, f"{page}/delete", {"from": "confirm"})
        check("no pause needed: deleted", r.status_code == 303 and r.headers["location"].startswith("/employees?deleted=")
              and db(urls, "SELECT count(*) FROM employees WHERE id = %s", eid)[0][0] == 0, r.headers.get("location"))
        check("  its calls and leads stay", db(urls, "SELECT count(*) FROM leads WHERE call_id = %s", call)[0][0] == 1)


def main() -> None:
    shown_states()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
