"""Phase 8c: the Privacy policy and Terms (/privacy, /terms): public, naming who runs Callvilo from the
LEGAL_* settings and leaving out what is not set; Google's Limited Use statement; linked from the sign-in
page and the landing page. And the promises they make, checked against the code, so a change to the
code that breaks one fails here: 90 days for call data, 7 for test call transcripts, 5-minute sign-in
codes, the two Google Calendar permissions, no analytics.

No network. Needs the laptop's Postgres (dev/compose.yaml).

    python test_legal_pages.py
"""

import re
import sys
import warnings
from dataclasses import replace
from pathlib import Path

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import auth, gcal  # noqa: E402
from dashboard import test_calls as dashboard_test_calls  # noqa: E402
from dashboard.config import ConfigError  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from voice_agent import call_records  # noqa: E402
from voice_agent.pricing import load_pricing, rupees  # noqa: E402

HERE = Path(__file__).resolve().parent
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def main() -> None:
    print("what the pages promise, against the code")
    check("call data and recordings: 90 days", call_records.KEEP_DAYS == 90)
    sql = (HERE / "dashboard/migrations/0021_test_calls.sql").read_text()
    check("test call transcripts: 7 days", "interval '7 days'" in sql)
    check("sign-in codes: 5 minutes", auth.CODE_TTL_S == 300)
    calls_out_sql = (HERE / "dashboard/migrations/0024_calls_out.sql").read_text()
    check("the do-not-call list is kept (no prune deletes from it); finished queued calls go after 90 days",
          not re.search(r"DELETE FROM do_not_call", calls_out_sql) and "closed_at < now() - interval '90 days'" in calls_out_sql)
    check("Google Calendar: only its own calendar and free/busy (plus sign-in's openid and email)",
          set(gcal.SCOPES.split()) == {"openid", "email", "https://www.googleapis.com/auth/calendar.app.created",
                                        "https://www.googleapis.com/auth/calendar.freebusy"}, gcal.SCOPES)
    pages = " ".join(p.read_text() for p in (HERE / "dashboard/templates").glob("*.html")) \
        + (HERE / "site/index.html").read_text()
    scripts = " ".join(re.findall(r"<script[^>]*>", pages, re.I))
    # Razorpay's checkout (Numbers & credits, Pay) is the one script from elsewhere: a payment processor the
    # Privacy policy names, not analytics.
    check("no analytics or advertising script anywhere: every script is our own, or Razorpay's checkout",
          scripts and all("src=" not in tag or re.search(r'src="(/static/|/site/|\{\{|https://checkout\.razorpay\.com/v1/checkout\.js")', tag)
                          for tag in re.findall(r"<script[^>]*>", pages, re.I))
          and not re.search(r"gtag|googletagmanager|plausible|umami|facebook\.net|hotjar", pages, re.I), scripts)
    check("and the Privacy policy names Razorpay", "<strong>Razorpay</strong>" in (HERE / "dashboard/templates/privacy.html").read_text())

    with throwaway_database() as urls:
        base = settings(urls.dashboard)
        print("\nthe pages, signed out")
        with TestClient(create_app(base, watch_notices=False), follow_redirects=False) as client:
            for path in ("/privacy", "/terms"):
                r = client.get(path)
                check(f"{path}: shown without signing in, and indexable", r.status_code == 200
                      and '<meta name="robots" content="index">' in r.text, r.status_code)
            privacy = text_of(client.get("/privacy").text)
            terms = text_of(client.get("/terms").text)
            check("both name who runs it, the address, the contact email and the grievance officer",
                  all(w in page for page in (privacy, terms) for w in (
                      "Example Callvilo Pvt Ltd", "1 Example Road, Sampletown 500001", "privacy@example.com",
                      "Grievance officer: Example Officer")))
            check("the Privacy policy: Google's Limited Use statement, word for word",
                  "Callvilo’s use and transfer to any other app of information received from Google APIs will adhere "
                  "to the Google API Services User Data Policy , including the Limited Use requirements." in privacy)
            check("  calendar: its own calendar only, busy times never event details",
                  "create one calendar named “Callvilo”" in privacy and "never the titles, guests or details" in privacy)
            check("  retention as built: 90 days, 7 days, 5 minutes",
                  "deleted 90 days after the call" in privacy and "deleted after 7 days" in privacy
                  and "do-not-call list: kept until the business takes it off" in privacy
                  and "valid for 5 minutes" in privacy)
            check("  AI callbacks: only when asked, says it is an AI, the limits as built (Phase 9c)",
                  "call them back from the business’s number" in privacy and "that it is an AI" in privacy
                  and "at most 3 times for each request" in privacy and "at most 3 times in 7 days" in privacy)
            check("  reminder calls: the day before a visit, says it is an AI, never changes the booking (Phase 9d)",
                  "check the time still works" in privacy and "never changes the booking itself" in privacy)
            check("  campaigns: a business's own uploaded list, kept until it deletes it (Phase 10a)",
                  "upload a list of people it wants its AI employee to call" in privacy
                  and "A campaign’s list of people to call: kept until the business deletes the campaign." in privacy)
            check("  who else handles it, and no selling or training", all(
                  w in privacy for w in ("Hostinger", "Vobiz", "Sarvam AI", "Cartesia", "Google", "Mumbai, India",
                                         "don’t sell personal data", "don’t use calls to train AI models")))
            check("  callers sent to the business first; the Data Protection Board named",
                  "pass your request to that business" in privacy and "Data Protection Board of India" in privacy)
            prices = load_pricing()
            check("the Terms: prices from pricing.json, per second, test call limits from the code",
                  (f"{rupees(prices.one_rate)} a minute for every voice" in terms if prices.one_rate else
                   f"{rupees(prices.per_minute['standard'])} a minute for a Starter voice" in terms
                   and f"{rupees(prices.per_minute['premium'])} a minute for a Premium voice" in terms)
                  and "by the second" in terms
                  and f"up to {dashboard_test_calls.TEST_SECONDS_A_CALL // 60} minutes a call" in terms
                  and f"{dashboard_test_calls.TEST_SECONDS_A_DAY // 60} minutes a day" in terms)
            check("  the 6 PM rent stop, as rent_notices does it", "by 6 PM India time on that date" in terms)
            check("  Indian law, the courts at the city set", "laws of India, and the courts at Sampletown" in terms)
            login = client.get("/login").text
            check("the sign-in page links both", 'href="/terms"' in login and 'href="/privacy"' in login)

        print("\nnothing set (production before ./deploy.sh legal)")
        bare = replace(base, legal={"name": "", "address": "", "contact": "", "grievance": "", "city": ""})
        with TestClient(create_app(bare, watch_notices=False), follow_redirects=False) as client:
            privacy = text_of(client.get("/privacy").text)
            terms = text_of(client.get("/terms").text)
            check("no Example names, no empty 'Email:' or grievance line, no courts' city",
                  "Example" not in privacy + terms and "Email:" not in privacy and "Grievance officer:" not in privacy
                  and "courts at" not in terms and "Callvilo (“Callvilo”, “we”)" in privacy)

    print("\nthe settings")
    for key, value in (("LEGAL_NAME", 'Bad "name"'), ("LEGAL_ADDRESS", "a\nb"), ("CONTACT_EMAIL", "nobody"),
                       ("LEGAL_CITY", "x" * 61), ("LEGAL_NAME", "Shop's $ name")):
        try:
            settings("postgresql://x/y", **{key: value})
            said = ""
        except ConfigError as exc:
            said = str(exc)
        check(f"{key}={value[:20]!r}: refused", key in said, said)

    print("\nthe landing page")
    landing = (HERE / "site/index.html").read_text()
    check("its footer links both", "https://app.callvilo.tech/privacy" in landing and "https://app.callvilo.tech/terms" in landing)
    caddy = (HERE / "deploy/Caddyfile").read_text()
    check("callvilo.tech/privacy and /terms send people to them",
          "redir /privacy https://app.callvilo.tech/privacy" in caddy and "redir /terms https://app.callvilo.tech/terms" in caddy)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
