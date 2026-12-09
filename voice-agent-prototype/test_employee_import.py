"""An employee moved into Postgres (dashboard/import_employee.py) answers exactly as its files do:
the EmployeeConfig routing builds from the published version (voice_agent/routing.py,
employee_db.py) matches load_employee's, field by field. Needs the laptop's Postgres
(dev/compose.yaml); makes and drops its own database. No network, no API key.

A made-up business (Example Solar) always; and, on a laptop that has them, the real private
files of data/private/employees/<id>/ for every employee there (nothing of theirs is printed).

    python test_employee_import.py
"""

import asyncio
import json
import os
import sys
import tempfile
import wave
from pathlib import Path

os.environ.update({"SARVAM_API_KEY": "sarvam-test", "GROQ_API_KEY": "groq-test", "CARTESIA_API_KEY": "cartesia-test",
                   "TTS_BACKEND": "sarvam"})

import psycopg  # noqa: E402

from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import greeting_file, load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / "data" / "private" / "employees"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def example_employee(folder: Path) -> None:
    """Example Solar: made-up facts, the real solar template, a silent greeting clip."""
    (folder / "examplesolar").mkdir(parents=True)
    (folder / "examplesolar" / "employee.json").write_text(json.dumps(
        {"template": "solar_inbound", "business": "Example Solar", "city": "Sampletown",
         "areas": ["Old Town", "Lake View Colony", "old town", " "]}))
    facts = [{"id": "ex-01", "topic": "About", "text": "Example Solar installs rooftop solar in Sampletown.",
              "keywords": [], "pinned": True, "source": "made up for tests"},
             {"id": "ex-02", "topic": "Subsidy", "text": "Homes can get a government subsidy for rooftop solar.",
              "keywords": ["subsidy", "సబ్సిడీ"]},
             {"id": "ex-03", "topic": "Hours", "text": "The office is open 9 to 6, Monday to Saturday.",
              "keywords": ["time", "open"]}]
    (folder / "examplesolar" / "facts.json").write_text(json.dumps({"employee": "Example Solar", "facts": facts}))
    greeting = "Hello, this is the AI assistant for Example Solar. How can I help you with solar today?"
    silent(folder / "examplesolar" / greeting_file(greeting, "sarvam"))


def silent(path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000)
        w.writeframes(b"\x00\x00" * 2400)


def read_clip(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def compare(label: str, from_files, from_db) -> None:
    same = lambda a, b: a == b  # noqa: E731
    check(f"{label}: the system prompt", same(from_files.system_prompt, from_db.system_prompt))
    check(f"{label}: the greeting", same(from_files.greeting_text, from_db.greeting_text))
    check(f"{label}: the languages", same(from_files.languages, from_db.languages),
          (from_files.languages, from_db.languages))
    check(f"{label}: the details it collects", same(from_files.details, from_db.details))
    check(f"{label}: the facts, in order, with their ids, keywords, pins and sources",
          same([f.as_dict() for f in from_files.facts.facts], [f.as_dict() for f in from_db.facts.facts]))
    check(f"{label}: the facts as the prompt gives them",
          same(from_files.facts.prompt(from_files.facts.search("subsidy")),
               from_db.facts.prompt(from_db.facts.search("subsidy"))))
    check(f"{label}: the business, its example and exact lines, style notes",
          (from_files.business, from_files.examples, from_files.exact_lines, from_files.style_notes)
          == (from_db.business, from_db.examples, from_db.exact_lines, from_db.style_notes))
    check(f"{label}: web search, locality, refusal line, only-facts, nudge, voice",
          (from_files.web_search, from_files.keeps_locality, from_files.refusal_line, from_files.facts.only_facts,
           from_files.nudge_text, from_files.voice)
          == (from_db.web_search, from_db.keeps_locality, from_db.refusal_line, from_db.facts.only_facts,
              from_db.nudge_text, from_db.voice))
    check(f"{label}: the same greeting clip", from_files.greeting_clip == from_db.greeting_clip,
          (from_files.greeting_clip, from_db.greeting_clip))
    check(f"{label}: its facts cannot be edited (a version never changes)", raises(lambda: from_db.facts.save()))


def raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


async def through_routing(urls, settings, fallback, number: str, clip=read_clip):
    router = Router(urls.agent, fallback=fallback, fallback_prompt=b"fallback", settings=settings, clip=clip)
    return await router.pick(number)


def import_and_compare(urls, folder: Path, employee_id: str, number: str, label: str, clip=read_clip):
    os.environ["EMPLOYEES_DIR"] = str(folder)
    settings = load_settings()
    from_files = load_employee(settings, employee_id)
    bundle = import_employee.export(employee_id)
    ids = import_employee.load(urls.admin, json.loads(json.dumps(bundle)), owner_email=f"{employee_id}@example.com",
                               number=number)
    picked = asyncio.run(through_routing(urls, settings, load_employee(settings, "default"), number, clip))
    check(f"{label}: routing picked the imported version from Postgres", picked.from_database, picked.how)
    if picked.from_database:
        compare(label, from_files, picked.employee)
    return ids


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        example_employee(folder)
        print("Example Solar, made up")
        ids = import_and_compare(urls, folder, "examplesolar", "+918000000001", "Example Solar")

        print("\nthe import")
        with psycopg.connect(urls.admin) as conn:
            role = conn.execute("SELECT role FROM memberships WHERE workspace_id = %s AND user_id = %s",
                                (ids["workspace_id"], ids["user_id"])).fetchone()
            check("the owner's Google address owns the workspace", role == ("owner",), role)
            email = conn.execute("SELECT email, google_sub FROM users WHERE id = %s", (ids["user_id"],)).fetchone()
            check("a new owner is made by email only, for Google to link on first sign-in",
                  email == ("examplesolar@example.com", None), email)
            fields = conn.execute("SELECT key FROM employee_fields WHERE employee_id = %s ORDER BY position",
                                  (ids["employee_id"],)).fetchall()
            check("its fields are the template's details, in order",
                  [k for (k,) in fields] == ["name", "locality", "callback_time", "monthly_bill", "roof_type",
                                             "ownership", "subsidy_interest"], fields)
            live = conn.execute("SELECT status, live_version_id FROM employees WHERE id = %s",
                                (ids["employee_id"],)).fetchone()
            check("the employee is live on version 1", live == ("live", ids["version_id"]), live)
            logged = conn.execute("SELECT action FROM activity_log WHERE workspace_id = %s",
                                  (ids["workspace_id"],)).fetchall()
            check("the import is in the workspace's activity log", logged == [("employee.imported",)], logged)
        try:
            import_employee.load(urls.admin, import_employee.export("examplesolar"),
                                 owner_email="other@example.com", number="+918000000001")
            again = False
        except SystemExit:
            again = True
        with psycopg.connect(urls.admin) as conn:
            count = conn.execute("SELECT count(*) FROM workspaces").fetchone()[0]
        check("importing the same number again changes nothing", again and count == 1, count)

        private = sorted(p.name for p in PRIVATE.glob("*") if (p / "employee.json").exists()) if PRIVATE.exists() else []
        for n, employee_id in enumerate(private, 2):
            print(f"\nthe private employee #{n - 1} on this laptop (data/private/employees)")
            # Its greeting is recorded on the server only; the path is still compared.
            import_and_compare(urls, PRIVATE, employee_id, f"+91800000000{n}", f"private #{n - 1}",
                               clip=lambda path: b"recorded on the server")
        if not private:
            print("\n(no private employees on this machine: only the made-up one was checked)")

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
