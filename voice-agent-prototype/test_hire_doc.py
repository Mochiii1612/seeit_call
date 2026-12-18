"""The hire chat's document: an owner gives a brochure, price list or notes (PDF, Word, .txt, .md)
in place of answering every question. /hire/read says what it answers (no AI action), the chat
asks only the rest, and /hire/new drafts from the answers and the whole document, each fact
from it labelled with the file's name. Against a throwaway database, with the stand-in assistant.

    python test_hire_doc.py
"""

import json
import re
import sys
import tempfile
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import drafting, grounding, knowledge  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings, sign_in  # noqa: E402
from test_dashboard_hire import docx, fixture_fetch  # noqa: E402
from test_hire_v2 import db, wait_for_review  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


BRIEF = """# Lens & Light Studio

We are a photography studio in Kukatpally, Hyderabad. We shoot weddings, pre-wedding shoots and baby photoshoots.

## Packages
- Wedding (one day, two photographers): **₹45,000**
- Pre-wedding shoot: ₹18,000

## Timings
Open 10 am to 8 pm, Tuesday to Sunday. Closed on Mondays.

## For the phone assistant
Answer calls in Telugu and English. Ask every caller for their name, the event date and the city of the event.
Never promise a discount on the phone.
"""


def multipart(pairs: list[tuple[str, str]], filename: str = "", data: bytes = b"") -> tuple[bytes, str]:
    boundary = "----callvilo-doc-boundary"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in pairs]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="doc"; filename="{filename}"\r\n'
                 f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def send(client: TestClient, path: str, pairs: list, filename: str = "", data: bytes = b"", csrf: bool = True):
    pairs = pairs + ([("csrf", client.cookies.get("cv_csrf"))] if csrf else [])
    body, kind = multipart(pairs, filename, data)
    return client.post(path, content=body, headers={"content-type": kind, "origin": "http://testserver"})


def parts() -> None:
    print("what a document answers")
    lines = knowledge.file_lines("brief.md", BRIEF.encode())
    check("Markdown: headings as '## ', bold marks gone", lines[0] == "## Lens & Light Studio"
          and "- Wedding (one day, two photographers): ₹45,000" in lines, lines[:4])
    found = drafting.doc_brief(lines)
    check("the business: its title and what it is",
          found["biz"] == "Lens & Light Studio. We are a photography studio in Kukatpally, Hyderabad", found["biz"])
    check("services and prices, in its words", "We shoot weddings" in found["offer"] and "₹45,000" in found["offer"]
          and "₹18,000" in found["offer"] and "Kukatpally" not in found["offer"], found["offer"])
    check("the timings, every line of them, no doubled 'open'",
          found["hours"] == "10 am to 8 pm, Tuesday to Sunday. Closed on Mondays", found["hours"])
    check("the languages it says to speak", found["lang"] == ["te", "en"], found["lang"])
    check("what to ask: a known box ticked, the rest in its words", found["ask"] == ["name"]
          and found["ask_more"] == "event date, city of the event", (found["ask"], found["ask_more"]))
    check("a rule to follow", found["words"] == "Never promise a discount on the phone.", found["words"])
    check("an instruction is never a service", "Answer calls" not in found["offer"])
    thin = drafting.doc_brief(["Sunrise Solar", "We install rooftop solar for homes.",
                               "Our clinic team speaks to families across Tamil Nadu.", "Mail us at info@sunrise.com"])
    check("a place isn't a language, an email isn't a website", thin["lang"] == [] and thin["website"] == "", thin)
    check("what it doesn't say is left empty", thin["hours"] == "" and thin["ask"] == [] and thin["words"] == "", thin)
    check("a website it names", drafting.doc_brief(["Visit www.sunrise-solar.in for more."])["website"]
          == "www.sunrise-solar.in")
    word = drafting.doc_brief(knowledge.file_lines("brief.docx", docx([("Heading1", "Example Dental Clinic"),
                              ("", "We are a family dental clinic in Ameerpet."), ("", "Cleaning is ₹800.")])))
    check("a Word file too", word["biz"] == "Example Dental Clinic. We are a family dental clinic in Ameerpet"
          and word["offer"] == "Cleaning is ₹800.", word)


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake"),
                     sender=sender, fetch=fixture_fetch)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000031")
        print("\nthe start form")
        text = client.get("/hire").text
        check("sends files: multipart, a document box", 'enctype="multipart/form-data"' in text
              and 'type="file" name="doc"' in text and 'accept=".pdf,.docx,.txt,.md' in text)
        check("the questions it may still ask, worded for a document", text.count("data-doc-ask=") >= 3)

        print("\n/hire/read")
        r = send(client, "/hire/read", [], "brief.md", BRIEF.encode())
        data = r.json()
        check("read: what it answers, and how much it has", r.status_code == 200 and data["ok"]
              and data["name"] == "brief.md" and data["passages"] >= 3
              and data["found"]["biz"].startswith("Lens & Light Studio") and data["found"]["lang"] == ["te", "en"], data)
        check("no AI action used", db(urls, "SELECT count(*) FROM assistant_usage")[0][0] == 0
              if db(urls, "SELECT to_regclass('assistant_usage')")[0][0] else True)
        r = send(client, "/hire/read", [], "shop.jpg", b"\xff\xd8\xff")
        check("a photo: said why, as JSON", r.status_code == 400 and not r.json()["ok"]
              and "Photos can't be read" in r.json()["error"], r.text)
        r = send(client, "/hire/read", [], "empty.txt", b"")
        check("an empty file: said so", r.status_code == 400 and "empty" in r.json()["error"], r.text)
        r = send(client, "/hire/read", [], "brief.md", BRIEF.encode(), csrf=False)
        check("without the form's token: refused", r.status_code == 413 and not r.json()["ok"])
        check("  nothing made by reading", db(urls, "SELECT count(*) FROM employees")[0][0] == 0)

        print("\nDraft, with the document")
        r = send(client, "/hire/new", [("biz", ""), ("offer", ""), ("hours", ""), ("lang", "te"), ("lang", "en"),
                                       ("ask", "name"), ("ask_more", ""), ("website", ""), ("words", "")],
                 "shop.jpg", b"\xff\xd8\xff")
        check("a document it can't read: said so, nothing made", r.status_code == 400 and "shop.jpg" in r.text
              and "Photos can&#39;t be read" in r.text and db(urls, "SELECT count(*) FROM employees")[0][0] == 0,
              r.status_code)
        r = send(client, "/hire/new", [("biz", ""), ("offer", ""), ("hours", "9 am to 9 pm, every day"),
                                       ("lang", "hi"), ("ask", "callback"), ("ask_more", ""), ("website", ""),
                                       ("words", "")], "brief.md", BRIEF.encode())
        check("to its drafting page", r.status_code == 303 and r.headers["location"].endswith("/drafting"),
              r.status_code)
        eid = r.headers["location"].split("/")[2]
        words = db(urls, "SELECT description FROM employees WHERE id = %s", eid)[0][0]
        check("empty boxes take the document's words; the owner's answers stand",
              "Our business: Lens & Light Studio" in words and "₹45,000" in words
              and "We are open 9 am to 9 pm, every day." in words and "Answer calls in Hindi." in words
              and "a good time to call back" in words and "Telugu" not in words, words)
        src = db(urls, "SELECT filename, status, passages FROM knowledge_sources WHERE employee_id = %s AND kind = 'file'", eid)
        check("the document kept as a source, read", len(src) == 1 and src[0][:2] == ("brief.md", "ready")
              and len(src[0][2]) >= 3, src)
        text = client.get(f"/hire/{eid}/drafting").text if client.get(f"/hire/{eid}/drafting").status_code == 200 else ""
        if text:
            check("the drafting page names it", "Read your document" in text and "brief.md" in text, text[:300])
        text = wait_for_review(client, eid)
        check("then its review", "Review your AI employee" in text, text[:200])
        facts = db(urls, "SELECT text, source_kind, source_note FROM facts WHERE employee_id = %s", eid)
        check("facts from the document, labelled with its name", any(f[1] == "file" and f[2] == "From: brief.md"
              and "₹18,000" in f[0] for f in facts), facts)
        check("its facts counted on it", db(urls, "SELECT facts_found FROM knowledge_sources WHERE employee_id = %s"
                                                  " AND kind = 'file'", eid)[0][0] > 0)
        given = [p["text"] for (ps,) in db(urls, "SELECT passages FROM knowledge_sources WHERE employee_id = %s", eid)
                 for p in ps]
        loose = [f"{n!r} in {t!r}" for (t, kind, _) in facts if kind in ("owner", "file")
                 for n in grounding.unsupported_numbers(t, given)]
        check("EVERY NUMBER IN A FACT IS IN THE OWNER'S WORDS OR THE DOCUMENT", loose == [], loose)

        r = client.post("/hire/new", data={"csrf": client.cookies.get("cv_csrf"), "biz": "Example Tiles, floor tiles",
                                           "lang": "en", "ask": "name"}, headers={"origin": "http://testserver"})
        check("the plain form, no document, still drafts", r.status_code == 303, r.status_code)
        eid2 = r.headers["location"].split("/")[2]
        check("  with no document source", db(urls, "SELECT count(*) FROM knowledge_sources WHERE employee_id = %s"
                                                     " AND kind = 'file'", eid2)[0][0] == 0)


def main() -> None:
    parts()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
