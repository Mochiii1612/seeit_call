"""Nothing is left of the flats-builder demo: the agent used to speak for a made-up builder,
"Trana" + " Homes", selling flats in Hyderabad. No network, no API key.

  * every text file of this project, and of the trana/ website beside it when it is there,
    is free of the old name, in English and in the Indian scripts it was written in;
  * everything the phone agent sends the model (the system prompt with the search rules, and
    the per-turn notes in all six languages, with the shipped facts) is free of the flats too.

Not read: .env files (secrets), venv/, node_modules/, logs/ and recordings/ (old calls, not
shipped), the website's server/data/ (real enquiries), and binary files. The greeting, nudge
and goodbye clips are audio; their text is in voice_agent/employee.py, style.py and
goodbye.py, which are scanned.

    python test_no_trana_homes.py
"""

import re
import sys
import tempfile
from pathlib import Path

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from exotel_app import call_notes, turn_instructions
from voice_agent.config import load_settings
from voice_agent.employee import default_employee
from voice_agent.facts import FactStore

ROOT = Path(__file__).resolve().parent
SITE = ROOT.parent / "trana"

# Built from pieces, so that this file does not match itself. Spaces and hyphens between the
# words count; an underscore does not, so this test's own file name is not a mention.
OLD_NAME = re.compile("|".join((
    r"trana[\s-]*" + "homes",
    "ट्राना" + r"\s*" + "होम्स",
    "ట్రానా" + r"\s*" + "హోమ్స్",
    "ட்ரானா" + r"\s*" + "ஹோம்ஸ்", "டிரானா" + r"\s*" + "ஹோம்ஸ்",
    "ಟ್ರಾನಾ" + r"\s*" + "ಹೋಮ್ಸ್",
    "ട്രാന" + r"\s*" + "ഹോംസ്",
)), re.IGNORECASE)
# What the flats demo talked about. Checked only in what reaches the model: the README still
# tells the story of the Hyderabad beaches the model once invented, and that is history.
OLD_BUSINESS = re.compile(r"\b(" + "|".join(("flats?", "bhk", "site visits?", "hyderabad", "kukatpally",
                                              "emi", "real estate", "apartments?", "possession",
                                              "builder")) + r")\b", re.IGNORECASE)

SKIP_DIRS = {".git", "venv", ".venv", "node_modules", "__pycache__", "logs", "recordings", "dist",
             "build", ".pytest_cache", ".vscode", ".idea"}
BINARY = {".wav", ".mp3", ".ogg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svgz", ".pdf",
          ".woff", ".woff2", ".ttf", ".otf", ".db", ".db-shm", ".db-wal", ".sqlite", ".pyc", ".zip",
          ".gz"}

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def is_secret(path: Path) -> bool:
    return path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example")


def text_files(top: Path, skip: tuple[Path, ...] = ()) -> list[Path]:
    found = []
    for path in sorted(top.rglob("*")):
        parts = set(path.relative_to(top).parts[:-1])
        if (not path.is_file() or parts & SKIP_DIRS or is_secret(path) or path.suffix.lower() in BINARY
                or "".join(path.suffixes[-2:]).lower() in BINARY
                or any(path.is_relative_to(s) for s in skip)):
            continue
        found.append(path)
    return found


def mentions(path: Path) -> list[str]:
    """Where `path` names the old business, as "file:line" (the line itself is not shown)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if b"\0" in raw[:8192]:
        return []
    text = raw.decode("utf-8", errors="replace")
    return [f"{path.name}:{text.count(chr(10), 0, m.start()) + 1}" for m in OLD_NAME.finditer(text)]


def files() -> None:
    print("no file names the old business")
    project = text_files(ROOT)
    check(f"this project: {len(project)} text files read", len(project) > 40, len(project))
    check("including the prompts, the clip texts and the shipped facts",
          {"employee.py", "style.py", "goodbye.py", "llm.py", "facts.py", "facts.json"}
          <= {p.name for p in project})
    found = [hit for path in project for hit in mentions(path)]
    check("none in this project", not found, found[:10])

    if (SITE / "package.json").is_file():
        site = text_files(SITE, skip=(SITE / "server" / "data",))
        found = [hit for path in site for hit in mentions(path)]
        check(f"none on the website beside it ({len(site)} text files)", not found, found[:10])
    else:
        print("  (no trana/ website beside this project: skipped)")

    probe = ["Trana" + " Homes", "trana" + "  " + "HOMES", "trana-" + "homes", "ట్రానా" + " హోమ్స్",
             "ट्राना" + "होम्स"]
    check("the check itself finds each spelling", all(OLD_NAME.search(p) for p in probe),
          [p for p in probe if not OLD_NAME.search(p)])
    with tempfile.TemporaryDirectory() as tmp:
        planted = Path(tmp) / "notes.md"
        planted.write_text("line one\nCall " + "Trana" + " Homes today\n", encoding="utf-8")
        (Path(tmp) / ".env").write_text("NAME=" + "Trana" + " Homes\n", encoding="utf-8")
        check("and in a file, by line, never reading a .env",
              [hit for path in text_files(Path(tmp)) for hit in mentions(path)] == ["notes.md:2"])


def model_input() -> None:
    print("\nnothing the model is sent is about flats")
    employee = default_employee(load_settings())  # with a search key: the longest prompt
    check("the system prompt (with the search rules)",
          not OLD_NAME.search(employee.system_prompt) and not OLD_BUSINESS.search(employee.system_prompt),
          OLD_BUSINESS.findall(employee.system_prompt))
    store = FactStore(ROOT / "data" / "facts.json")
    check("the shipped facts are Trana's", store.employee == "Trana", store.employee)
    for language in employee.languages:
        for question in ("Hello, how are you?", "What does Trana do?", "How much does it cost?"):
            hits = store.given(question)
            notes = "\n".join(call_notes(store, hits, language) + [m["content"] for m in turn_instructions(
                store, hits, language, employee.languages, "context")])
            bad = OLD_NAME.findall(notes) + OLD_BUSINESS.findall(notes)
            if bad:
                check(f"{language}: {question}", False, bad)
                break
        else:
            check(f"{language}: the per-turn notes", True)
    spoken = [employee.greeting_text, employee.nudge_text]
    check("the greeting and the nudge", not any(OLD_NAME.search(t) or OLD_BUSINESS.search(t) for t in spoken),
          spoken)


def main() -> None:
    files()
    model_input()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
