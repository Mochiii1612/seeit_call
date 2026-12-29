"""An AI employee's Instructions tab (AI Employee 2.0, phase 1; dashboard/instructions.py, migrations/0075), over HTTP
against a throwaway database:
- the business's instructions, shared by all its employees (# Company);
- each employee's own (# Business);
- the rules every employee follows (# Conduct);
- every save kept and put back;
- the limits, and that only an owner or a manager changes them;
- a draft against the live version, published as a new version;
- whether calls use the live version yet;
- another business never sees or changes them.

The tab's layers are the published prompt cut by section, and its call notes are built by the agent's own code
(voice_agent/effective_prompt.py).

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_instructions.py
"""

import tempfile
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from markupsafe import escape  # noqa: E402

from dashboard import compose, instructions  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402
from voice_agent.effective_prompt import UNIVERSAL_RULES, prompt_layers  # noqa: E402

failures = 0

BUSINESS = "We are a family business since 2005. Call every caller sir or madam. Never promise a delivery date."
BUSINESS_2 = BUSINESS + "\nWe close on the second Saturday of each month."
OWN = "You answer for our Ongole branch. You talk to home owners and shop owners."


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def esc(text: str) -> str:
    return str(escape(text))


def pure() -> None:
    print("the parts")
    check("no change, no diff", instructions.diff_lines("a\nb", "a\nb") == [])
    diff = instructions.diff_lines("a\nb\nc", "a\nB\nc")
    check("a changed line: removed, then added", [d["kind"] for d in diff if d["kind"] in ("add", "del")] == ["del", "add"]
          and {"kind": "add", "text": "B"} in diff, diff)
    long = instructions.diff_lines("", "\n".join(str(i) for i in range(1000)))
    check("a long diff is cut", len(long) <= instructions.DIFF_MAX_LINES + 1 and long[-1]["kind"] == "gap", len(long))
    now = datetime.now(timezone.utc)
    live = {"n": 3, "published_at": now - timedelta(seconds=10), "loaded_at": None}
    states = {
        "none": instructions.sync_state({"status": "live"}, None, now)["key"],
        "loading": instructions.sync_state({"status": "live"}, live, now)["key"],
        "not_loaded": instructions.sync_state({"status": "live"}, {**live, "published_at": now - timedelta(hours=1)},
                                              now)["key"],
        "in_calls": instructions.sync_state({"status": "live"}, {**live, "loaded_at": now}, now)["key"],
        "paused": instructions.sync_state({"status": "paused"}, {**live, "loaded_at": now}, now)["key"],
    }
    check("whether calls use it: none, loading, not loaded, in calls, paused", all(k == v for k, v in states.items()), states)
    layers = prompt_layers("# Identity\nYou are Asha.\n\n# Company\nFamily.\n\n# Conduct\nRules.\n\n# Guardrails\nNo.")
    check("the prompt cut into its layers, each with whose it is",
          [(l["section"], l["layer"]) for l in layers] == [("Identity", "employee"), ("Company", "business"),
                                                          ("Conduct", "universal"), ("Guardrails", "platform")], layers)
    check("the universal rules are short and name the key ones", len(UNIVERSAL_RULES) < 2000 and all(
          w in UNIVERSAL_RULES for w in ("person from an earlier call", "done only when", "clash")), len(UNIVERSAL_RULES))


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
    r = post(client, f"/hire/{eid}/publish", {})
    check("hired and published (version 1)", r.status_code == 303 and db(
          urls, "SELECT live_version_id IS NOT NULL FROM employees WHERE id = %s", eid)[0][0], r.headers.get("location"))
    return eid


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app():
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   NUMBERS="0", HIRE_V2="1", NUMBER_REQUESTS="0"), sender=sender, fetch=fixture_fetch)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000041")
        eid = hire(client, urls)
        page = f"/employees/{eid}"
        tab = f"{page}?tab=instructions"
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        v1 = db(urls, "SELECT system_prompt FROM employee_versions WHERE employee_id = %s AND n = 1", eid)[0][0]

        print("\nthe tab, after the first publish")
        text = client.get(tab).text
        check("an Instructions tab, between Knowledge and Behaviour", f'href="{tab}"' in client.get(page).text
              and text.index("?tab=knowledge") < text.index("?tab=instructions") < text.index("?tab=behaviour"))
        check("  version 1 is published, the line still loading it", "ins-status-loading" in text
              and "Version 1 is published" in text, text[:0])
        check("  every employee has the universal rules (# Conduct), no Company section while it's empty",
              "\n# Conduct\n" in v1 and UNIVERSAL_RULES in v1 and "\n# Company\n" not in v1)
        check("  What Asha is told: each layer of the live prompt, with whose it is",
              "What Asha is told" in text and all(esc(l["title"]) in text for l in prompt_layers(v1))
              and "Rules for every AI employee" in text, [l["title"] for l in prompt_layers(v1)])
        check("  and what is added on each call (the facts, the language, the time, the reminder)",
              "Added on each call" in text and text.count('class="ins-layer"') > len(prompt_layers(v1)))
        check("  nothing waiting to publish", "Changes waiting to be published" not in text)
        check("  two boxes to edit, with their limits", text.count('name="text"') == 2
              and f'maxlength="{compose.COMPANY_MAX}"' in text and f'maxlength="{compose.INSTRUCTIONS_MAX}"' in text)

        print("\nthe business's instructions")
        r = post(client, f"{page}/instructions", {"scope": "business", "text": BUSINESS, "summary": "Who we are"})
        check("saved", r.status_code == 303 and "ins=business" in r.headers["location"], r.headers.get("location"))
        check("  on the workspace, the save kept with its note", db(
              urls, "SELECT instructions, instructions_at IS NOT NULL FROM workspaces WHERE id = %s", ws)[0] == (BUSINESS, True)
              and db(urls, "SELECT text, summary FROM business_instructions WHERE workspace_id = %s", ws)
              == [(BUSINESS, "Who we are")])
        check("  in the activity log", db(urls, "SELECT count(*) FROM activity_log WHERE workspace_id = %s"
                                              " AND action = 'business.instructions'", ws)[0][0] == 1)
        r = post(client, f"{page}/instructions", {"scope": "business", "text": BUSINESS + "\r\n", "summary": ""})
        check("the same text again: 'Nothing changed', no second save", "ins=same" in r.headers["location"]
              and db(urls, "SELECT count(*) FROM business_instructions WHERE workspace_id = %s", ws)[0][0] == 1)
        r = post(client, f"{page}/instructions", {"scope": "business", "text": "x" * (compose.COMPANY_MAX + 1)})
        check(f"over {compose.COMPANY_MAX:,} characters: refused, in words, nothing kept",
              "error=" in r.headers["location"] and db(urls, "SELECT instructions FROM workspaces WHERE id = %s", ws)[0][0]
              == BUSINESS, r.headers.get("location"))
        text = client.get(tab).text
        check("  calls keep version 1 until a publish: Changes waiting, Publish version 2",
              "Changes waiting to be published" in text and "Publish version 2" in text)
        check("  the diff shows the new lines", "ins-diff" in text and esc(BUSINESS) in text)
        check("  the employee's page says it has unpublished changes", "Discard changes" in client.get(
              f"{page}?tab=overview").text or "unpublished" in client.get(f"{page}?tab=overview").text.lower())
        draft = client.get(tab + "&view=draft").text
        check("  the draft view has the Company layer", "Business instructions (all employees)" in draft)

        print("\nthis employee's own")
        r = post(client, f"{page}/instructions", {"scope": "employee", "text": OWN, "summary": "Ongole branch"})
        check("saved, its history kept", "ins=employee" in r.headers["location"] and db(
              urls, "SELECT instructions FROM employees WHERE id = %s", eid)[0][0] == OWN and db(
              urls, "SELECT summary FROM employee_instructions WHERE employee_id = %s", eid) == [("Ongole branch",)])
        r = post(client, f"{page}/instructions", {"scope": "employee", "text": "y" * (compose.INSTRUCTIONS_MAX + 1)})
        check(f"over {compose.INSTRUCTIONS_MAX:,}: refused", "error=" in r.headers["location"]
              and db(urls, "SELECT instructions FROM employees WHERE id = %s", eid)[0][0] == OWN)

        print("\nputting a save back")
        post(client, f"{page}/instructions", {"scope": "business", "text": BUSINESS_2, "summary": "Closed days"})
        first = db(urls, "SELECT id FROM business_instructions WHERE workspace_id = %s AND text = %s", ws, BUSINESS)[0][0]
        r = post(client, f"{page}/instructions", {"scope": "business", "restore": str(first)})
        check("the first save is back, as a new save (nothing lost)", "ins=business" in r.headers["location"]
              and db(urls, "SELECT instructions FROM workspaces WHERE id = %s", ws)[0][0] == BUSINESS
              and db(urls, "SELECT count(*) FROM business_instructions WHERE workspace_id = %s", ws)[0][0] == 3)
        r = post(client, f"{page}/instructions", {"scope": "business", "restore": "not-a-save"})
        check("  a save that isn't there: refused", "error=" in r.headers["location"])
        check("  the saves are listed with Put back", 'name="restore"' in client.get(tab).text)

        print("\npublishing")
        r = post(client, f"{page}/publish", {"tab": "instructions"})
        check("Publish version 2: back to the tab", r.status_code == 303 and "tab=instructions" in r.headers["location"]
              and "published=2" in r.headers["location"], r.headers.get("location"))
        v2 = db(urls, "SELECT system_prompt FROM employee_versions WHERE employee_id = %s AND n = 2", eid)[0][0]
        sections = [line[2:] for line in v2.splitlines() if line.startswith("# ")]
        check("  version 2: Company after Identity, the employee's own in Business, Conduct before Guardrails",
              sections.index("Identity") < sections.index("Company") < sections.index("Business")
              and sections.index("Conduct") == sections.index("Guardrails") - 1
              and BUSINESS in v2 and OWN in v2 and compose.COMPANY_LEAD in v2, sections)
        check("  version 1 is kept as it was", db(
              urls, "SELECT system_prompt FROM employee_versions WHERE employee_id = %s AND n = 1", eid)[0][0] == v1)
        text = client.get(tab).text
        check("  nothing waiting now, and the tab shows version 2's layers",
              "Changes waiting to be published" not in text and "Version 2 is published" in text
              and all(esc(l["text"][:60]) in text for l in prompt_layers(v2)))
        db(urls, "UPDATE employee_versions SET loaded_at = now() WHERE employee_id = %s AND n = 2", eid)
        check("once the phone line has loaded it: in calls since", "ins-status-in_calls" in client.get(tab).text)
        db(urls, "UPDATE employee_versions SET published_at = now() - interval '1 hour', loaded_at = NULL"
                 " WHERE employee_id = %s AND n = 2", eid)
        check("published an hour ago and never loaded: says so", "ins-status-not_loaded" in client.get(tab).text)
        post(client, f"{page}/instructions", {"scope": "business", "text": BUSINESS_2, "summary": ""})
        check("a business change after the publish makes the employee unpublished again",
              "Publish version 3" in client.get(tab).text)

        print("\ncourses and batches: only the placement job")
        db(urls, "UPDATE workspaces SET pipeline = true WHERE id = %s", ws)
        db(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on) VALUES (%s, 'Full Stack Java', current_date + 9)", ws)
        draft = client.get(tab + "&view=draft").text
        check("a solar employee in a Pipeline workspace is not given the batches", "Full Stack Java" not in draft
              and "Courses and batches" not in draft)
        db(urls, "UPDATE employees SET job_type = %s WHERE id = %s", compose.PLACEMENT_JOB, eid)
        draft = client.get(tab + "&view=draft").text
        check("  an employee on the placement job is", "Full Stack Java" in draft and "Courses and batches" in draft)
        db(urls, "UPDATE employees SET job_type = 'solar_enquiry' WHERE id = %s", eid)
        db(urls, "UPDATE workspaces SET pipeline = false WHERE id = %s", ws)
        owner = dict(client.cookies)

    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000042') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer') RETURNING 1", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000042")
        print("\na viewer")
        text = client.get(tab).text
        check("reads the instructions and what Asha is told, with nothing to edit or publish",
              "What Asha is told" in text and esc(OWN) in text and 'name="text"' not in text
              and "Publish version" not in text and 'name="restore"' not in text)
        r = post(client, f"{page}/instructions", {"scope": "business", "text": "From a viewer"})
        check("  can't save", r.status_code == 403 and db(urls, "SELECT instructions FROM workspaces WHERE id = %s",
                                                           ws)[0][0] == BUSINESS_2, r.status_code)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000043")
        print("\nsomeone from another business")
        check("can't open the tab", client.get(tab).status_code == 404)
        post(client, "/hire/new", {"words": WORDS, "website": ""})
        post(client, f"{page}/instructions", {"scope": "employee", "text": "From outside"})
        check("can't change Asha's instructions", db(urls, "SELECT instructions FROM employees WHERE id = %s", eid)[0][0] == OWN)
        check("and its own business text stays its own", db(urls, "SELECT count(*) FROM workspaces"
                                                                 " WHERE instructions = %s", BUSINESS_2)[0][0] == 1)

    with TestClient(app(), follow_redirects=False, cookies=owner) as client:
        print("\nthe owner again")
        check("the tab still opens", client.get(tab).status_code == 200)


def main() -> None:
    pure()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        started = time.perf_counter()
        flow(urls, Path(tmp))
        print(f"  ({time.perf_counter() - started:.1f} s)")
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
