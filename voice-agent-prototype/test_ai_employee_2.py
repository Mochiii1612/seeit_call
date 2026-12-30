"""AI Employee 2.0, phase 5: the whole platform end to end, against the brief's acceptance criteria, over HTTP and the
phone agent's routing, on a throwaway database. Two businesses, three employees, three industries:

- every employee has visible instructions, and the Instructions tab shows exactly what calls use (1, 2, 16);
- the business's and the employee's instructions reach the version only when published, and the agent then loads
  that version (3, runtime sync, loaded_at);
- version history, and going back to an earlier version as a draft to publish (4, 5);
- a publish that fails keeps the version calls use (17);
- documents: read, approved or not, and the facts of one not approved stay off calls (7);
- the price rule for the business and one employee, carried to the agent (10, 11);
- several industries side by side (13); nothing of one business reaches another (14);
- a version published before AI Employee 2.0 still loads and answers (15).

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_ai_employee_2.py
"""

import asyncio
import json
import os
import re
import tempfile
import warnings
from pathlib import Path

import call_fakes  # noqa: F401  (sets fake keys first)
import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402
from markupsafe import escape  # noqa: E402

import exotel_app  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402
from voice_agent import prices  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.effective_prompt import prompt_layers  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

failures = 0
CLINIC = ("Smile Dental is a dental clinic in Sampletown. Open 10 am to 8 pm, Monday to Saturday. Answer calls in "
          "Telugu and English, and take the patient's name, their problem and a good time.")
COACHING = ("Bright Minds is a coaching centre for Class 10 maths and science. Answer calls in Telugu and English and "
            "take the student's name, class and a good time to call back.")
NUMBER_A = "+918047090081"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def hire(client: TestClient, urls, name: str, words: str, business: str) -> str:
    r = post(client, "/hire/new", {"words": words, "website": ""})
    eid = r.headers["location"].split("/")[2]
    wait_for_review(client, eid)
    ready_to_go_live(urls.admin, eid)
    post(client, f"/hire/{eid}/review", {"name": name, "business_name": business, "city": "Sampletown",
                                         "opening_line": f"Namaskaram, {business} nundi {name}.", "voice": "priya",
                                         "lang_te": "1", "lang_en": "1", "primary": "te", "unknown_action": "message",
                                         "action": "next"})
    post(client, f"/hire/{eid}/advance", {"to": "number"})
    post(client, f"/hire/{eid}/number", {"option": "later"})
    post(client, f"/hire/{eid}/publish", {})
    return eid


def live(urls, eid):
    """(n, version id, prompt, settings, fact ids) of the version calls use."""
    return db(urls, "SELECT v.n, v.id, v.system_prompt, v.settings, v.fact_ids FROM employees e JOIN employee_versions v"
                    " ON v.id = e.live_version_id WHERE e.id = %s", eid)[0]


async def pick(urls, number: str, agent_settings, trana):
    router = Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=agent_settings,
                    clip=exotel_app.recorded_clip)
    return await router.pick(number, refresh=True)


def flow(urls, clips_dir: Path, agent_settings, trana) -> None:
    sender = FakeSender()

    def app():
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   NUMBERS="0", HIRE_V2="1", NUMBER_REQUESTS="0"), sender=sender, fetch=fixture_fetch)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000081")
        asha = hire(client, urls, "Asha", WORDS, "Example Solar")
        ravi = hire(client, urls, "Ravi", CLINIC, "Smile Dental")
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", asha)[0][0]
        a, r = f"/employees/{asha}", f"/employees/{ravi}"
        jobs = dict(db(urls, "SELECT name, job_type FROM employees WHERE workspace_id = %s", ws))
        check("one business, two employees in two industries (solar, clinic) (13)",
              jobs.get("Asha", "").startswith("solar") and jobs.get("Ravi", "").startswith("health"), jobs)
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, NUMBER_A, asha)

        print("\ninstructions, published, in calls (1, 2, 3, 16)")
        post(client, f"{a}/instructions", {"scope": "business", "text": "We never ask for payment on a call.",
                                           "summary": "No payments"})
        post(client, f"{a}/instructions", {"scope": "employee", "text": "Offer a free roof survey.", "summary": ""})
        n0 = live(urls, asha)[0]
        check("saved, not yet published: calls still use the same version",
              live(urls, asha)[0] == n0 and "free roof survey" not in live(urls, asha)[2])
        check("  both employees have a change to publish (the business's text is shared)",
              all("You have unpublished changes" in client.get(f"{p}?tab=overview").text for p in (a, r)))
        post(client, f"{a}/publish", {"tab": "instructions"})
        n1, v1, prompt, s, _ = live(urls, asha)
        check("published: # Company and # Business are in the version", n1 == n0 + 1
              and "We never ask for payment on a call." in prompt and "Offer a free roof survey." in prompt)
        check("  Ravi's version is untouched until he is published", "never ask for payment" not in live(urls, ravi)[2])
        picked = asyncio.run(pick(urls, NUMBER_A, agent_settings, trana))
        check("the agent loads exactly the published prompt for the number (3)",
              picked.from_database and picked.route.version_id == v1 and picked.employee.system_prompt == prompt, picked.how)
        check("  and stamps the version as in calls (runtime sync)",
              db(urls, "SELECT loaded_at IS NOT NULL FROM employee_versions WHERE id = %s", v1)[0][0])
        text = client.get(f"{a}?tab=instructions&view=live").text
        missing = [p["title"] for p in prompt_layers(prompt) if str(escape(p["text"][:60])) not in text]
        check("the Instructions tab shows every section calls use, word for word: nothing hidden (2, 16)",
              not missing and f"In calls (v{n1})" in text, missing)

        print("\nversion history and going back (4, 5)")
        fid = db(urls, "INSERT INTO facts (workspace_id, employee_id, text, position) VALUES (%s, %s,"
                       " 'Free cleaning every December.', 90) RETURNING id", ws, asha)[0][0]
        post(client, f"{a}/publish", {"tab": "knowledge"})
        n2, v2, _, _, ids2 = live(urls, asha)
        check("version with the new fact", n2 == n1 + 1 and fid in ids2)
        text = client.get(f"{a}?tab=versions").text
        check("the Versions tab lists them, with Go back on the earlier ones",
              f"Version {n1}" in text and f"Version {n2}" in text and f'name="version" value="{n1}"' in text
              and f'name="version" value="{n2}"' not in text)
        r_ = post(client, f"{a}/discard", {"tab": "versions", "version": str(n1)})
        check("Go back: version %d is the draft, calls still use version %d" % (n1, n2),
              f"restored={n1}" in r_.headers["location"] and live(urls, asha)[0] == n2
              and not db(urls, "SELECT 1 FROM facts WHERE id = %s", fid)
              and "You have unpublished changes" in client.get(f"{a}?tab=overview").text)
        post(client, f"{a}/publish", {"tab": "versions"})
        n3, v3, prompt3, _, ids3 = live(urls, asha)
        check("  published as the next version, with version %d's facts" % n1, n3 == n2 + 1 and fid not in ids3
              and "Offer a free roof survey." in prompt3)
        check("  the agent moves to it", asyncio.run(pick(urls, NUMBER_A, agent_settings, trana)).route.version_id == v3)

        print("\na publish that fails keeps the version calls use (17)")
        steps = db(urls, "SELECT steps::text FROM employees WHERE id = %s", asha)[0][0]
        db(urls, "UPDATE employees SET steps = '[]'::jsonb WHERE id = %s", asha)  # no call script: not ready
        r_ = post(client, f"{a}/publish", {"tab": "overview"})
        check("refused, saying what is missing", "error=" in r_.headers["location"], r_.headers["location"])
        check("  calls keep the last good version", live(urls, asha)[1] == v3
              and asyncio.run(pick(urls, NUMBER_A, agent_settings, trana)).route.version_id == v3)
        db(urls, "UPDATE employees SET steps = %s::jsonb WHERE id = %s", steps, asha)

        print("\ndocuments (7)")
        doc = db(urls, "INSERT INTO knowledge_sources (workspace_id, employee_id, kind, filename, status, fetched_at)"
                       " VALUES (%s, %s, 'file', 'price-list.pdf', 'ready', now()) RETURNING id", ws, asha)[0][0]
        dfact = db(urls, "INSERT INTO facts (workspace_id, employee_id, source_id, text, position) VALUES (%s, %s, %s,"
                         " 'Panels carry a 25-year warranty.', 91) RETURNING id", ws, asha, doc)[0][0]
        text = client.get(f"{a}?tab=knowledge").text
        check("a new document after go-live: read, not approved, its fact kept off calls",
              "price-list.pdf" in text and "Not approved: its facts stay off calls" in text
              and "From a document not approved yet" in text and "1 document not approved" in text)
        post(client, f"{a}/publish", {"tab": "knowledge"})
        check("  a publish leaves it out", dfact not in live(urls, asha)[4])
        post(client, f"{a}/documents", {"source": str(doc), "action": "approve"})
        check("approved (by whom, when)", db(urls, "SELECT approved_at IS NOT NULL AND approved_by IS NOT NULL FROM"
                                                   " knowledge_sources WHERE id = %s", doc)[0][0])
        post(client, f"{a}/publish", {"tab": "knowledge"})
        check("  the next publish puts its fact in calls", dfact in live(urls, asha)[4])
        post(client, f"{a}/documents", {"source": str(doc), "action": "unapprove"})
        post(client, f"{a}/publish", {"tab": "knowledge"})
        check("taken off calls: out again", dfact not in live(urls, asha)[4])

        print("\nprices (10, 11)")
        post(client, f"{r}/prices", {"own": "say", "business": "team"})
        post(client, f"{a}/publish", {"tab": "knowledge"})
        post(client, f"{r}/publish", {"tab": "knowledge"})
        _, _, pa, sa, _ = live(urls, asha)
        _, _, pr, sr, _ = live(urls, ravi)
        check("the business: never a price; Ravi's own: says prices", sa["price_policy"] == "team"
              and prices.RULES["team"] in pa and sr["price_policy"] == "say" and prices.RULES["say"] in pr)
        picked = asyncio.run(pick(urls, NUMBER_A, agent_settings, trana))
        check("  the agent carries Asha's rule (a caller's price question goes to the team)",
              picked.employee.price_policy == "team", picked.employee.price_policy)

        print("\na version from before AI Employee 2.0 (15)")
        old_prompt = re.sub(r"\n\n# (Company|Business|Prices|Conduct|Profile|Offerings)\n.*?(?=\n\n# |\Z)", "",
                            live(urls, asha)[2], flags=re.S)
        old_settings = {k: v for k, v in live(urls, asha)[3].items() if k != "price_policy"}
        clip = db(urls, "SELECT greeting_clip FROM employee_versions WHERE id = %s", live(urls, asha)[1])[0][0]
        vold = db(urls, "INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids,"
                        " greeting_clip) VALUES (%s, %s, 99, %s, %s, '{}', %s) RETURNING id", ws, asha,
                  json.dumps(old_settings), old_prompt, clip)[0][0]
        db(urls, "UPDATE employees SET live_version_id = %s WHERE id = %s", vold, asha)
        picked = asyncio.run(pick(urls, NUMBER_A, agent_settings, trana))
        check("  still loads and answers, saying prices as before", picked.from_database
              and picked.route.version_id == vold and picked.employee.price_policy == "say"
              and "# Conduct" not in picked.employee.system_prompt, picked.how)
        check("  and its page still opens", all(client.get(f"{a}?tab={t}").status_code == 200
                                                 for t in ("overview", "knowledge", "instructions", "actions", "versions")))
        db(urls, "UPDATE employees SET live_version_id = %s WHERE id = %s", live(urls, asha)[1], asha)
        owner_a = dict(client.cookies)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000083")
        print("\nanother business (13, 14)")
        maya = hire(client, urls, "Maya", COACHING, "Bright Minds")
        ws_b = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", maya)[0][0]
        check("a third industry (coaching), its own workspace",
              db(urls, "SELECT job_type FROM employees WHERE id = %s", maya)[0][0].startswith("education") and ws_b != ws)
        post(client, "/business/offerings", {"name": "Class 10 crash course", "status": "approved"})
        before = live(urls, asha)
        pages = [f"{a}?tab={t}" for t in ("overview", "knowledge", "instructions", "actions", "versions", "behaviour")]
        check("Example Solar's employee pages are not found", all(client.get(p).status_code == 404 for p in pages))
        text = client.get("/business").text
        check("its Business page shows only its own", "Class 10 crash course" in text and "Example Solar" not in text)
        for path, data in ((f"{a}/instructions", {"scope": "business", "text": "Hijacked."}),
                           (f"{a}/instructions", {"scope": "employee", "text": "Hijacked."}),
                           (f"{a}/documents", {"source": str(doc), "action": "approve"}),
                           (f"{a}/discard", {"version": str(n1)}), (f"{a}/prices", {"own": "say", "business": "say"}),
                           (f"{a}/publish", {"tab": "overview"})):
            post(client, path, data)
        after = db(urls, "SELECT instructions, price_policy FROM workspaces WHERE id = %s", ws)[0]
        check("  and nothing it sends changes Example Solar", live(urls, asha)[:2] == before[:2]
              and after == ("We never ask for payment on a call.", "team")
              and db(urls, "SELECT instructions FROM employees WHERE id = %s", asha)[0][0] == "Offer a free roof survey."
              and db(urls, "SELECT approved_at FROM knowledge_sources WHERE id = %s", doc)[0][0] is None, after)
        check("  and its own instructions and offerings never reach Example Solar's prompt",
              "crash course" not in live(urls, asha)[2])

    with TestClient(app(), follow_redirects=False, cookies=owner_a) as client:
        acts = {x[0] for x in db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s", ws)}
        check("\nevery change is in Example Solar's Activity", {"business.instructions", "employee.instructions",
              "employee.published", "employee.restored", "document.approved", "document.unapproved",
              "business.prices", "employee.prices"} <= acts, acts)
        check("  and none of Bright Minds' are", not {x[0] for x in db(
            urls, "SELECT action FROM activity_log WHERE workspace_id = %s AND action LIKE 'offering.%%'", ws)})


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        agent_settings = load_settings()
        clips = Path(tmp) / "clips"
        clips.mkdir()
        flow(urls, clips, agent_settings, load_employee(agent_settings, "default"))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
