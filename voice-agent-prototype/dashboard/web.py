"""The dashboard's pages: sign-in, and the app shell (sidebar and a page per section).

Server-rendered HTML (Jinja2, autoescaped), one stylesheet, one small script; no build step,
nothing loaded from another site (Content-Security-Policy: 'self' only), except Razorpay's checkout
on Numbers & credits when paying online is on (PAY_SOURCES, dashboard/payments.py).

Every form POST carries a CSRF token that must match the cv_csrf cookie (double submit), and
a POST from another origin is refused. Cookies are HttpOnly and SameSite; in production they
are Secure and __Host- prefixed.

Phase 1 builds the sign-in (Google: google.py, or a phone code) and the shell. Sign-up asks
nothing: the first sign-in makes the user's own workspace (onboarding.py) and goes to Home.
Settings renames it. Phase 2: Leads, Conversations (leads.py, with the recording mixed on
demand by recording.py) and, for the owner, Activity (activity.py). Phase 3: hiring an
employee (Home, then "your business" and "review") and its page with tabs (employees.py,
knowledge.py, assistant.py, compose.py). Hire flow v2 (HIRE_V2): the owner describes the
business, the employee is drafted ("drafting") and every fact checked against its source
("review": drafting.py, grounding.py). Phase 4: Performance (performance.py). The other
sections behind the sidebar links say which phase builds them.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import time
import uuid

import httpx
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg_pool import PoolTimeout

from email.parser import BytesParser
from email.policy import HTTP

from markupsafe import Markup, escape

from dashboard import whatsapp, whatsapp_api, whatsapp_brain, whatsapp_web
from dashboard import task_runs
from dashboard import call_deletion, task_view, actions, activity, ai_skip, business, knowledge_health, pipeline, pipeline_bell, pipeline_bookings, pipeline_calls, pipeline_live, pipeline_outcomes, pipeline_pilot as pilot_checklist, pipeline_reports, pipeline_sheet, pipeline_team_updates, pipeline_train, pipeline_upload, pipeline_wa_auto, pipeline_whatsapp, auth, auto_release, avatars, calls_out, campaign_scripts, cartesia_api, campaign_tests, campaigns, catalogue, compose, credits, dialer, daily_summary, drafting, employees, gcal, google, grounding, instructions, knowledge, leads, number_buy, number_requests, numbers, onboarding, payments, performance, recording, rent_notices, runtime, schedule, test_calls, tools, wallets
from dashboard.assistant import NotAvailable, make_assistant
from dashboard.clips import Recorder, backend_of, make_cartesia_speaker, make_speaker
from dashboard.config import DashboardSettings
from dashboard.db import Database
from dashboard.mailer import make_mailer
from dashboard.otp import OtpSender, make_sender
from dashboard.usage import LimitReached, Meter
from dashboard.vobiz_api import Vobiz, VobizError, clean_search, make_vobiz
from voice_agent import call_cost, finance, pricing, recording_store, task_observe
from voice_agent import prices as price_rules
from voice_agent.booking import DAY_NAMES, MAX_AHEAD_DAYS, NOTICE_MINUTES, PER_SLOT_MAX, SLOT_MINUTES, Hours
from voice_agent.style import LANGUAGE_NAMES

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
MAX_FORM_BYTES = 8192
BIG_FORM_BYTES = 512 * 1024  # the facts list and the call script, all at once
MAX_UPLOAD_BYTES = knowledge.MAX_FILE_BYTES + 64 * 1024
LOGIN_COOKIE_S = 900  # the number being signed in, between sending the code and entering it

# The sidebar: (path, label, icon) per group; a group of None has no heading. Grouped as in the
# approved Callvilo 2.0 screens (16 Dec 2026): overview, AI workforce, customers, outreach, insights, workspace.
NAV = (
    ("Overview", (("/", "Overview", "home"),)),
    ("AI workforce", (("/employees", "AI employees", "employees"), ("/hire", "Hire AI employee", "hire"))),
    ("Customers & calls", (("/leads", "Leads", "leads"), ("/calendar", "Calendar", "calendar"),
                           ("/conversations", "Conversations", "conversations"), ("/whatsapp", "WhatsApp", "whatsapp"))),
    # The Pipeline (25 Dec 2026): only for a workspace we switch on (workspaces.pipeline, ./deploy.sh pipeline).
    ("Pipeline", (("/pipeline", "Pipeline", "funnel"),)),
    ("Outreach", (("/calls-out", "Outbound calls", "callout"),)),
    ("Insights", (("/performance", "Performance", "performance"),)),
    ("Workspace", (("/business", "Business profile", "building"), ("/settings", "Settings", "settings"), ("/billing", "Numbers & credits", "billing"),
                   ("/activity", "Activity", "activity"), ("/tasks", "Task history", "clock"))),
)
PAGE_SIZE = 15  # rows a page on Leads and Conversations
# The menu's numbers: what is new since this browser last opened the page (cv_seen holds when,
# "leads:1765900000,calendar:...", in seconds); opening the page clears its number. Never opened: since midnight.
THEME_COOKIE = "cv_theme"  # "dark", or light (the default)
THEMES = ("light", "dark")
SEEN_COOKIE = "cv_seen"
SEEN_PAGES = {"/leads": "leads", "/calendar": "calendar", "/conversations": "calls"}


def seen_times(raw: str) -> dict[str, int]:
    """cv_seen read back: each page's last visit, in seconds; anything malformed is dropped."""
    out = {}
    for part in raw.split(",")[:len(SEEN_PAGES)]:
        key, _, when = part.partition(":")
        if key in SEEN_PAGES.values() and when.isdigit():
            out[key] = int(when)
    return out
OWNER_ONLY = {"/activity"}
# The sections not built yet, and the phase of the plan that builds each.
LATER: dict[str, tuple[str, str]] = {}
ALERT_EVERY_S = 600  # how often the low-credit emails are looked for (dashboard/credits.py)
LOSS_WATCH_S = 60  # how often the loss guard looks for charged calls that lost money (migrations/0018)
LEGAL_UPDATED = "24 December 2026"  # /privacy and /terms: change it with their words
NOTICES_EVERY_S = 300  # rent reminders, unpaid numbers stopped at 6 PM, the daily summary (dashboard/rent_notices.py)
WALLET_WATCH_S = 3600  # how often our provider wallets are checked (dashboard/wallets.py); each level alerted once a day
LOSS_ALERTS_AT_ONCE = 20
VOBIZ_READ_S = 4.0  # the Numbers & credits page waits this long for Vobiz at most, then shows itself without
FOR_SALE_SHOWN = 6  # numbers for sale on the Numbers & credits page; /numbers has them all
CART_PACKS = (100, 250, 500, 1000)  # minutes the cart offers, besides any number of the owner's own
CART_DEFAULT = 250
CART_MOST_MINUTES = 100_000
RAZORPAY_WEBHOOK_BYTES = 64 * 1024  # a payment's webhook is a few KB
# Numbers & credits, when paying online is on: Razorpay's checkout script, the frame it opens, its
# JSONP and its error reports (checkout.js). Its one <style> is not allowed: app.css has its rules.
PAY_SOURCES = {"script-src": ("https://checkout.razorpay.com", "https://api.razorpay.com"),
               "frame-src": ("https://api.razorpay.com",),
               "connect-src": ("https://api.razorpay.com", "https://lumberjack.razorpay.com")}
HOST_NAME = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")  # a Host header fit to go into a header
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                # Google's sign-in page: Connect Google Sheet is a form whose answer sends the browser
                                # there, and form-action covers that redirect too (29 Dec 2026: the button did nothing)
                                "font-src 'self'; form-action 'self' https://accounts.google.com; frame-ancestors 'none';"
                                " base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


rupees = pricing.rupees  # ₹ with Indian digit grouping (voice_agent/pricing.py)


def greeting(hour: int) -> str:
    """Home's hello, by the hour where the workspace is."""
    return "Good morning" if 4 <= hour < 12 else "Good afternoon" if 12 <= hour < 17 else "Good evening"


def with_sources(policy: str, extra: dict[str, tuple[str, ...]]) -> str:
    """A Content-Security-Policy with more sources for some directives; a directive it lacks starts from
    'self' (what default-src gave it)."""
    parts = [p.strip() for p in policy.split(";") if p.strip()]
    for directive, sources in extra.items():
        at = next((i for i, p in enumerate(parts) if p.split()[0] == directive), None)
        if at is None:
            parts.append(" ".join((directive, "'self'", *sources)))
        else:
            parts[at] = " ".join((parts[at], *sources))
    return "; ".join(parts)


def cart_of(prices: pricing.Pricing | None, query, testing: bool = False) -> dict | None:
    """The Numbers & credits cart (18 Dec 2026): a pack of minutes at one price a minute, or the owner's own amount
    in rupees (?amount=), and a number from those for sale. Its Pay button pays for it online when Razorpay's keys
    are set (dashboard/payments.py). testing: PAY_TEST_WORKSPACES, from ₹1. None without one price a minute (two
    tiers, or billing at cost: credit, not minutes, is what is bought then)."""
    if prices is None or not prices.one_rate:
        return None
    rate = prices.one_rate
    least_paise = payments.least_credit(prices, testing)
    least_rupees = least_paise // 100
    most_rupees = CART_MOST_MINUTES * rate // 100
    amount = str(query.get("amount", "") or "").strip()
    raw = str(query.get("minutes", "") or "")
    if not raw and amount.isdigit() and least_rupees <= int(amount) <= most_rupees:  # a pack wins over the box
        own, credit = int(amount), int(amount) * 100
        minutes = credit // rate
    else:
        own = None
        minutes = int(raw) if raw in {str(m) for m in CART_PACKS} else CART_DEFAULT
        credit = minutes * rate
    return {"per_minute": rate, "packs": [{"minutes": m, "paise": m * rate} for m in CART_PACKS],
            "minutes": minutes, "own": own, "credit": credit, "least_rupees": least_rupees,
            "most_rupees": most_rupees, "min_topup": least_paise}


def initials(name: str) -> str:
    words = [w for w in name.split() if w[:1].isalnum()]
    return ("".join(w[0] for w in words[:2]) or "?").upper()


def due_text(at: datetime | None, tz: ZoneInfo, now: datetime | None = None) -> str:
    """When a call-back is due: "Today, 6:00 pm", "Tomorrow, 10:00 am", "Fri 12 Dec, 11:00 am"."""
    if at is None:
        return ""
    at = at.astimezone(tz)
    return f"{schedule.day_name(at, (now or datetime.now(tz)).astimezone(tz).date())}, {schedule.clock(at)}"


# The employee page's Calls & leads tab: its latest calls and leads, the rest on Conversations and Leads.
EMPLOYEE_PAGE_ROWS = 20

# Hire flow v2's example descriptions: made-up businesses. A click fills the box (/hire?example=<key>).
EXAMPLES = {
    "clinic": ("A clinic", "Example Dental Clinic, open 10 am to 8 pm, Monday to Saturday. Cleaning is ₹800 and a "
                           "root canal starts at ₹4,500. Answer calls in Telugu and English, tell callers our timings "
                           "and fees, and take their name and a good time for the doctor's team to call back."),
    "coaching": ("A coaching centre", "Example Academy coaches Class 10 and Intermediate students. Evening batches run "
                                      "5 pm to 7 pm and the fee is ₹12,000 a year. Answer parents' calls in Telugu and "
                                      "English, explain batches and fees, and take the student's name, class and a "
                                      "callback time."),
    "restaurant": ("A restaurant", "Example Kitchen is a family restaurant, open 11 am to 11 pm every day. Answer calls "
                                   "in Hindi and English and take table bookings: the name, how many people, the day "
                                   "and the time."),
    "solar": ("A solar installer", "We install rooftop solar for homes and shops. A free site survey gives the exact "
                                   "system size and price. Answer enquiry calls in Telugu, find out whether it is for a "
                                   "home or a shop, and take their name, area and monthly electricity bill."),
}
# The start form's questions: each answer is a short box, joined into the description the draft is
# made from (guided_words). The examples fill every box.
HIRE_LANGUAGES = (("te", "Telugu"), ("en", "English"), ("hi", "Hindi"), ("ta", "Tamil"), ("kn", "Kannada"),
                  ("ml", "Malayalam"))
HIRE_ASKS = (("name", "Their name"), ("area", "Their area"), ("callback", "A good time to call back"),
             ("need", "What they need"), ("budget", "Their budget"))
GUIDED = {
    "clinic": {"biz": "Example Dental Clinic, a family dental clinic", "hours": "10 am to 8 pm, Monday to Saturday",
               "offer": "Cleaning is ₹800. A root canal starts at ₹4,500. Tell callers our timings and fees.",
               "lang": ["te", "en"], "ask": ["name", "callback"], "ask_more": "", "words": ""},
    "coaching": {"biz": "Example Academy, coaching for Class 10 and Intermediate", "hours": "Evening batches, 5 pm to 7 pm",
                 "offer": "The fee is ₹12,000 a year. Explain the batches and fees to parents.",
                 "lang": ["te", "en"], "ask": ["name", "callback"], "ask_more": "The student's class", "words": ""},
    "restaurant": {"biz": "Example Kitchen, a family restaurant", "hours": "11 am to 11 pm, every day",
                   "offer": "Take table bookings.", "lang": ["hi", "en"], "ask": ["name"],
                   "ask_more": "How many people, the day and the time", "words": ""},
    "solar": {"biz": "We install rooftop solar for homes and shops", "hours": "",
              "offer": "A free site survey gives the exact system size and price.", "lang": ["te"],
              "ask": ["name", "area"], "ask_more": "Home or shop, and their monthly electricity bill", "words": ""},
}


def guided_words(fields: dict, ticked: dict) -> str:
    """The start form's answers as one description; the free box ("Anything else") last. `ticked`
    holds the boxes ticked (lang, ask), each a list."""
    names, asks = dict(HIRE_LANGUAGES), dict(HIRE_ASKS)
    langs = [names[c] for c in ticked.get("lang", []) if c in names]
    ask = [asks[k].lower() for k in ticked.get("ask", []) if k in asks]
    more = fields.get("ask_more", "").strip()
    parts = []
    if fields.get("biz", "").strip():
        parts.append(f"Our business: {fields.get('biz').strip().rstrip('.')}.")
    if fields.get("offer", "").strip():
        parts.append(f"What we offer and our prices: {fields.get('offer').strip().rstrip('.')}.")
    if fields.get("hours", "").strip():
        parts.append(f"We are open {fields.get('hours').strip().rstrip('.')}.")
    if langs:
        parts.append(f"Answer calls in {' and '.join(langs) if len(langs) < 3 else ', '.join(langs[:-1]) + ' and ' + langs[-1]}.")
    if ask or more:
        parts.append(f"Ask every caller for {', '.join(ask + ([more] if more else []))}.")
    if fields.get("words", "").strip():
        parts.append(fields.get("words").strip())
    return " ".join(parts)


def mark_numbers(text: str) -> Markup:
    """`text`, escaped, with each number in a <mark>: a fact's source words on the review page."""
    return Markup("").join(Markup("<mark>{}</mark>").format(piece) if number else escape(piece)
                           for piece, number in grounding.segments(text or ""))


def fact_topics(facts: list[dict]) -> list[tuple[str, str, list[dict]]]:
    """The facts by topic, in drafting.TOPICS's order: (key, label, facts), topics with none left out."""
    groups = {key: [] for key in drafting.TOPICS}
    for fact in facts:
        groups[fact["topic"] if fact["topic"] in groups else "other"].append(fact)
    return [(key, drafting.TOPICS[key], found) for key, found in groups.items() if found]


def final_checklist(context: dict, tests: list[dict]) -> list[dict]:
    """The Publish step's checklist (18 Dec 2026 designs): each thing the employee needs, what it is
    now, and whether it is there: [{"label", "value", "ok"}]. The ticks are the go-live checklist's
    (compose.checklist), so Publish agrees with what publishing itself checks."""
    employee, workspace_city = context["employee"], context.get("workspace_city") or ""
    ticks = {item["label"]: item["ok"] for item in context.get("checklist") or []}
    facts = [f for f in context["facts"] if f["enabled"]]

    def first(topic: str) -> str:
        return next((f["text"] for f in facts if f["topic"] == topic), "")

    business = employee.get("business_name") or ""
    steps = [s.get("title") or s.get("body") or "" for s in employee.get("steps") or []]
    asked = [f["label"] for f in context["fields"] if f["required"]]
    tested = next((t for t in tests if t["ended"] and (t["seconds"] or 0) >= compose.TEST_CALL_SECONDS and t["turns"]),
                  None)
    rows = [
        ("Business name & city", ", ".join(x for x in (business, workspace_city) if x),
         ticks.get("Business name and city", bool(business and workspace_city))),
        ("Employee name", employee["name"], bool(employee["name"])),
        ("Languages", ", ".join(LANGUAGE_NAMES.get(c, c) for c in employee["languages"]), bool(employee["languages"])),
        ("Opening line (greeting)", f"“{employee['opening_line']}”" if employee["opening_line"] else "",
         ticks.get("Employee's name, language and opening line", bool(employee["opening_line"]))),
        ("Call script & rules", "; ".join(s for s in steps[:3] if s), ticks.get("Call script", bool(steps))),
        ("Details to collect", ", ".join(asked), ticks.get("Details it collects", bool(asked))),
        ("Services", first("services"), ticks.get("What you offer", bool(first("services")))),
        ("Opening hours", first("hours"), ticks.get("Opening hours", bool(first("hours")))),
        ("Address", first("location"), ticks.get("Address", bool(first("location")))),
    ]
    if "One test call" in ticks:
        rows.append(("Test call completed", f"{tested['at']:%d %b %Y}, {tested['length']}" if tested else "",
                     ticks["One test call"]))
    return [{"label": label, "value": value, "ok": bool(ok)} for label, value, ok in rows]


def create_app(settings: DashboardSettings, *, db: Database | None = None, sender: OtpSender | None = None,
               google_exchange: google.TokenExchange | None = None, assistant=None, fetch=None,
               recorder: Recorder | None = None, mailer=None,
               calendar_api: gcal.GoogleCalendarApi | None = None, sync_calendars: bool = True,
               vobiz: Vobiz | None = None, watch_numbers: bool = True,
               watch_losses: bool = True, watch_wallets: bool | None = None,
               watch_notices: bool = True, watch_releases: bool = True, calls=None, watch_dialer: bool = True, test_calls_dialer=None,
               graph=None, brain=None, watch_whatsapp: bool = True, watch_pipeline: bool = True,
               razorpay: payments.Razorpay | None = None, sheet_api: pipeline_sheet.SheetsApi | None = None) -> FastAPI:
    db = db or Database(settings.database_url)
    if razorpay is None and settings.pay_on:
        razorpay = payments.Razorpay(settings.razorpay_key_id, settings.razorpay_key_secret)
    vobiz = vobiz or make_vobiz(settings)
    fetched = recording_store.Fetched(settings.recordings_dir, settings.recording_store)
    assistant = assistant or make_assistant(settings.assistant, api_key=settings.sarvam_api_key,
                                            model=settings.assistant_model)
    recorder = recorder or Recorder(make_speaker(settings.greeting_clips, settings.sarvam_api_key), settings.clips_dir,
                                    make_cartesia_speaker(settings.greeting_clips, settings.cartesia_api_key))

    def meter(session: auth.Session) -> Meter:
        """Counts this workspace's paid requests against its daily limit: ASSISTANT_DAILY_LIMIT_UNPAID
        until its first credit top-up, ASSISTANT_DAILY_LIMIT after (dashboard/usage.py)."""
        return Meter(db, session, settings.daily_limit, settings.daily_limit_unpaid)

    async def ai_left(session: auth.Session, *, clips: bool = True) -> int | None:
        """What the hire screens show as "N AI actions left today"; None when nothing would be
        counted (the assistant off, and greeting clips too, or not used on this screen)."""
        if assistant.mode == "off" and (not clips or recorder.mode == "off"):
            return None
        return await meter(session).left()
    fetch = fetch or knowledge.fetch
    mailer = mailer or make_mailer(settings.email_sender, settings)

    def prices() -> pricing.Pricing | None:
        """pricing.json, or None (logged) when it can't be used: pages still show, without rates."""
        try:
            return pricing.load_pricing()
        except (pricing.PricingError, OSError, ValueError) as exc:
            log.error("pricing.json is unusable: %s", exc)
            return None

    async def alert_forever() -> None:
        """The low-credit emails (dashboard/credits.py), every ALERT_EVERY_S while email is on."""
        while True:
            attempts = task_runs.collector()  # TASK_RUNS: None when off, and send_alerts then does exactly what it always did
            try:
                async with task_observe.watch("worker.low_credit_emails") as w:
                    if (current := prices()) is not None:
                        sent = w.count(await credits.send_alerts(db, mailer, current, settings.dashboard_url, attempts=attempts))
                        if sent:
                            log.info("low-credit emails: %d sent", sent)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("low-credit emails: not checked this time: %s: %s", type(exc).__name__, str(exc)[:200])
            task_runs.submit(attempts)  # after the pass, also one that failed part-way; a cancelled pass writes nothing; never waits
            await asyncio.sleep(ALERT_EVERY_S)
    calendar_api = calendar_api or gcal.GoogleCalendarApi(settings)
    sheet_api = sheet_api or pipeline_sheet.SheetsApi(settings)

    async def calendars_forever() -> None:
        """Google Calendar (dashboard/gcal.py), every gcal.SYNC_EVERY_S while Google is set up."""
        while True:
            attempts = task_runs.collector()  # TASK_RUNS: None when off, and sync_all then does exactly what it always did
            try:
                async with task_observe.watch("worker.google_calendar") as w:
                    w.count(await gcal.sync_all(db, settings, calendar_api, attempts=attempts))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("calendar: not synced this time: %s: %s", type(exc).__name__, str(exc)[:200])
            task_runs.submit(attempts)  # after the pass, also one that failed part-way; a cancelled pass writes nothing; never waits
            await asyncio.sleep(gcal.SYNC_EVERY_S)
    reading: set[asyncio.Task] = set()  # websites being read, kept so they are not collected
    buying: set[asyncio.Task] = set()  # number orders being processed (dashboard/number_buy.py)

    def number_price() -> numbers.NumberPrice | None:
        try:
            return numbers.load_number_price()
        except (pricing.PricingError, OSError, ValueError) as exc:
            log.error("pricing.json number_price is unusable: %s", exc)
            return None

    async def admin_alert(kind: str, text: str) -> None:
        """An alert for us (kind "numbers", "finance", "wallet" or "payments"): always in the journal ("<kind> alert:"), and
        emailed to ALERT_EMAIL when a sender is on. Never shown to a customer."""
        log.warning("%s alert: %s", kind, text)
        if mailer.enabled and settings.alert_email:
            try:
                await mailer.send(settings.alert_email, f"Callvilo {kind}: {text.splitlines()[0][:90]}", text + "\n")
            except Exception as exc:  # noqa: BLE001
                log.warning("%s alert not emailed: %s", kind, type(exc).__name__)

    async def number_alert(text: str) -> None:
        await admin_alert("numbers", text)

    calls = calls or dialer.make_calls(settings)
    dialer_alerted: dict[str, float] = {}  # alert text -> when it was last sent: once an hour each

    async def dialer_alert(text: str) -> None:
        now = time.monotonic()
        if now - dialer_alerted.get(text, -1e9) >= 3600:
            dialer_alerted[text] = now
            await admin_alert("outbound", text)

    # OUTBOUND=live: nobody is dialled while our Vobiz wallet is short or unreadable (dialer.WalletGuard).
    wallet_guard = dialer.WalletGuard(
        reader=vobiz.reader if vobiz.inventory_mode == "live" else None, rules=wallets.rules_of(settings),
        gst=lambda: 1 + finance.gst_percent(call_cost.load_rates()) / 100) if calls.mode == "live" else None

    # Test calls from a campaign's page (dashboard/campaign_tests.py): Vobiz when the dashboard has its keys
    # and the agent's answer URL (as ./deploy.sh outbound-test needs), a mock that dials nobody on a laptop.
    if test_calls_dialer is not None:
        test_dialer = test_calls_dialer
    elif settings.vobiz_auth_id and settings.vobiz_auth_token and settings.outbound_answer_url:
        test_dialer = dialer.LiveCalls(settings.vobiz_auth_id, settings.vobiz_auth_token)
    else:
        test_dialer = None if settings.production else dialer.MockCalls()
    campaign_test_placer = campaign_tests.Placer(
        calls=test_dialer, answer_url=settings.outbound_answer_url or "https://mock.invalid/vobiz/answer/x",
        dashboard_url=settings.dashboard_url, secret=settings.secret,
        guard=dialer.WalletGuard(reader=vobiz.reader, rules=wallets.rules_of(settings),
                                 gst=lambda: 1 + finance.gst_percent(call_cost.load_rates()) / 100)
        if getattr(test_dialer, "mode", "") == "live" and vobiz.inventory_mode == "live" else None) \
        if test_dialer is not None else None

    async def dial_forever() -> None:
        """OUTBOUND (mock or live): every DIAL_EVERY_S, places the callbacks due (dashboard/dialer.py).
        Finished ones older than 90 days go with the daily notices prune."""
        while True:
            attempts = task_runs.collector()  # TASK_RUNS: None when off, and dial_once then does exactly what it always did
            try:
                async with task_observe.watch("worker.dialer") as w:
                    for oid, what in w.count(await dialer.dial_once(db, calls, settings, prices(), alert=dialer_alert,
                                                                    guard=wallet_guard, attempts=attempts)):
                        log.info("outbound %s: %s", oid[:8], what)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("outbound: not dialled this time: %s: %s", type(exc).__name__, str(exc)[:200])
            task_runs.submit(attempts)  # after the pass, even a pass that failed part-way: the attempts it finished are real; never waits
            await asyncio.sleep(dialer.DIAL_EVERY_S)

    # WhatsApp (W2, dashboard/whatsapp*.py): Meta faked (mock) or real (live); replies by the fake or Sarvam model.
    wa_graph = graph or whatsapp_api.make_graph(settings)
    wa_brain = (brain or whatsapp_brain.make_brain(settings)) if settings.whatsapp != "off" else None

    async def whatsapp_alert(text: str) -> None:
        await admin_alert("whatsapp", text)

    async def whatsapp_forever() -> None:
        """Every REPLY_EVERY_S: the chats due a reply; every LEADS_EVERY_S: the chats due a lead note."""
        leads_at = 0.0
        while True:
            try:
                async with task_observe.watch("worker.whatsapp_replies") as w:
                    for line in w.count(await whatsapp_brain.reply_once(db, wa_graph, wa_brain, settings.secret,
                                                                        alert=whatsapp_alert)):
                        log.info("whatsapp %s", line)
                if time.monotonic() >= leads_at:
                    leads_at = time.monotonic() + whatsapp_brain.LEADS_EVERY_S
                    async with task_observe.watch("worker.whatsapp_lead_notes") as w:
                        for line in w.count(await whatsapp_brain.leads_once(db, wa_brain)):
                            log.info("whatsapp %s", line)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("whatsapp: not looked at this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(whatsapp_brain.REPLY_EVERY_S)

    async def pipeline_forever() -> None:
        """The Pipeline (dashboard/pipeline.py): every SORT_EVERY_S the calls not sorted yet, the WhatsApp to-dos
        and replies, the automatic calls' rules and queue (pipeline_calls); every minute the Google Sheets
        (pipeline_sheet); every few minutes the owners' 9 AM summaries due."""
        mail_at = checked_at = team_at = 0.0
        messaging = settings.whatsapp != "off"  # Meta faked (mock) or real (live); off: nothing is sent
        calling = settings.outbound != "off"  # the AI's follow-up calls (pipeline_calls): queued for the dialer
        sheets, sheet_at = settings.google_enabled, 0.0  # the lists in Google Sheets (pipeline_sheet)
        while True:
            try:
                async with task_observe.watch("worker.pipeline", "sort") as w:
                    for line in w.count(await pipeline.sort_once(db)):
                        log.info("pipeline %s", line)
                if messaging:
                    async with task_observe.watch("worker.pipeline", "replies") as w:
                        for line in w.count(await pipeline_whatsapp.replies_once(db, wa_graph, settings.secret,
                                                                                 settings.dashboard_url)):
                            log.info("pipeline %s", line)
                    async with task_observe.watch("worker.pipeline", "send") as w:
                        for line in w.count(await pipeline_whatsapp.send_once(db, wa_graph, settings.secret,
                                                                              settings.dashboard_url)):
                            log.info("pipeline %s", line)
                    if time.monotonic() >= team_at:  # the team's WhatsApp updates (Live calling, phase 5)
                        team_at = time.monotonic() + pipeline_team_updates.EVERY_S
                        held_why = wallet_guard.why if wallet_guard is not None else ""
                        async with task_observe.watch("worker.pipeline_team_updates") as w:
                            for line in w.count(await pipeline_team_updates.once(db, wa_graph, settings.secret,
                                                                                 held_why=held_why)):
                                log.info("pipeline %s", line)
                    if time.monotonic() >= checked_at:
                        checked_at = time.monotonic() + pipeline_whatsapp.CHECK_EVERY_S
                        async with task_observe.watch("worker.pipeline", "templates") as w:
                            for line in w.count(await pipeline_whatsapp.check_templates(db, wa_graph, settings.secret)):
                                log.info("pipeline %s", line)
                if calling:
                    async with task_observe.watch("worker.pipeline", "calls") as w:
                        for line in w.count(await pipeline_calls.calls_once(db)):
                            log.info("pipeline %s", line)
                if sheets and time.monotonic() >= sheet_at:
                    sheet_at = time.monotonic() + pipeline_sheet.SYNC_EVERY_S
                    async with task_observe.watch("worker.pipeline", "sheet") as w:
                        for line in w.count(await pipeline_sheet.sync_all(db, settings, sheet_api)):
                            log.info("pipeline %s", line)
                if time.monotonic() >= mail_at:
                    mail_at = time.monotonic() + 300
                    async with task_observe.watch("worker.pipeline", "daily") as w:
                        if sent := w.count(await pipeline.daily_once(db, mailer)):
                            log.info("pipeline: %d daily summar%s emailed", sent, "y" if sent == 1 else "ies")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("pipeline: not sorted this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(pipeline.SORT_EVERY_S)

    async def losses_watch_forever() -> None:
        """The loss guard: every LOSS_WATCH_S, charged calls that cost us more than they were charged
        (claim_loss_alerts, migrations/0018), each alerted once, together in one alert."""
        while True:
            try:
                async with task_observe.watch("worker.loss_guard") as w:
                    async with db.identity() as q:
                        rows = await q.all("SELECT * FROM claim_loss_alerts(%(n)s)", n=LOSS_ALERTS_AT_ONCE)
                    if rows:
                        w.count(rows)
                        lines = [finance.loss_line(r) for r in rows]
                        head = ("a charged call cost us more than it was charged" if len(rows) == 1
                                else f"{len(rows)} charged calls cost us more than they were charged")
                        await admin_alert("finance", head + ":\n" + "\n".join("  " + line for line in lines))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("finance: losses not checked this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(LOSS_WATCH_S)

    def start_order(order_id, workspace_id) -> None:
        price = number_price()

        async def run() -> None:
            try:
                if price is None:
                    await number_alert(f"order {str(order_id)[:8]} not processed: pricing.json is unusable")
                    return
                await number_buy.process(db, vobiz, price, order_id, workspace_id, number_alert)
            except Exception as exc:  # noqa: BLE001
                log.exception("numbers: order %s stopped", str(order_id)[:8])
                await number_alert(f"order {str(order_id)[:8]} stopped on {type(exc).__name__}: check it")
        task = asyncio.create_task(run(), name=f"number order {str(order_id)[:8]}")
        buying.add(task)
        task.add_done_callback(buying.discard)

    async def wallets_watch_forever() -> None:
        """Hourly: our wallets at Vobiz, Sarvam and Cartesia (dashboard/wallets.py). Each provider's
        level (stale, unknown, warn, urgent) is alerted at most once an India day (claim_wallet_alert,
        migrations/0019), restarts included. Alerts only: nothing is bought or changed."""
        async def rows(sql: str, params: dict) -> list[dict]:
            async with db.identity() as q:
                return await q.all(sql, **params)
        reader = vobiz.reader if vobiz.inventory_mode == "live" else None
        cartesia_reader = cartesia_api.reader_of(settings)  # None without CARTESIA_ADMIN_API_KEY
        while True:
            try:
                async with task_observe.watch("worker.wallet_check") as watched:
                    rates = call_cost.load_rates()
                    gst = 1 + finance.gst_percent(rates) / 100
                    found = await wallets.gather(rows, reader, rates, gst, wallets.rules_of(settings),
                                                 datetime.now(wallets.INDIA), cartesia_reader=cartesia_reader)
                    for w in found["wallets"].values():
                        if w.level == "ok":
                            continue
                        text = wallets.alert_text(w)
                        async with db.identity() as q:
                            fresh = await q.one("SELECT claim_wallet_alert(%(p)s, %(l)s, %(t)s) AS fresh",
                                                p=w.provider, l=w.level, t=text)
                        if fresh and fresh["fresh"]:
                            watched.add(1)
                            await admin_alert("wallet", text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("wallets: not checked this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(WALLET_WATCH_S)

    async def numbers_watch_forever() -> None:
        """Once a day: the numbers whose rent is unpaid past the grace days (up for release: an admin
        confirms it). Our Vobiz wallet is watched by wallets_watch_forever."""
        overdue_day = None
        while True:
            async with task_observe.watch("worker.numbers_watch") as w:
                day = number_buy.today()
                price = number_price()
                if day != overdue_day and price is not None:
                    try:
                        async with db.identity() as q:
                            rows = await q.all("SELECT * FROM overdue_numbers(%(day)s, %(grace)s)", day=day, grace=price.grace_days)
                        w.count(rows)
                        for r in rows:
                            await number_alert(f"{r['e164']} ({r['workspace']}): rent unpaid since {r['rent_due_since']}, past "
                                               f"{price.grace_days} days' grace; Vobiz bills it next on "
                                               f"{r['vobiz_billing_date'] or 'unknown'}. Release: ./deploy.sh numbers-admin release")
                        overdue_day = day
                    except (psycopg.Error, PoolTimeout) as exc:
                        w.failed(exc)  # handled here, but the check was not made
                        log.warning("numbers: overdue rent not checked: %s", type(exc).__name__)
            await asyncio.sleep(3600)
    async def notices_forever() -> None:
        """Every NOTICES_EVERY_S: with credits on, rent reminders to owners and numbers stopped when their
        rent is unpaid at 6 PM (dashboard/rent_notices.py); with email and ALERT_EMAIL, our daily summary
        (dashboard/daily_summary.py). Old notices are pruned once a day."""
        pruned_day = task_runs_pruned = None
        while True:
            try:
                async with task_observe.watch("worker.notices") as w:
                    current = prices()
                    if settings.credits_on and current is not None:
                        releasing = settings.auto_release != "off"
                        sent = await rent_notices.remind(db, mailer, current, settings.dashboard_url, auto_release=releasing)
                        if sent:
                            w.add(sent)
                            log.info("rent: %d reminder(s) emailed", sent)
                        stopped = await rent_notices.stop_unpaid(db, mailer, current, settings.dashboard_url,
                                                                 alert=number_alert, skip_cycled=releasing)
                        if stopped:
                            w.add(len(stopped))
                            log.warning("rent: %d number(s) stopped answering, rent unpaid", len(stopped))
                    await daily_summary.send_if_due(db, mailer, settings.alert_email)
                    if pruned_day != number_buy.today():
                        async with db.identity() as q:
                            await q.one("SELECT prune_notices() AS n")
                            await q.one("SELECT prune_outbound_calls() AS n")
                        pruned_day = number_buy.today()
                    # TASK_RUNS: the attempts older than 90 days, once a day, in a section of its own: if the table or the function
                    # is missing (rolled back) or the statement fails, the pruning above and the rest of the pass are not affected
                    if settings.task_runs and task_runs_pruned != number_buy.today():
                        task_runs_pruned = number_buy.today()
                        try:
                            async with db.identity() as q:
                                gone = await q.one("SELECT prune_task_runs() AS n")
                            if gone and gone["n"]:
                                log.info("task runs: %d attempt(s) older than %d days deleted", gone["n"], task_runs.KEEP_DAYS)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - one try a day, never in the way of the notices
                            log.warning("task runs: not pruned today: %s", type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("notices: not checked this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(NOTICES_EVERY_S)
    async def releases_forever() -> None:
        """Every auto_release.EVERY_S: a customer's unpaid number, timed from its Vobiz renewal: the rent-due
        email, then the release 6 h before the renewal (AUTO_RELEASE=live; alert: a "would release" alert
        only), then its 24 h (paid: taken back; not: gone). Vobiz's renewal times are read every hour."""
        refreshed = 0.0
        while True:
            try:
                async with task_observe.watch("worker.auto_release") as w:
                    current = prices()
                    if current is not None:
                        if vobiz.inventory_mode == "live" and time.monotonic() - refreshed >= auto_release.REFRESH_EVERY_S:
                            changed = await auto_release.refresh(db, vobiz.reader)
                            if changed:
                                log.info("auto-release: %d renewal time(s) read from Vobiz", changed)
                            refreshed = time.monotonic()
                        done = await auto_release.run(db, vobiz, current, settings.auto_release, mailer,
                                                      settings.dashboard_url, number_alert)
                        for what, numbers_ in done.items():
                            if what not in ("due", "waiting"):
                                w.add(len(numbers_))
                                log.warning("auto-release: %s: %s", what, ", ".join(numbers_))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - try again next time
                log.warning("auto-release: not checked this time: %s: %s", type(exc).__name__, str(exc)[:200])
            await asyncio.sleep(auto_release.EVERY_S)
    sender = sender or make_sender(settings)
    if settings.google_enabled and google_exchange is None:
        google_exchange = google.HttpTokenExchange(settings)
    prefix = "__Host-" if settings.cookie_secure else ""
    SESSION, CSRF, LOGIN = f"{prefix}cv_session", f"{prefix}cv_csrf", f"{prefix}cv_login"
    GOOGLE = f"{prefix}cv_google"  # the Google sign-in under way: state, nonce, PKCE verifier
    SHEET = f"{prefix}cv_sheet"  # connecting the Pipeline's Google Sheet: the flow, and the numbers choice
    CALENDAR = f"{prefix}cv_calendar"  # connecting Google Calendar: the same, and who started it where

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.open()
        # TASK_OBSERVE=1: the loops below note each pass they finish (voice_agent/task_observe.py); nothing about them changes
        if settings.task_observe:
            if task_observe.install(task_observe.Observer("dashboard", task_observe.dashboard_writer(db))):
                log.info("task observe: on (TASK_OBSERVE=1): each loop's passes are noted, a batch at most every %g s",
                         task_observe.FLUSH_EVERY_S)
        else:
            log.info("task observe: off")
        # TASK_RUNS=1: the workers' finished attempts are recorded for the business they were for, after each pass (dashboard/task_runs.py)
        if settings.task_runs:
            if task_runs.install(task_runs.Recorder(db)):
                log.info("task runs: on (TASK_RUNS=1): finished attempts are recorded after each pass, kept %d days", task_runs.KEEP_DAYS)
        else:
            log.info("task runs: off")
        try:
            await auth.prune(db)
        except (psycopg.Error, PoolTimeout):
            log.warning("could not prune old sessions and codes: the database is not reachable yet")
        log.info("dashboard: %s, sign-in codes sent by %s, Google sign-in %s, assistant %s, greeting clips %s"
                 " (Cartesia voices %s), %d AI actions a workspace a day before its first top-up, %d after",
                 settings.env, sender.name, "on" if settings.google_enabled else "off", assistant.mode, recorder.mode,
                 "on" if recorder.mode != "off" and recorder.cartesia is not None else "off",
                 settings.daily_limit_unpaid, settings.daily_limit)
        log.info("low-credit emails: %s", f"on, sent by {mailer.name}" if mailer.enabled
                 else f"off (EMAIL_SENDER={mailer.name})")
        log.info("credits: %s", "on (CREDITS=1): low-credit warnings shown" if settings.credits_on
                 else "off: calls are not charged, so no low-credit warnings")
        alerts = (asyncio.create_task(alert_forever(), name="low-credit emails")
                  if mailer.enabled and settings.credits_on else None)
        log.info("numbers: page %s; Vobiz reader %s; writer (buys, attaches, releases) %s",
                 "on (NUMBERS=1)" if settings.numbers_on else "off", vobiz.inventory_mode
                 + (" (Vobiz, read-only)" if vobiz.inventory_mode == "live" else " (sample numbers)"), vobiz.writes_mode)
        log.info("Google Calendar: %s", f"on, read every {gcal.SYNC_EVERY_S} s" if settings.google_enabled
                 else "off (no Google client)")
        syncing = (asyncio.create_task(calendars_forever(), name="google calendar")
                   if settings.google_enabled and sync_calendars else None)
        log.info("numbers: buying %s", "on" if vobiz.can_buy else "off (needs VOBIZ_INVENTORY and VOBIZ_API both live,"
                 " or both mock off production)")
        watching = (asyncio.create_task(numbers_watch_forever(), name="numbers watch")
                    if watch_numbers and vobiz.inventory_mode == "live" else None)
        resuming = (asyncio.create_task(task_observe.once("worker.numbers_watch", "resume",
                                                          number_buy.resume(db, vobiz, number_price, number_alert)),
                                        name="numbers resume")
                    if watch_numbers and vobiz.can_buy else None)
        guarding = asyncio.create_task(losses_watch_forever(), name="loss guard") if watch_losses else None
        on = settings.production if watch_wallets is None else watch_wallets
        checking = asyncio.create_task(wallets_watch_forever(), name="wallet check") if on else None
        log.info("wallets: %s", f"checked every {WALLET_WATCH_S // 60} min (Vobiz "
                 f"{'read from its API' if vobiz.inventory_mode == 'live' else 'not readable: VOBIZ_INVENTORY is mock'};"
                 " Sarvam and Cartesia as entered); each level alerted once a day" if on else "not checked here")
        log.info("finance: loss guard %s", f"on, every {LOSS_WATCH_S} s; alerts in this journal"
                 + (f" and emailed to {settings.alert_email}" if mailer.enabled and settings.alert_email
                    else " (not emailed: needs EMAIL_SENDER and ALERT_EMAIL)") if watch_losses else "off")
        dialing = (asyncio.create_task(dial_forever(), name="dialer")
                   if watch_dialer and settings.outbound != "off" else None)
        log.info("outbound: %s", {"off": "off: callbacks wait in the queue, nobody is dialled (OUTBOUND=off)",
                                  "mock": "MOCK: callbacks are claimed and counted as unanswered, nobody is dialled",
                                  "live": f"LIVE: callbacks are placed through Vobiz, at most "
                                          f"{settings.outbound_max_live} at once"}[settings.outbound])
        noticing = (asyncio.create_task(notices_forever(), name="notices")
                    if watch_notices and (settings.credits_on or (mailer.enabled and settings.alert_email)) else None)
        log.info("notices: %s; daily summary %s", "rent reminders and 6 PM stops for unpaid rent on" if settings.credits_on
                 else "rent reminders and stops off (credits off)",
                 f"emailed from 9 AM when something waits (EMAIL_SENDER={mailer.name})" if mailer.enabled and settings.alert_email
                 else "off (needs EMAIL_SENDER and ALERT_EMAIL)")
        releasing = (asyncio.create_task(releases_forever(), name="auto-release")
                     if watch_releases and settings.credits_on and settings.auto_release != "off" else None)
        log.info("auto-release: %s", {"off": "off (AUTO_RELEASE=off): unpaid numbers stop at 6 PM, released by hand",
                                      "alert": "DRY RUN (AUTO_RELEASE=alert): countdown and emails, 'would release' alerts,"
                                               " nothing sent to Vobiz",
                                      "live": "LIVE: unpaid numbers released 6 h before Vobiz renews them"}[settings.auto_release])
        chatting = (asyncio.create_task(whatsapp_forever(), name="whatsapp")
                    if watch_whatsapp and settings.whatsapp != "off" else None)
        log.info("whatsapp: %s", {"off": "off (WHATSAPP=off)",
                                  "mock": f"MOCK: Meta is faked, nothing is sent; replies by the {settings.whatsapp_ai} model",
                                  "live": f"LIVE through Meta's Cloud API ({whatsapp_api.VERSION}); replies by the "
                                          f"{settings.whatsapp_ai} model; Embedded Signup "
                                          f"{'on' if settings.meta_config_id else 'off (no META_CONFIG_ID)'}"}[settings.whatsapp])
        sorting = asyncio.create_task(pipeline_forever(), name="pipeline") if watch_pipeline else None
        log.info("pipeline: %s", f"calls sorted every {pipeline.SORT_EVERY_S} s in workspaces with it on; owners'"
                 f" summaries from 9 AM{'' if mailer.enabled else ' (not emailed: no EMAIL_SENDER)'}; WhatsApp "
                 f"{'off' if settings.whatsapp == 'off' else settings.whatsapp.upper() + ' (test numbers only)'}"
                 if watch_pipeline else "off here")
        store = settings.recording_store
        expiring = (asyncio.create_task(recording_store.prune_forever(store, worker=("worker.recordings_retention", "")),
                                        name="recordings retention") if store else None)
        log.info("recordings: %s", f"this machine's, then Supabase's (bucket {store.bucket}); Supabase's deleted after "
                 f"{recording_store.KEEP_DAYS} days" if store else "this machine's only")
        # CALL_DELETION=1: the cleanup, outside our database, of deleted calls: the recording in Supabase and this process's cache, the Google
        # Calendar event and the Pipeline's Google Sheet (dashboard/call_deletion.py)
        removing = (asyncio.create_task(call_deletion.external_forever(db, store, fetched, settings, calendar_api, sheet_api), name="call deletion storage")
                    if settings.call_deletion else None)
        log.info("call deletion: %s", "cleanup on (CALL_DELETION=1)" if settings.call_deletion else "off")
        yield
        for task in (removing, expiring, alerts, syncing, watching, resuming, guarding, checking, noticing, releasing, dialing, chatting, sorting,
                     *buying):
            if task is not None:
                task.cancel()
        for task in list(reading):
            task.cancel()
        await task_runs.shutdown()  # writes what is waiting, within a couple of seconds, before the pool closes
        await task_observe.shutdown()  # marks the loops stopped, within a couple of seconds, before the pool closes
        fetched.close()
        await db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["rupees"] = rupees
    templates.env.filters["pretty_phone"] = auth.pretty_phone
    templates.env.filters["wa_number"] = whatsapp.shown_number
    templates.env.globals["google_enabled"] = settings.google_enabled
    # 29 Dec 2026: Start calling looked as if it called while our Vobiz wallet held every call back; the pages
    # say so (dialer.WalletGuard's last reading, refreshed every 5 minutes by the dialler)
    templates.env.globals["calls_held"] = lambda: bool(wallet_guard is not None and wallet_guard.why)
    app.state.templates = templates  # tests set calls_held
    templates.env.globals["catalogue"] = catalogue

    def voice_price(backend: str) -> dict | None:
        """A voice's tier and price a minute, for the voice choice: Starter (Sarvam) or Premium (Cartesia).
        None when pricing.json can't be read."""
        try:
            current = pricing.load_pricing()
        except (pricing.PricingError, OSError, ValueError):
            return None
        tier = current.tier_of(backend)
        if current.at_cost:  # billing at cost: what a minute usually costs, not a price
            return {"tier": pricing.TIER_NAMES[tier], "per_minute": current.usual_per_minute[tier], "about": True}
        if current.one_rate:  # every voice the same price: no Starter or Premium to show
            return {"tier": "", "per_minute": current.one_rate, "about": False}
        return {"tier": pricing.TIER_NAMES[tier], "per_minute": current.per_minute[tier], "about": False}
    templates.env.globals["voice_price"] = voice_price
    templates.env.globals["drafting"] = drafting
    templates.env.globals["price_rules"] = price_rules  # the Knowledge tab's Prices card (voice_agent/prices.py)
    templates.env.globals["fact_topics"] = knowledge_health.TOPICS
    templates.env.globals["assistant_mode"] = assistant.mode
    # Notes meant for whoever runs a laptop copy ("a stand-in assistant") never show in production,
    # even if a stand-in were ever let through there.
    templates.env.globals["dev_notes"] = not settings.production
    # Voice previews: recorded once per voice and language (dev/make_voice_previews.py), the same for
    # everyone: {voice: {language: url}}. preview() picks the employee's language's, else English's.
    previews = {v.key: {lang: f"/static/voices/{v.key}_{lang}.wav" for lang in catalogue.VOICE_LANGUAGES
                        if (HERE / "static" / "voices" / f"{v.key}_{lang}.wav").is_file()} for v in catalogue.VOICES}
    previews = {key: found for key, found in previews.items() if found}

    def preview(voice_key: str, language: str = "en") -> str:
        """The sample of this voice to play: in `language`, else English, else any; '' if none."""
        found = previews.get(catalogue.voice(voice_key).key if voice_key else "", {})
        return found.get(language) or found.get("en") or next(iter(found.values()), "")
    templates.env.globals["previews"] = previews
    templates.env.globals["preview"] = preview
    templates.env.filters["language_name"] = catalogue.language_name
    templates.env.filters["mark_numbers"] = mark_numbers
    # The stylesheet and script by their content: a deploy changes the URL, so no browser keeps
    # an old copy (10 Dec 2026: new buttons showed unstyled until a hard reload).
    templates.env.globals["asset"] = {
        name: f"/static/{name}?v={hashlib.sha256((HERE / 'static' / name).read_bytes()).hexdigest()[:10]}"
        for name in ("app.css", "dark.css", "app.js", "test_call.js", "test_call_worklet.js")}
    templates.env.globals["icon"] = templates.env.get_template("_icons.html").module.icon
    templates.env.filters["initials"] = initials
    templates.env.globals["avatar_look"] = avatars.look
    templates.env.globals["avatar_gender"] = avatars.gender_of

    # TEST_CALLS: the page may use the microphone, and open the agent's socket (on the
    # dashboard's own address, which 'self' covers, or TEST_CALL_SOCKET's on a laptop).
    security = dict(SECURITY_HEADERS)
    if settings.test_calls_on:
        security["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"
        if settings.test_call_socket:
            socket_origin = "{0.scheme}://{0.netloc}".format(urlsplit(settings.test_call_socket))
            security["Content-Security-Policy"] += f"; connect-src 'self' {socket_origin}"
    pay_policy = with_sources(security["Content-Security-Policy"], PAY_SOURCES) if razorpay else ""

    same_host_socket = settings.test_calls_on and not settings.test_call_socket

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in security.items():
            response.headers.setdefault(name, value)
        host = request.headers.get("host", "")
        if same_host_socket and HOST_NAME.fullmatch(host):  # older Safari: 'self' alone covers no wss://
            response.headers["Content-Security-Policy"] += f"; connect-src 'self' wss://{host}"
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(PoolTimeout)
    @app.exception_handler(psycopg.OperationalError)
    async def database_down(request: Request, exc: Exception) -> Response:
        log.error("database unavailable: %s", type(exc).__name__)
        return Response("The dashboard can't reach its database right now. Please try again in a minute.\n",
                        status_code=503, media_type="text/plain")

    # ------------------------------------------------------------------ helpers

    def cookie(response: Response, name: str, value: str, max_age: int | None, samesite: str = "lax") -> None:
        response.set_cookie(name, value, max_age=max_age, path="/", httponly=True,
                            secure=settings.cookie_secure, samesite=samesite)

    def csrf_token(request: Request) -> str:
        token = request.cookies.get(CSRF, "")
        if 20 <= len(token) <= 100:
            return token
        if not hasattr(request.state, "csrf"):  # one new token per request, set as a cookie by render()
            request.state.csrf = secrets.token_urlsafe(24)
        return request.state.csrf

    def render(request: Request, name: str, context: dict, status: int = 200) -> Response:
        token = csrf_token(request)
        response = templates.TemplateResponse(request, name, {**context, "csrf": token}, status_code=status)
        if request.cookies.get(CSRF) != token:
            cookie(response, CSRF, token, None, samesite="strict")
        if getattr(request.state, "seen", None):  # shell() opened a page with a number: clear it
            cookie(response, SEEN_COOKIE, request.state.seen, 400 * 86400)
        return response

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin")
        return not (origin and origin != "null" and urlsplit(origin).netloc != request.headers.get("host"))

    async def form(request: Request, limit: int = MAX_FORM_BYTES) -> dict[str, str] | None:
        """The POSTed form, or None if it is too big or fails the CSRF and origin checks."""
        if not same_origin(request):
            return None
        body = await request.body()
        if len(body) > limit:
            return None
        fields = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
        expected = request.cookies.get(CSRF, "")
        if not expected or not hmac.compare_digest(fields.get("csrf", "").encode(), expected.encode()):
            return None
        return fields

    async def upload(request: Request) -> tuple[dict[str, str], str, bytes] | None:
        """A multipart form with one file: (its other fields, the file's name, its bytes); None if
        it is too big, not multipart, or fails the CSRF and origin checks. Read with a limit,
        and parsed by the standard library."""
        sent = await upload_pairs(request)
        return None if sent is None else (dict(sent[0]), sent[1], sent[2])

    async def upload_pairs(request: Request) -> tuple[list[tuple[str, str]], str, bytes] | None:
        """upload()'s form with its fields as (name, value) pairs, a name sent more than once
        (ticked boxes) kept each time."""
        kind = request.headers.get("content-type", "")
        if not same_origin(request) or not kind.lower().startswith("multipart/form-data"):
            return None
        if int(request.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
            return None
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_UPLOAD_BYTES:
                return None
        message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + kind.encode("latin-1") + b"\r\n\r\n" + bytes(body))
        if not message.is_multipart():
            return None
        pairs: list[tuple[str, str]] = []
        filename, data = "", b""
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition") or ""
            payload = part.get_payload(decode=True) or b""
            if part.get_filename() is not None:
                filename, data = part.get_filename() or "", payload
            elif name:
                pairs.append((name, payload.decode("utf-8", "replace")[:1000]))
        expected = request.cookies.get(CSRF, "")
        if not expected or not hmac.compare_digest(dict(pairs).get("csrf", "").encode(), expected.encode()):
            return None
        return pairs, filename, data

    def drop_cookie(response: Response, name: str, samesite: str = "lax") -> None:
        response.delete_cookie(name, path="/", secure=settings.cookie_secure, httponly=True, samesite=samesite)

    def forbidden() -> Response:
        return Response("This form has expired. Go back, reload the page and try again.\n",
                        status_code=403, media_type="text/plain")

    def client_ip(request: Request) -> str | None:
        """The caller's address (Caddy's X-Forwarded-For, trusted by dashboard_app.py), if it is one."""
        try:
            return str(ipaddress.ip_address(request.client.host)) if request.client else None
        except ValueError:
            return None

    def ranged(request: Request, body: bytes, media_type: str) -> Response:
        """`body`, or the one byte range asked for (an audio player seeking)."""
        size = len(body)
        spec = request.headers.get("range", "")
        if spec.startswith("bytes=") and "," not in spec:
            first, _, last = spec[6:].partition("-")
            try:
                start = int(first) if first else max(0, size - int(last))
                end = min(int(last), size - 1) if first and last else size - 1
            except ValueError:
                start, end = 0, -1
            if 0 <= start <= end < size:
                return Response(body[start:end + 1], status_code=206, media_type=media_type,
                                headers={"Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes"})
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        return Response(body, media_type=media_type, headers={"Accept-Ranges": "bytes"})

    async def signed_in(request: Request) -> auth.Session | None:
        return await auth.load_session(db, request.cookies.get(SESSION))

    tasks_on = settings.task_runs or settings.task_observe  # the Task history page exists only while either is recorded (Phase 2d)

    async def shell(request: Request, session: auth.Session, path: str) -> dict:
        """What every page inside the app needs: the workspace, its balance, the sidebar."""
        async with db.workspace(session.workspace_id, session.user_id) as q:
            workspace = await q.one("SELECT name, city, timezone, pipeline FROM workspaces WHERE id = %(ws)s")
            balance = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger "
                                  "WHERE workspace_id = %(ws)s")
            now = datetime.now(ZoneInfo(workspace["timezone"]))
            # The menu's numbers: new leads, new call-backs and new calls since each page was last opened.
            midnight = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            seen = seen_times(request.cookies.get(SEEN_COOKIE, ""))
            if path in SEEN_PAGES:  # opening a page clears its number, now and from here on
                seen[SEEN_PAGES[path]] = math.ceil(now.timestamp())
                request.state.seen = ",".join(f"{k}:{v}" for k, v in seen.items())
            since = {key: datetime.fromtimestamp(seen.get(key, midnight), timezone.utc) for key in SEEN_PAGES.values()}
            counts = await q.one(
                "SELECT (SELECT count(*) FROM leads WHERE workspace_id = %(ws)s AND created_at > %(leads)s"
                + leads.SHOWN + ") AS new_leads,"
                " (SELECT count(*) FROM leads WHERE workspace_id = %(ws)s AND callback_at IS NOT NULL AND NOT done"
                "  AND created_at > %(calendar)s) AS new_backs,"
                " (SELECT count(*) FROM calls WHERE workspace_id = %(ws)s AND started_at > %(calls)s) AS new_calls",
                **since)
            unread = (await q.one("SELECT count(*) FILTER (WHERE unread > 0) AS n FROM whatsapp_chats"
                                  " WHERE workspace_id = %(ws)s") if settings.whatsapp != "off" else {"n": 0})["n"]
        counts = {**counts, **{name: 0 for page, name in (("/leads", "new_leads"), ("/calendar", "new_backs"),
                                                           ("/conversations", "new_calls")) if page == path}}
        plural = lambda n, word: f"{n} new {word}{'' if n == 1 else 's'} since you last looked"
        badges = {"/leads": (counts["new_leads"], plural(counts["new_leads"], "lead")),
                  "/calendar": (counts["new_backs"], plural(counts["new_backs"], "call-back")),
                  "/conversations": (counts["new_calls"], plural(counts["new_calls"], "call")),
                  "/whatsapp": (unread, f"{unread} chat{'' if unread == 1 else 's'} with new messages")}
        # Outreach is only campaigns while Calls out's own call-backs are off: named for what it holds.
        labels = {"/calls-out": "Outbound campaigns"} if settings.campaigns_on and not settings.calls_out_on else {}
        # With campaigns on, Outreach opens on them (Calls out's call-backs are its second tab).
        hrefs = {"/calls-out": "/calls-out/campaigns"} if settings.campaigns_on else {}
        nav = tuple((group, shown) for group, shown in (
            (group, tuple((hrefs.get(link[0], link[0]), labels.get(link[0], link[1]), link[2], *badges.get(link[0], (0, "")))
                          for link in links
                          if (link[0] not in OWNER_ONLY or session.can("owner"))
                          and (link[0] != "/calls-out" or settings.calls_out_on or settings.campaigns_on)
                          and (link[0] != "/whatsapp" or settings.whatsapp != "off")
                          and (link[0] != "/pipeline" or workspace["pipeline"])
                          and (link[0] != "/tasks" or (tasks_on and session.can(*task_view.CAN_VIEW)))))
            for group, links in NAV) if shown)
        money = credits.can_see_money(session)
        rent_warning = release_timer = None
        releasing = settings.auto_release != "off"
        if settings.credits_on and (money or releasing):
            async with db.workspace(session.workspace_id, session.user_id) as q:
                rented = await q.all(
                    "SELECT e164, monthly_rent_paise, rent_paid_until, rent_stopped_at, rent_cycle_days, vobiz_renews_at,"
                    " release_sent_at FROM phone_numbers"
                    " WHERE workspace_id = %(ws)s AND status = 'active' AND rent_paid_until IS NOT NULL"
                    "   AND (rent_stopped_at IS NOT NULL OR release_sent_at IS NOT NULL OR rent_paid_until <= %(soon)s"
                    "        OR vobiz_renews_at <= %(due)s)",
                    soon=now.date() + timedelta(days=max(rent_notices.STAGES)), due=now + auto_release.DUE_BEFORE)
            if money:
                rent_warning = rent_notices.warning(rented, int(balance["paise"]), prices(), now.date(), releasing)
            # The red countdown in the menu: everyone in the workspace sees it (user, 24 Dec 2026).
            release_timer = auto_release.countdown(rented, int(balance["paise"]), prices(), now, settings.auto_release)
        # The menu's credit card: about how many minutes the balance buys, at the Starter voice's price.
        rates = prices()
        minute = (rates.per_minute if rates and rates.billing == "per_minute" else
                  rates.usual_per_minute if rates else {}).get("standard") or 500
        return {"session": session, "workspace": workspace, "initials": initials(workspace["name"]),
                "minutes_left": max(0, int(balance["paise"])) // minute, "minute_price": rupees(minute),
                "first_name": (session.name.split() or [""])[0], "tz": ZoneInfo(workspace["timezone"]),
                "balance_paise": balance["paise"], "nav": nav, "path": hrefs.get(path, path), "money": money,
                "credits_on": settings.credits_on,
                # Only while calls are charged (CREDITS=1): off, nobody hears the busy line.
                "credit_warning": credits.warning(int(balance["paise"]), prices())
                if money and settings.credits_on else None,
                "rent_warning": rent_warning, "release_timer": release_timer,
                "today": f"{now:%A}, {now.day} {now:%B}",
                "theme": request.cookies.get(THEME_COOKIE) if request.cookies.get(THEME_COOKIE) in THEMES else "light"}

    async def app_session(request: Request) -> auth.Session | None:
        """The signed-in user, in a workspace: one who belongs to none (removed from the one
        they were in, or signed up before sign-up made one) gets their own first."""
        session = await signed_in(request)
        if session is not None and session.workspace_id is None:
            first = session.name.split()[0] if session.name.split() else None
            await onboarding.ensure_workspace(db, session.user_id, onboarding.workspace_name(first))
            session = await signed_in(request)
        return session

    async def page(request: Request, path: str, name: str, extra: dict | None = None,
                   status: int = 200) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return render(request, name, {**await shell(request, session, path), **(extra or {})}, status)

    # ------------------------------------------------------------------ health

    @app.get("/health")
    async def health() -> JSONResponse:
        ok = await db.ping()
        return JSONResponse({"ok": ok, "db": ok}, status_code=200 if ok else 503)

    # ------------------------------------------------------------------ privacy and terms (Phase 8c)

    def legal_page(request: Request, page: str) -> Response:
        """/privacy and /terms: public, for everyone (and Google's app review). Who runs Callvilo comes from
        LEGAL_* in the settings; a detail not set is left out."""
        return render(request, f"{page}.html", {
            "page": page, "legal": settings.legal, "updated": LEGAL_UPDATED, "prices": prices(),
            "session_days": auth.SESSION_DAYS, "test_minutes_a_call": test_calls.TEST_SECONDS_A_CALL // 60,
            "test_minutes_a_day": test_calls.TEST_SECONDS_A_DAY // 60})

    @app.get("/privacy")
    async def privacy(request: Request) -> Response:
        return legal_page(request, "privacy")

    @app.get("/terms")
    async def terms(request: Request) -> Response:
        return legal_page(request, "terms")

    # ------------------------------------------------------------------ sign-in

    def first_step() -> str:
        """The sign-in page's first step: Google (with a small link to use a phone number
        instead), or the phone form when Google sign-in is off."""
        return "choose" if settings.google_enabled else "phone"

    @app.get("/login")
    async def login(request: Request) -> Response:
        if await signed_in(request):
            return RedirectResponse("/", status_code=303)
        step = "phone" if request.query_params.get("with") == "phone" else first_step()
        return render(request, "login.html", {"step": step, "phone_input": ""})

    @app.post("/login/send")
    async def login_send(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(fields.get("phone", ""))
        if phone is None:
            return render(request, "login.html", {"step": "phone", "phone_input": fields.get("phone", "")[:20],
                                                  "error": "Enter a 10-digit Indian mobile number."}, 400)
        result = await auth.request_code(db, sender, settings.secret, phone, client_ip(request))
        if not result.ok and not result.wait_s:
            return render(request, "login.html", {"step": "phone", "phone_input": phone[3:],
                                                  "error": result.message}, 429)
        response = RedirectResponse("/login/code", status_code=303)
        cookie(response, LOGIN, phone, LOGIN_COOKIE_S, samesite="strict")
        return response

    @app.get("/login/code")
    async def login_code(request: Request) -> Response:
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        return render(request, "login.html", {"step": "code", "phone": phone,
                                              "wait_s": await auth.seconds_until_resend(db, phone)})

    @app.post("/login/resend")
    async def login_resend(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        result = await auth.request_code(db, sender, settings.secret, phone, client_ip(request))
        context = {"step": "code", "phone": phone, "wait_s": await auth.seconds_until_resend(db, phone)}
        if not result.ok:
            return render(request, "login.html", {**context, "error": result.message}, 429)
        return render(request, "login.html", {**context, "notice": "A new code is on its way."})

    @app.post("/login/verify")
    async def login_verify(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        code = fields.get("code") or "".join(fields.get(f"d{i}", "") for i in range(1, auth.CODE_DIGITS + 1))
        result = await auth.verify_code(db, settings.secret, phone, code)
        if result.user_id is None:
            return render(request, "login.html", {"step": "code", "phone": phone, "error": result.message,
                                                  "wait_s": await auth.seconds_until_resend(db, phone)}, 400)
        return await signed_in_as(request, result.user_id)

    async def signed_in_as(request: Request, user_id, first_name: str | None = None) -> Response:
        # A new user's own workspace first, so the session opens in it and Home is the next page.
        await onboarding.ensure_workspace(db, user_id, onboarding.workspace_name(first_name))
        token = await auth.create_session(db, user_id, client_ip(request), request.headers.get("user-agent", ""))
        session = await auth.load_session(db, token)
        if session is not None and session.workspace_id is not None:
            async with db.workspace(session.workspace_id, session.user_id) as q:
                await activity.add(q, session, "signed_in", ip=client_ip(request))
        response = RedirectResponse("/", status_code=303)
        cookie(response, SESSION, token, auth.SESSION_DAYS * 86400)
        drop_cookie(response, LOGIN, "strict")
        drop_cookie(response, GOOGLE)
        return response

    @app.get("/login/change")
    async def login_change() -> Response:
        response = RedirectResponse("/login", status_code=303)
        drop_cookie(response, LOGIN, "strict")
        return response

    # ------------------------------------------------------------------ sign-in with Google

    @app.get("/login/google")
    async def login_google(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        if await signed_in(request):  # "Start free" on callvilo.tech, already signed in
            return RedirectResponse("/", status_code=303)
        url, flow = google.start(settings)
        response = RedirectResponse(url, status_code=303)
        # Lax, not Strict: it must come back with Google's redirect to the callback.
        cookie(response, GOOGLE, flow, google.FLOW_TTL_S, samesite="lax")
        return response

    @app.get("/login/google/callback")
    async def login_google_callback(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")

        def failed(message: str) -> Response:
            response = render(request, "login.html", {"step": first_step(), "phone_input": "", "error": message}, 400)
            drop_cookie(response, GOOGLE)
            return response

        params = request.query_params
        if params.get("error"):
            cancelled = params.get("error") == "access_denied"
            return failed("Signing in with Google was cancelled." if cancelled else google.FAILED)
        flow = google.read_flow(settings.secret, request.cookies.get(GOOGLE))
        if flow is None or not hmac.compare_digest(params.get("state", "").encode(), flow.state.encode()):
            return failed("That Google sign-in has expired or was started elsewhere. Please try again.")
        try:
            who = await google.finish(settings, google_exchange, flow, params.get("code", ""))
        except google.GoogleError as exc:
            return failed(str(exc))
        result = await auth.google_user(db, who)
        if result.user_id is None:
            return failed(result.message)
        return await signed_in_as(request, result.user_id, who.first_name)

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        if await form(request) is None:
            return forbidden()
        await auth.end_session(db, request.cookies.get(SESSION))
        response = RedirectResponse("/login", status_code=303)
        drop_cookie(response, SESSION)
        return response

    # ------------------------------------------------------------------ the app

    @app.get("/")
    async def home(request: Request) -> Response:
        return await home_page(request, "/")

    @app.get("/hire")
    async def hire(request: Request) -> Response:
        return await home_page(request, "/hire")

    async def home_page(request: Request, path: str, extra: dict | None = None, status: int = 200) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, path)
        chosen = request.query_params.get("industry", "other")
        chosen = chosen if catalogue.industry(chosen) else "other"
        stats = await leads.today(db, session, context["tz"]) if path == "/" else None
        failing = await leads.failing(db, session) if path == "/" else None
        staff = await employees.employee_list(db, session) if path == "/" else []
        # Home is the day's work once someone is hired, led by the live employee (else a ready one,
        # else a paused one); until then it is the hiring steps, templates first.
        hired = sorted((e for e in staff if e["state"] != "draft"), key=lambda e: ("live", "ready").index(e["state"])
                       if e["state"] in ("live", "ready") else 2)
        working = path == "/" and bool(hired)
        return render(request, "home.html", {
            **context, "stats": stats, "failing": failing, "when": leads.when, "industry": catalogue.industry(chosen), "jobs": catalogue.jobs_for(chosen),
            "employees": staff, "working": working, "featured": hired[:1], "hired_count": len(hired),
            "drafts": [e for e in staff if e["state"] == "draft"],
            "callbacks": await schedule.home_callbacks(db, session, context["tz"]) if working else None,
            "stale_days": schedule.STALE_DAYS,
            "latest": await leads.calls_list(db, session, tz=context["tz"], limit=5) if working else [],
            "numbers": await performance.home(db, session, context["tz"], request.query_params.get("range", "7d"))
            if working else None,
            "greeting": greeting(datetime.now(context["tz"]).hour),
            "job_languages": catalogue.languages(catalogue.enquiry_job(chosen)),
            "language": request.query_params.get("language", ""),
            # Hire flow v2: "describe your business" first, the templates a link away (?templates=1).
            "hire_v2": settings.hire_v2 and request.query_params.get("templates") != "1",
            "examples": EXAMPLES, "example": EXAMPLES.get(request.query_params.get("example", "")),
            "example_form": GUIDED.get(request.query_params.get("example", "")),
            "hire_languages": HIRE_LANGUAGES, "hire_asks": HIRE_ASKS,
            # The job types' "Ready today" / "Coming soon" follow the switches that make them work.
            "calls_out_ready": settings.calls_out_on,
            "lists_ready": settings.campaigns_on and settings.campaign_calls_on,
            "ai_left": await ai_left(session, clips=False), **(extra or {})}, status)

    def later(path: str, title: str, phase: str):
        async def view(request: Request) -> Response:
            return await page(request, path, "later.html", {"title": title, "phase": phase})
        view.__name__ = f"later_{path.strip('/')}"
        return view

    async def settings_extra(request: Request, session: auth.Session | None = None) -> dict:
        session = session or await app_session(request)
        return {"calendar": await gcal.connection(db, session) if session and settings.google_enabled else None,
                "calendar_on": settings.google_enabled,
                "can_connect": bool(session and session.can(*gcal.CAN_CONNECT)),
                "calendar_done": request.query_params.get("calendar", ""),
                "skip_rows": await ai_skip.listed(db, session, ZoneInfo("Asia/Kolkata")) if session else [],
                "skip_can_edit": bool(session and ai_skip.can_edit(session)),
                "skip_done": request.query_params.get("skip", ""),
                "skip_added": request.query_params.get("added", "")}

    @app.get("/settings")
    async def settings_page(request: Request) -> Response:
        return await page(request, "/settings", "settings.html", {"saved": request.query_params.get("saved") == "1",
                                                                  **await settings_extra(request)})

    @app.get("/settings/calendar/connect")
    async def calendar_connect(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.can(*gcal.CAN_CONNECT):
            return refused("Only the workspace's owner or a manager can connect Google Calendar.")
        url, flow = gcal.start(settings, session)
        response = RedirectResponse(url, status_code=303)
        cookie(response, CALENDAR, flow, google.FLOW_TTL_S, samesite="lax")  # Lax: back with Google's redirect
        return response

    @app.get("/settings/calendar/callback")
    async def calendar_callback(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)

        async def failed(message: str) -> Response:
            response = await page(request, "/settings", "settings.html",
                                  {**await settings_extra(request, session), "calendar_error": message}, 400)
            drop_cookie(response, CALENDAR)
            return response

        params = request.query_params
        if params.get("error"):
            return await failed("Connecting Google Calendar was cancelled." if params.get("error") == "access_denied"
                                else gcal.FAILED)
        flow = gcal.read_flow(settings.secret, request.cookies.get(CALENDAR))
        if flow is None or not hmac.compare_digest(params.get("state", "").encode(), flow.state.encode()):
            return await failed("That connection has expired or was started elsewhere. Please try again.")
        try:
            await gcal.connect(db, settings, calendar_api, session, flow, params.get("code", ""), client_ip(request))
        except gcal.CalendarError as exc:
            return await failed(str(exc))
        attempts = task_runs.collector()  # None with TASK_RUNS off; connect() above is not a worker attempt (activity_log has it)
        try:  # the busy times now, so calls can offer free times straight away
            await gcal.sync_one(db, settings, calendar_api, session.workspace_id, attempts=attempts)
        except Exception as exc:  # noqa: BLE001 - the loop tries again
            log.warning("calendar: first sync failed: %s: %s", type(exc).__name__, str(exc)[:200])
        task_runs.submit(attempts)  # what sync_one noted, also when it then raised; never waits, never raises
        response = RedirectResponse("/settings?calendar=connected#calendar", status_code=303)
        drop_cookie(response, CALENDAR)
        return response

    @app.post("/settings/calendar/disconnect")
    async def calendar_disconnect(request: Request) -> Response:
        if await form(request) is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await gcal.disconnect(db, settings, calendar_api, session, client_ip(request))
        except gcal.CalendarError as exc:
            return refused(str(exc))
        return RedirectResponse("/settings?calendar=disconnected#calendar", status_code=303)

    # ------------------------------------------------------------------ the Pipeline: Train the AI (25 Dec 2026)

    TRAIN_FORM_BYTES = 400_000  # the large box: 15,000 characters of Telugu, form-encoded

    def train_back(employee_id: str, done: str = "", anchor: str = "") -> Response:
        query = urlencode({k: v for k, v in (("employee", employee_id), ("done", done)) if v})
        return RedirectResponse(f"/pipeline/train?{query}{'#' + anchor if anchor else ''}", status_code=303)

    async def train_page(request: Request, session: auth.Session, employee_id: str | None, extra: dict | None = None,
                         status: int = 200) -> Response:
        tz = ZoneInfo("Asia/Kolkata")
        view = await pipeline_train.page(db, session, employee_id, datetime.now(tz).date())
        if view is None:
            return RedirectResponse("/", status_code=303)
        flags = pilot_checklist.Flags(credits_on=settings.credits_on, whatsapp_on=settings.whatsapp != "off",
                                     outbound_on=settings.outbound != "off", google_on=settings.google_enabled)
        items = {i.label: i for i in await pilot_checklist.checklist(db, session, flags)}
        return await page(request, "/pipeline", "pipeline_train.html",
                          {**view, "done": request.query_params.get("done", ""), "tz": tz, "pilot_items": items,
                           "published": request.query_params.get("n", "")[:6],
                           "bell": await pipeline_bell.bell(db, session, datetime.now(tz)), **(extra or {})}, status)

    @app.get("/pipeline/train")
    async def pipeline_train_get(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await train_page(request, session, request.query_params.get("employee"))

    @app.post("/pipeline/train/instructions")
    async def pipeline_train_save(request: Request) -> Response:
        fields = await form(request, TRAIN_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        employee_id = fields.get("employee", "")
        try:
            changed = await pipeline_train.save_instructions(db, session, employee_id, fields.get("instructions", ""),
                                                              client_ip(request))
        except pipeline_train.Refused as exc:
            return await train_page(request, session, employee_id, {"error": str(exc),
                                                                    "typed": fields.get("instructions", "")[:20000]}, 400)
        return train_back(employee_id, "saved" if changed else "same", "instructions")

    @app.post("/pipeline/train/call-script")
    async def pipeline_train_call_script(request: Request) -> Response:
        """A first-call script (P5): saved, or Callvilo's wording again; used from the next call."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        kind, employee_id = fields.get("kind", ""), fields.get("employee", "")
        text = "" if fields.get("reset") else fields.get("script", "")
        try:
            done = await pipeline_train.save_script(db, session, kind, text, client_ip(request))
        except pipeline_train.Refused as exc:
            return await train_page(request, session, employee_id or None,
                                    {"error": str(exc), "script_typed": {kind: text[:4000]}}, 400)
        return train_back(employee_id, done, f"script-{kind}")

    @app.post("/pipeline/train/timings")
    async def pipeline_train_timings(request: Request) -> Response:
        """The follow-up timings (P5, 29 Dec 2026): saved, or Callvilo's again; used from the rules' next look."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        employee_id = fields.get("employee", "")
        try:
            done = await pipeline_train.save_timings(db, session, fields, client_ip(request))
        except pipeline_train.Refused as exc:
            return await train_page(request, session, employee_id or None, {"error": str(exc)}, 400)
        return train_back(employee_id, done, "timings")

    @app.post("/pipeline/train/publish")
    async def pipeline_train_publish(request: Request) -> Response:
        """Publish from Train the AI, after its confirmation: the employee's own publishing (the same checks,
        greeting clip and test-call gate as on its page), as a new version; the live one stays in the history."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        employee_id = fields.get("employee", "")
        if not pipeline_train.can_edit(session):
            return await train_page(request, session, employee_id,
                                    {"error": "Only the workspace's owner or a manager can publish."}, 400)
        try:
            n = await employees.publish(db, session, employee_id, client_ip(request), recorder=recorder,
                                        require_test_call=test_call_gate(), meter=meter(session))
        except employees.Refused as exc:
            return await train_page(request, session, employee_id, {"error": f"Not published: {exc}"}, 400)
        query = urlencode({"employee": employee_id, "done": "published", "n": str(n)})
        return RedirectResponse(f"/pipeline/train?{query}", status_code=303)

    @app.post("/pipeline/train/restore")
    async def pipeline_train_restore(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_train.restore(db, session, fields.get("employee", ""), fields.get("saved", ""),
                                         client_ip(request))
        except pipeline_train.Refused as exc:
            return await train_page(request, session, fields.get("employee"), {"error": str(exc)}, 400)
        return train_back(fields.get("employee", ""), "restored", "instructions")

    @app.post("/pipeline/train/script")
    async def pipeline_train_script(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_train.use_placement_script(db, session, fields.get("employee", ""), client_ip(request))
        except pipeline_train.Refused as exc:
            return await train_page(request, session, fields.get("employee"), {"error": str(exc)}, 400)
        return train_back(fields.get("employee", ""), "script")

    @app.post("/pipeline/batches")
    async def pipeline_batch_add(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            if fields.get("what") == "samples":
                await pipeline_train.add_samples(db, session, datetime.now(ZoneInfo("Asia/Kolkata")).date(),
                                                 client_ip(request))
            elif fields.get("what") == "delete":
                await pipeline_train.delete_batch(db, session, fields.get("batch", ""), client_ip(request))
            else:
                await pipeline_train.save_batch(db, session, fields, client_ip(request), batch_id=fields.get("batch") or None)
        except pipeline_train.Refused as exc:
            return await train_page(request, session, fields.get("employee"),
                                    {"batch_error": str(exc), "batch_input": fields}, 400)
        return train_back(fields.get("employee", ""), "batch", "batches")

    # ------------------------------------------------------------------ the Pipeline: lists, people, to-dos (26 Dec 2026)

    def pipeline_tz() -> ZoneInfo:
        return ZoneInfo("Asia/Kolkata")

    async def pipeline_view(request: Request, session: auth.Session, name: str, view: dict | None,
                            extra: dict | None = None, status: int = 200) -> Response:
        if view is None:
            return RedirectResponse("/", status_code=303)
        now = datetime.now(pipeline_tz())
        return await page(request, "/pipeline", name, {**view, "tz": pipeline_tz(), "now": now,
                                                       "bell": await pipeline_bell.bell(db, session, now),
                                                       "done": request.query_params.get("done", ""),
                                                       "bad": request.query_params.get("bad", ""), **(extra or {})},
                          status)

    async def pipeline_on(session: auth.Session) -> bool:
        return await pipeline.enabled(db, session)

    async def pipeline_home_page(request: Request, session: auth.Session, extra: dict | None = None,
                                 status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        sheet = {"google": settings.google_enabled, "can_connect": session.can(*pipeline_sheet.CAN_CONNECT),
                 "sheet": await pipeline_sheet.connection(db, session) if settings.google_enabled else None}
        flags = pilot_checklist.Flags(credits_on=settings.credits_on, whatsapp_on=settings.whatsapp != "off",
                                     outbound_on=settings.outbound != "off", google_on=settings.google_enabled)
        sheet["pilot_items"] = await pilot_checklist.checklist(db, session, flags)
        return await pipeline_view(request, session, "pipeline_home.html",
                                   await pipeline.home(db, session, datetime.now(pipeline_tz()),
                                                       request.query_params.get("range", "7")),
                                   {**sheet, **(extra or {})}, status)

    @app.post("/pipeline/notifications/seen")
    async def pipeline_bell_seen(request: Request) -> Response:
        """The bell's "Mark all as read": back to the Pipeline page it was pressed on."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        await pipeline_bell.seen(db, session, datetime.now(pipeline_tz()))
        back = urlsplit(request.headers.get("referer", "")).path
        return RedirectResponse(back if back.startswith("/pipeline") else "/pipeline", status_code=303)

    @app.get("/pipeline")
    async def pipeline_home(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await pipeline_home_page(request, session)

    @app.post("/pipeline/sheet/connect")
    async def pipeline_sheet_connect(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.can(*pipeline_sheet.CAN_CONNECT):
            return refused("Only the workspace's owner or a manager can connect Google Sheets.")
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        url, flow = pipeline_sheet.start(settings, session, fields.get("full_numbers") == "1")
        response = RedirectResponse(url, status_code=303)
        cookie(response, SHEET, flow, google.FLOW_TTL_S, samesite="lax")  # Lax: back with Google's redirect
        return response

    @app.get("/pipeline/sheet/callback")
    async def pipeline_sheet_callback(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)

        async def failed(message: str) -> Response:
            response = await pipeline_home_page(request, session, {"sheet_error": message}, 400)
            drop_cookie(response, SHEET)
            return response

        params = request.query_params
        if params.get("error"):
            return await failed("Connecting Google Sheets was cancelled." if params.get("error") == "access_denied"
                                else pipeline_sheet.FAILED)
        flow = pipeline_sheet.read_flow(settings.secret, request.cookies.get(SHEET))
        if flow is None or not hmac.compare_digest(params.get("state", "").encode(), flow.state.encode()):
            return await failed("That connection has expired or was started elsewhere. Please try again.")
        try:
            await pipeline_sheet.connect(db, settings, sheet_api, session, flow, params.get("code", ""),
                                         client_ip(request))
        except (pipeline_sheet.SheetError, pipeline.Refused) as exc:
            return await failed(str(exc))
        try:  # the lists now, so the sheet isn't empty when they open it
            await pipeline_sheet.sync_one(db, settings, sheet_api, session.workspace_id, force=True)
        except Exception as exc:  # noqa: BLE001 - the worker tries again
            log.warning("sheet: first sync failed: %s: %s", type(exc).__name__, str(exc)[:200])
        response = RedirectResponse("/pipeline?done=sheet#sheet", status_code=303)
        drop_cookie(response, SHEET)
        return response

    @app.post("/pipeline/sheet/disconnect")
    async def pipeline_sheet_disconnect(request: Request) -> Response:
        if await form(request) is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_sheet.disconnect(db, sheet_api, settings, session, client_ip(request))
        except pipeline_sheet.SheetError as exc:
            return refused(str(exc))
        return RedirectResponse("/pipeline?done=sheet_off#sheet", status_code=303)

    @app.post("/pipeline/pilot")
    async def pipeline_pilot(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            _, bad = await pipeline.set_pilot_numbers(db, session, fields.get("numbers", ""), client_ip(request))
        except pipeline.Refused as exc:
            if not await pipeline_on(session):
                return RedirectResponse("/", status_code=303)
            return await pipeline_view(request, session, "pipeline_home.html",
                                       await pipeline.home(db, session, datetime.now(pipeline_tz()),
                                                       request.query_params.get("range", "7")), {"error": str(exc)}, 400)
        query = urlencode({"done": "pilot", **({"bad": ", ".join(bad)[:200]} if bad else {})})
        return RedirectResponse(f"/pipeline?{query}#pilot", status_code=303)

    async def people_page(request: Request, session: auth.Session, extra: dict | None = None, status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        qp = request.query_params
        try:
            number = max(1, int(qp.get("page", "1")))
        except ValueError:
            number = 1
        view = await pipeline.people(db, session, qp.get("list", ""), qp.get("q", ""), number, qp.get("kind", ""),
                                     qp.get("since", ""), tuple(qp.getlist("more")), datetime.now(pipeline_tz()),
                                     qp.get("flag", ""), qp.get("who", ""), qp.get("level", ""))
        view |= {"lists": await pipeline_upload.ready_view(db, session), "n": qp.get("n", "")[:6],
                 "left": qp.get("left", "")[:6]}
        return await pipeline_view(request, session, "pipeline_people.html", view, {"typed": {}, **(extra or {})}, status)

    @app.get("/pipeline/people")
    async def pipeline_people(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await people_page(request, session)

    @app.post("/pipeline/people")
    async def pipeline_add(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            person_id = await pipeline.add_person(db, session, fields, client_ip(request))
        except pipeline.Refused as exc:
            return await people_page(request, session, {"error": str(exc), "typed": fields}, 400)
        return RedirectResponse(f"/pipeline/people/{person_id}?done=added", status_code=303)

    @app.get("/pipeline/sheets/{which}.xlsx")
    async def pipeline_sheet_download(request: Request, which: str) -> Response:
        """The Students or Colleges sheet to fill in (P4): headings, an example row, how to fill it."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session) or which not in pipeline_upload.SHEETS:
            return RedirectResponse("/pipeline/people", status_code=303)
        name, data = pipeline_upload.sheet_file(which)
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                                 "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/pipeline/upload")
    async def pipeline_upload_sheet(request: Request) -> Response:
        sent = await upload(request)
        if sent is None:
            return refused("That file is over 20 MB, or this form has expired. Go back, reload the page and try again.", 413)
        fields, filename, data = sent
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        which = fields.get("which", "")
        try:
            report = await pipeline_upload.import_sheet(db, session, which, filename, data, client_ip(request))
        except pipeline.Refused as exc:
            return await people_page(request, session, {"upload_error": str(exc), "upload_which": which}, 400)
        report["skipped_text"] = pipeline_upload.skipped_text(report["skipped"])
        return await people_page(request, session, {"report": report})

    @app.post("/pipeline/start-calling")
    async def pipeline_start_calling(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            called, left, run_id = await pipeline_upload.start_calling(
                db, session, fields.get("which", ""), client_ip(request), add_tests=fields.get("add_tests") == "1")
        except pipeline.Refused as exc:
            return await people_page(request, session, {"upload_error": str(exc),
                                                        "upload_which": fields.get("which", "")}, 400)
        # Live calling (29 Dec 2026): the calls just started, as they happen
        return RedirectResponse(f"/pipeline/live/{run_id}?done=started&n={called}&left={left}", status_code=303)

    async def live_page(request: Request, session: auth.Session, run_id: str | None, extra: dict | None = None,
                        status: int = 200) -> Response:
        """Live calling (dashboard/pipeline_live.py): the page, or with X-Part: live only its body."""
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        try:
            view = await pipeline_live.view(db, session, run_id, datetime.now(timezone.utc),
                                            bool(templates.env.globals["calls_held"]()))
        except pipeline.Refused as exc:
            return RedirectResponse("/pipeline/live?bad=run", status_code=303) if request.method == "GET" \
                else await live_page(request, session, None, {"error": str(exc)}, 400)
        context = {"can_edit": pipeline.can_edit(session), **(extra or {})}
        if request.headers.get("X-Part") == "live" and view.get("run"):
            return templates.TemplateResponse(request, "_pipeline_live_body.html",
                                              {**view, **context, "csrf": request.cookies.get("cv_csrf", "")},
                                              headers={"Cache-Control": "no-store"})
        if request.query_params.get("bad") == "run":
            context.setdefault("error", "That calling run isn't in this workspace.")
        return await pipeline_view(request, session, "pipeline_live.html", view, context, status)

    @app.get("/pipeline/live")
    async def pipeline_live_latest(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        picked = request.query_params.get("run", "")
        if picked:
            return RedirectResponse(f"/pipeline/live/{quote(picked, safe='')}", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        latest = await pipeline_live.latest(db, session)
        if latest and request.query_params.get("bad") != "run":
            return RedirectResponse(f"/pipeline/live/{latest}", status_code=303)
        return await live_page(request, session, None)

    @app.get("/pipeline/live/{run_id}")
    async def pipeline_live_run(request: Request, run_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await live_page(request, session, run_id)

    @app.post("/pipeline/live/{run_id}/{action}")
    async def pipeline_live_act(request: Request, run_id: str, action: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if action not in ("pause", "resume", "stop"):
            return RedirectResponse(f"/pipeline/live/{quote(run_id, safe='')}", status_code=303)
        try:
            if action == "stop":
                n = await pipeline_live.stop(db, session, run_id, client_ip(request))
                return RedirectResponse(f"/pipeline/live/{quote(run_id, safe='')}?done=stopped&n={n}", status_code=303)
            await (pipeline_live.pause if action == "pause" else pipeline_live.resume)(db, session, run_id,
                                                                                     client_ip(request))
        except pipeline.Refused as exc:
            return await live_page(request, session, run_id, {"error": str(exc)}, 400)
        return RedirectResponse(f"/pipeline/live/{quote(run_id, safe='')}?done={action}d", status_code=303)

    @app.post("/pipeline/upload/clear")
    async def pipeline_upload_clear(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            gone = await pipeline_upload.clear_waiting(db, session, fields.get("which", ""), client_ip(request))
        except pipeline.Refused as exc:
            return await people_page(request, session, {"upload_error": str(exc)}, 400)
        return RedirectResponse(f"/pipeline/people?done=cleared&n={gone}#lists", status_code=303)

    async def person_page(request: Request, session: auth.Session, person_id: str, extra: dict | None = None,
                          status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        view = await pipeline.person(db, session, person_id, request.query_params.get("show", ""))
        if view is None:
            return RedirectResponse("/pipeline/people", status_code=303)
        outcomes = {"outcomes": await pipeline_outcomes.person_outcomes(db, session, view["person"]["id"]),
                    "outcome_choices": pipeline_outcomes.OUTCOMES, "step_labels": pipeline.STEP_LABELS,
                    "bookings": (booked := await pipeline_bookings.for_person(db, session, view["person"]["id"])),
                    "booking_choices": pipeline_bookings.choices(view["person"]["kind"], booked),
                    "booking_modes": pipeline_bookings.MODES,
                    "journey": await pipeline_reports.person_journey(db, session, view["person"])}  # phase 6
        return await pipeline_view(request, session, "pipeline_person.html", view, {**outcomes, **(extra or {})},
                                   status)

    # Bookings and admissions (Live calling, phase 4, 29 Dec 2026; dashboard/pipeline_bookings.py)
    async def bookings_page(request: Request, session: auth.Session, extra: dict | None = None,
                            status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        qp = request.query_params
        if request.method == "POST":
            ref = urlsplit(request.headers.get("referer", ""))
            qp = dict(parse_qsl(ref.query)) if ref.path == "/pipeline/bookings" else {}
        view = await pipeline_bookings.page(db, session, qp.get("track", ""), qp.get("status", ""))
        return await pipeline_view(request, session, "pipeline_bookings.html", view, extra, status)

    # ------------------------------------------------------------------ the Pipeline: reports (phase 6, 29 Dec 2026)

    async def report_data(request: Request, session: auth.Session) -> dict:
        ws_tz = await pipeline_reports_tz(session)
        f = pipeline_reports.parse(request.query_params, datetime.now(ws_tz).date())
        page = request.query_params.get("page", "1")
        return await pipeline_reports.report(db, session, f, int(page) if page.isdigit() else 1)

    async def pipeline_reports_tz(session: auth.Session) -> ZoneInfo:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            row = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
        return ZoneInfo((row or {}).get("timezone") or "Asia/Kolkata")

    @app.get("/pipeline/reports")
    async def pipeline_reports_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        return await pipeline_view(request, session, "pipeline_reports.html", await report_data(request, session))

    @app.get("/pipeline/reports.{ext}")
    async def pipeline_reports_file(request: Request, ext: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if ext not in ("csv", "xlsx") or not await pipeline_on(session):
            return refused("Not found", 404)
        data = await report_data(request, session)
        if ext == "csv":
            body, media = pipeline_reports.csv_text(data).encode("utf-8"), "text/csv; charset=utf-8"
            name = pipeline_reports.filename(data["f"], "csv")
        else:
            name, body = pipeline_reports.xlsx(data)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(body, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.get("/pipeline/bookings")
    async def pipeline_bookings_list(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await bookings_page(request, session)

    async def booking_saved(request: Request, booking_id: str = "") -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        from_list = fields.get("back") == "bookings"
        try:
            person_id = await pipeline_bookings.save(db, session, fields.get("person", ""), fields, client_ip(request),
                                                     booking_id)
        except pipeline.Refused as exc:
            if from_list or not fields.get("person"):
                return await bookings_page(request, session, {"error": str(exc)}, 400)
            return await person_page(request, session, fields.get("person", ""), {"error": str(exc)}, 400)
        if from_list:
            back = todo_back(request, "/pipeline/bookings")
            return RedirectResponse(back + ("&" if "?" in back else "?") + "done=booking", status_code=303)
        return RedirectResponse(f"/pipeline/people/{quote(person_id, safe='')}?done=booking#bookings", status_code=303)

    @app.post("/pipeline/bookings")
    async def pipeline_booking_add(request: Request) -> Response:
        return await booking_saved(request)

    @app.post("/pipeline/bookings/{booking_id}")
    async def pipeline_booking_change(request: Request, booking_id: str) -> Response:
        return await booking_saved(request, booking_id)

    @app.post("/pipeline/outcomes/{outcome_id}")
    async def pipeline_outcome_correct(request: Request, outcome_id: str) -> Response:
        """The team corrects a call's outcome (phase 2, dashboard/pipeline_outcomes.py)."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            person_id = await pipeline_outcomes.correct(db, session, outcome_id, fields.get("outcome", ""),
                                                        fields.get("note", ""), client_ip(request))
        except pipeline.Refused as exc:
            return Response(str(exc), status_code=400, media_type="text/plain")
        return RedirectResponse(f"/pipeline/people/{quote(person_id, safe='')}?done=outcome#outcomes", status_code=303)

    @app.get("/pipeline/people/{person_id}")
    async def pipeline_person(request: Request, person_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await person_page(request, session, person_id)

    @app.post("/pipeline/people/{person_id}")
    async def pipeline_person_act(request: Request, person_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline.act(db, session, person_id, fields.get("what", ""), fields, client_ip(request))
        except pipeline.Refused as exc:
            if fields.get("back") == "whatsapp":
                return await wa_page(request, session, {"error": str(exc)}, 400)
            return await person_page(request, session, person_id, {"error": str(exc)}, 400)
        if fields.get("back") == "whatsapp":  # the person column on the WhatsApp page
            return wa_back(request, fields.get("what", "")[:12])
        if fields.get("back") == "list":  # a row's menu on People: back to the same list, filters and page kept
            back = urlsplit(request.headers.get("referer", ""))
            if back.path == "/pipeline/people":
                return RedirectResponse(back.path + (f"?{back.query}" if back.query else ""), status_code=303)
            return RedirectResponse("/pipeline/people", status_code=303)
        if fields.get("back") == "todo":  # a note from the To-do page
            return RedirectResponse(todo_back(request), status_code=303)
        return RedirectResponse(f"/pipeline/people/{person_id}?done={fields.get('what', '')[:12]}", status_code=303)

    @app.post("/pipeline/people/{person_id}/task")
    async def pipeline_person_task(request: Request, person_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline.add_task(db, session, person_id, fields.get("title", ""), fields.get("due", ""),
                                    client_ip(request), fields.get("assignee", ""))
        except pipeline.Refused as exc:
            if fields.get("back") == "calls":
                return await calls_page(request, session, {"error": str(exc)}, 400)
            return await person_page(request, session, person_id, {"error": str(exc)}, 400)
        if fields.get("back") == "calls":
            back = todo_back(request, "/pipeline/calls")
            return RedirectResponse(back + ("&" if "?" in back else "?") + "done=task", status_code=303)
        return RedirectResponse(f"/pipeline/people/{person_id}?done=task", status_code=303)

    def todo_back(request: Request, page: str = "/pipeline/todo") -> str:
        """Back to the list it was changed on (To-do, or Calls), its tab, filters, page and opened call kept."""
        back = urlsplit(request.headers.get("referer", ""))
        query = urlencode([(k, v) for k, v in parse_qsl(back.query) if k != "done"])
        return back.path + (f"?{query}" if query else "") if back.path == page else page

    async def todo_page(request: Request, session: auth.Session, extra: dict | None = None, status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        qp = request.query_params
        try:
            number = max(1, int(qp.get("page", "1")))
        except ValueError:
            number = 1
        view = await pipeline.todo(db, session, qp.get("show", ""), assignee=qp.get("assignee", ""),
                                   kind=qp.get("kind", ""), priority=qp.get("priority", ""), due=qp.get("due", ""),
                                   page=number, now=datetime.now(pipeline_tz()))
        return await pipeline_view(request, session, "pipeline_todo.html", view, {"typed": {}, **(extra or {})}, status)

    @app.get("/pipeline/todo")
    async def pipeline_todo(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await todo_page(request, session)

    @app.post("/pipeline/todo")
    async def pipeline_todo_add(request: Request) -> Response:
        """Add a to-do from the To-do page: for someone on the list, due when, for whom on the team."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        try:
            await pipeline.add_task(db, session, fields.get("person", ""), fields.get("title", ""), fields.get("due", ""),
                                    client_ip(request), fields.get("assignee", ""))
        except pipeline.Refused as exc:
            return await todo_page(request, session, {"error": str(exc), "typed": fields}, 400)
        return RedirectResponse("/pipeline/todo?done=added", status_code=303)

    @app.post("/pipeline/todo/{task_id}/edit")
    async def pipeline_todo_edit(request: Request, task_id: str) -> Response:
        """Reschedule a team to-do, or change who it is for."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            person_id = await pipeline.update_task(db, session, task_id, {k: v for k, v in fields.items()
                                                                          if k in ("due", "assignee")}, client_ip(request))
        except pipeline.Refused as exc:
            if not await pipeline_on(session):
                return RedirectResponse("/", status_code=303)
            return await todo_page(request, session, {"error": str(exc)}, 400)
        if fields.get("back") == "person":
            return RedirectResponse(f"/pipeline/people/{person_id}?done=task", status_code=303)
        return RedirectResponse(todo_back(request), status_code=303)

    @app.post("/pipeline/todo/{task_id}")
    async def pipeline_todo_done(request: Request, task_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            person_id = await pipeline.finish_task(db, session, task_id, fields.get("note", ""), client_ip(request),
                                                   cancel=fields.get("what") == "drop")
        except pipeline.Refused as exc:
            if not await pipeline_on(session):
                return RedirectResponse("/", status_code=303)
            return await todo_page(request, session, {"error": str(exc)}, 400)
        if fields.get("back") == "person":
            return RedirectResponse(f"/pipeline/people/{person_id}?done=task", status_code=303)
        return RedirectResponse(todo_back(request), status_code=303)

    # ------------------------------------------------------------------ the Pipeline: automatic calls (26 Dec 2026)

    async def calls_page(request: Request, session: auth.Session, extra: dict | None = None, status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        qp = request.query_params
        try:
            number = max(1, int(qp.get("page", "1")))
        except ValueError:
            number = 1
        view = await pipeline_calls.history(db, session, tab=qp.get("tab", ""), when=qp.get("when", ""),
                                            employee=qp.get("employee", ""), outcome=qp.get("outcome", ""),
                                            page=number, opened=qp.get("call", ""))
        hours = view["hours"]
        return await pipeline_view(request, session, "pipeline_calls.html", view,
                                   {"can_edit": pipeline.can_edit(session), "outbound_mode": settings.outbound,
                                    "days_text": calls_out.days_text(hours["days"]) if hours else "", **(extra or {})},
                                   status)

    @app.get("/pipeline/calls")
    async def pipeline_calls_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await calls_page(request, session)

    @app.post("/pipeline/calls/rules")
    async def pipeline_calls_rules(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_calls.save_rules(db, session, {k for k in pipeline_calls.STEPS if fields.get(f"on_{k}")},
                                            client_ip(request))
        except pipeline.Refused as exc:
            return await calls_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/calls?done=rules#rules", status_code=303)

    @app.post("/pipeline/people/{person_id}/call")
    async def pipeline_person_call(request: Request, person_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_calls.call_now(db, session, person_id, fields.get("step", ""), client_ip(request))
        except pipeline.Refused as exc:
            if fields.get("back") == "calls":
                return await calls_page(request, session, {"error": str(exc)}, 400)
            if fields.get("back") == "whatsapp":
                return await wa_page(request, session, {"error": str(exc)}, 400)
            return await person_page(request, session, person_id, {"error": str(exc)}, 400)
        if fields.get("back") == "whatsapp":
            return wa_back(request, "call")
        if fields.get("back") == "calls":
            back = todo_back(request, "/pipeline/calls")
            return RedirectResponse(back + ("&" if "?" in back else "?") + "done=call", status_code=303)
        return RedirectResponse(f"/pipeline/people/{person_id}?done=call", status_code=303)

    # ------------------------------------------------------------------ the Pipeline: WhatsApp (26 Dec 2026)

    async def wa_page(request: Request, session: auth.Session, extra: dict | None = None, status: int = 200) -> Response:
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        qp = request.query_params
        if request.method == "POST":  # refused: the same chat, filter and search as the page it was sent from
            ref = urlsplit(request.headers.get("referer", ""))
            qp = dict(parse_qsl(ref.query)) if ref.path == "/pipeline/whatsapp" else {}
        view = await pipeline_whatsapp.templates_view(db, session, settings.dashboard_url)
        view |= await pipeline_wa_auto.view(db, session)
        view |= await pipeline_team_updates.settings_view(db, session)
        view |= await pipeline_whatsapp.inbox(db, session, show=qp.get("show", ""), search=qp.get("q", "")[:80],
                                             opened=qp.get("chat", ""))
        query = {k: v for k, v in (("show", "" if view["show"] == "all" else view["show"]), ("q", view["search"])) if v}
        return await pipeline_view(request, session, "pipeline_whatsapp.html", {**view, "query": query},
                                   {"outbound_mode": settings.outbound, **(extra or {})}, status)

    def wa_back(request: Request, done: str) -> RedirectResponse:
        back = todo_back(request, "/pipeline/whatsapp")
        return RedirectResponse(back + ("&" if "?" in back else "?") + f"done={done}", status_code=303)

    @app.post("/pipeline/whatsapp/{chat_id}/reply")
    async def pipeline_wa_reply(request: Request, chat_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        error = await pipeline_whatsapp.team_message(db, wa_graph, settings.secret, session, chat_id,
                                                     fields.get("text", ""), client_ip(request))
        if error:
            return await wa_page(request, session, {"error": error, "draft": fields.get("text", "")[:4096]}, 400)
        return wa_back(request, "sent")

    @app.post("/pipeline/whatsapp/{chat_id}/{how}")
    async def pipeline_wa_hand(request: Request, chat_id: str, how: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if how not in ("take-over", "hand-back") or not await pipeline_on(session):
            return refused("Not allowed", 403)
        change = whatsapp.take_over if how == "take-over" else whatsapp.hand_back
        if not await change(db, session, chat_id, client_ip(request)):
            return refused("Not allowed", 403)
        return wa_back(request, how.replace("-", "_"))

    @app.post("/pipeline/whatsapp/rules")
    async def pipeline_wa_rules(request: Request) -> Response:
        """WhatsApp after a call, by its outcome (Live calling, phase 3, 29 Dec 2026)."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        try:
            await pipeline_wa_auto.save(db, session, {o for o in pipeline_wa_auto.SWITCHABLE if fields.get(f"on_{o}")},
                                        client_ip(request))
        except pipeline.Refused as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=wa_rules#after-calls", status_code=303)

    async def team_form(request: Request):
        fields = await form(request)
        if fields is None:
            return None, forbidden()
        session = await app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return None, RedirectResponse("/", status_code=303)
        return (fields, session), None

    @app.post("/pipeline/team-updates")
    async def pipeline_team_save(request: Request) -> Response:
        """Team updates on WhatsApp (Live calling, phase 5, 29 Dec 2026)."""
        got, answer = await team_form(request)
        if answer is not None:
            return answer
        fields, session = got
        try:
            await pipeline_team_updates.save(db, session, fields, client_ip(request))
        except pipeline.Refused as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=team#team-updates", status_code=303)

    @app.post("/pipeline/team-updates/submit")
    async def pipeline_team_submit(request: Request) -> Response:
        got, answer = await team_form(request)
        if answer is not None:
            return answer
        _fields, session = got
        try:
            await pipeline_team_updates.submit_template(db, wa_graph, settings.secret, session,
                                                        settings.dashboard_url, client_ip(request))
        except pipeline.Refused as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=team_submitted#team-updates", status_code=303)

    @app.post("/pipeline/team-updates/test")
    async def pipeline_team_test(request: Request) -> Response:
        got, answer = await team_form(request)
        if answer is not None:
            return answer
        _fields, session = got
        try:
            await pipeline_team_updates.send_test(db, wa_graph, settings.secret, session, client_ip(request))
        except pipeline.Refused as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=team_test#team-updates", status_code=303)

    @app.get("/pipeline/whatsapp")
    async def pipeline_wa(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await wa_page(request, session)

    @app.post("/pipeline/brochure")
    async def pipeline_brochure_upload(request: Request) -> Response:
        sent = await upload(request)
        if sent is None:
            return refused("That file is over 20 MB, or this form has expired. Go back, reload the page and try again.", 413)
        fields, filename, data = sent
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_whatsapp.save_brochure(db, session, fields.get("which", ""), filename, data, client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=brochure#brochures", status_code=303)

    @app.post("/pipeline/brochure/remove")
    async def pipeline_brochure_remove(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_whatsapp.remove_brochure(db, session, fields.get("which", ""), client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=sample#brochures", status_code=303)

    @app.post("/pipeline/course-pdf")
    async def pipeline_course_pdf(request: Request) -> Response:
        sent = await upload(request)
        if sent is None:
            return refused("That file is over 20 MB, or this form has expired. Go back, reload the page and try again.", 413)
        fields, filename, data = sent
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_whatsapp.save_course_pdf(db, session, fields.get("course", ""), filename, data,
                                                    client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=course_pdf#courses", status_code=303)

    @app.post("/pipeline/course-pdf/remove")
    async def pipeline_course_pdf_remove(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_whatsapp.remove_course_pdf(db, session, fields.get("course", ""), client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=course_pdf_removed#courses", status_code=303)

    @app.post("/pipeline/templates")
    async def pipeline_templates_submit(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            _, refusals = await pipeline_whatsapp.submit_templates(db, wa_graph, settings.secret, session,
                                                                   settings.dashboard_url, client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc)}, 400)
        if refusals:
            return await wa_page(request, session, {"error": "Meta refused: " + "; ".join(refusals)[:600]}, 400)
        return RedirectResponse("/pipeline/whatsapp?done=submitted#templates", status_code=303)

    @app.post("/pipeline/templates/{base}/publish")
    async def pipeline_template_publish(request: Request, base: str) -> Response:
        """The business's own wording for one of the Pipeline's messages: a new version, sent to Meta for review;
        the one before keeps going out until Meta approves it (migrations/0060)."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await pipeline_whatsapp.publish_message(db, wa_graph, settings.secret, session, settings.dashboard_url,
                                                    base[:100], fields.get("text", "")[:3000], client_ip(request))
        except (pipeline_whatsapp.Refused, pipeline.Refused) as exc:
            return await wa_page(request, session, {"error": str(exc), "editing": base[:100],
                                                    "edited": fields.get("text", "")[:3000]}, 400)
        return RedirectResponse(f"/pipeline/whatsapp?done=published#msg-{base[:100]}", status_code=303)

    @app.get("/b/{token}/{which}")
    async def public_brochure(request: Request, token: str, which: str) -> Response:
        """A Pipeline brochure by its workspace's link: for Meta (which fetches it to send) and the message's
        View brochure button. No sign-in; never a resume."""
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        if which == "courses" or which.startswith("c-"):  # the course messages' pages (P3)
            shown = await pipeline_whatsapp.course_pages(db, token, which, today)
            if shown is None:
                return Response("Not found\n", status_code=404, media_type="text/plain")
            if "pdf" in shown:
                pdf = shown["pdf"]
                return Response(bytes(pdf["data"]), media_type="application/pdf",
                                headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(pdf['filename'])}",
                                         "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})
            response = render(request, "pipeline_course_page.html", shown)
            response.headers["Cache-Control"] = "public, max-age=300"
            response.headers["X-Robots-Tag"] = "noindex"
            return response
        found = await pipeline_whatsapp.public_brochure(db, token, which, today)
        if found is None:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        name, data = found
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}",
                                 "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})

    @app.get("/pipeline/files/{file_id}")
    async def pipeline_file(request: Request, file_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await pipeline_on(session):
            return RedirectResponse("/", status_code=303)
        found = await pipeline_whatsapp.person_file(db, session, file_id)
        if found is None:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        return Response(bytes(found["data"]), media_type=found["mime"],
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(found['filename'])}",
                                 "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/settings/no-ai/add")
    async def no_ai_add(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        added, error = await ai_skip.add(db, session, fields.get("numbers", ""), fields.get("note", ""),
                                         client_ip(request))
        if error:
            return await page(request, "/settings", "settings.html",
                              {"skip_error": error, "skip_input": fields.get("numbers", "")[:4000],
                               "skip_note": fields.get("note", "")[:ai_skip.NOTE_CHARS],
                               **await settings_extra(request, session)}, 400)
        return RedirectResponse(f"/settings?skip=added&added={added}#no-ai", status_code=303)

    @app.post("/settings/no-ai/remove")
    async def no_ai_remove(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        await ai_skip.remove(db, session, fields.get("number", ""), client_ip(request))
        return RedirectResponse("/settings?skip=removed#no-ai", status_code=303)

    @app.post("/settings/workspace")
    async def rename_workspace(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        error = await onboarding.rename_workspace(db, session, fields.get("name", ""), client_ip(request))
        if error:
            return await page(request, "/settings", "settings.html",
                              {"error": error, "name_input": fields.get("name", "")[:100],
                               **await settings_extra(request, session)}, 400)
        return RedirectResponse("/settings?saved=1", status_code=303)

    # ------------------------------------------------------------------ numbers and credits

    @app.get("/billing")
    async def billing_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/billing")
        if not credits.can_see_money(session):
            return render(request, "billing.html", {**context, "hidden": True}, 403)
        filters = credits.filters_of(request.query_params)
        current = prices()
        overview = await credits.overview(db, session, filters, context["tz"])
        today = datetime.now(context["tz"]).date()
        numbers = [{**n, **credits.number_state(n, current, today)} for n in overview["numbers"]]
        search = clean_search(request.query_params.get("q", ""))
        renewals, for_sale = await asyncio.gather(vobiz_renewals(numbers), billing_for_sale(search))
        for n in numbers:
            n["renews"] = renewals.get(n["e164"])
        cart = cart_of(current, request.query_params, str(session.workspace_id) in settings.pay_test_workspaces)
        if cart is not None:
            wanted = request.query_params.get("number", "")
            cart["number"] = next((x for x in for_sale["numbers"] if x["e164"] == wanted), None)
            cart["total"] = cart["credit"] + (cart["number"]["quote"].first_month if cart["number"] else 0)
        response = render(request, "billing.html", {
            **context, **overview, "numbers": numbers, "filters": filters, "prices": current,
            "numbers_on": settings.numbers_on, "for_sale": for_sale, "search": search,
            "cart": cart, "pay_on": razorpay is not None and cart is not None,
            "paid": request.query_params.get("paid") == "1",
            "KIND_FILTERS": credits.KIND_FILTERS, "query": credits.query_of(filters),
            "is_filtered": any(filters.values()), "today_iso": today.isoformat()})
        if razorpay is not None and cart is not None:
            response.headers["Content-Security-Policy"] = pay_policy
        return response

    async def pay_session(request: Request) -> tuple[auth.Session | None, dict | None, JSONResponse | None]:
        """(session, form) for the Pay endpoints, or the JSON answer to send instead."""
        if razorpay is None:
            return None, None, JSONResponse({"error": "Paying online isn’t switched on."}, status_code=404)
        fields = await form(request)
        if fields is None:
            return None, None, JSONResponse({"error": "This page is out of date. Reload it and try again."},
                                            status_code=403)
        session = await app_session(request)
        if session is None:
            return None, None, JSONResponse({"error": "Sign in again."}, status_code=401)
        if not credits.can_see_money(session):
            return None, None, JSONResponse({"error": "Only the workspace's owner and managers can add credits."},
                                            status_code=403)
        return session, fields, None

    @app.post("/billing/pay")
    async def billing_pay(request: Request) -> Response:
        """The cart's Pay button: a Razorpay order for its minutes (and number), priced here. JSON."""
        session, fields, refused = await pay_session(request)
        if refused is not None:
            return refused
        number = None
        e164 = (fields.get("number") or "").strip()
        if e164:
            try:
                _, quote = await asyncio.wait_for(number_buy.prepare(vobiz, number_price(), e164), VOBIZ_READ_S)
            except number_buy.BuyRefused as exc:
                return JSONResponse({"error": f"{exc} Remove it from your cart to pay for the minutes."},
                                    status_code=409)
            except asyncio.TimeoutError:
                return JSONResponse({"error": "Our number provider took too long to answer. Please try again."},
                                    status_code=504)
            number = (e164, quote.first_month)
        try:
            order = await payments.start(db, razorpay, session, prices(), fields.get("minutes", ""), number,
                                         fields.get("amount", ""),
                                         str(session.workspace_id) in settings.pay_test_workspaces)
        except payments.PayRefused as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        return JSONResponse(order)

    @app.post("/billing/pay/verify")
    async def billing_pay_verify(request: Request) -> Response:
        """What Razorpay's checkout handed the page when the payment succeeded: credited once it is proven. JSON."""
        session, fields, refused = await pay_session(request)
        if refused is not None:
            return refused
        try:  # rent is due by the India date, as in ./deploy.sh add-credits
            done = await payments.confirm(db, razorpay, session, prices(), fields.get("razorpay_order_id", ""),
                                          fields.get("razorpay_payment_id", ""), fields.get("razorpay_signature", ""),
                                          datetime.now(ZoneInfo("Asia/Kolkata")).date(), client_ip(request))
        except payments.PayRefused as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        if done["number"] and settings.numbers_on:  # the cart had a number: buy it with the credits just added
            after = "/numbers/buy?" + urlencode({"e164": done["number"]})
        else:
            after = "/billing?paid=1#ledger-title"
        return JSONResponse({"ok": True, "credited": done["credited"], "balance": done["balance"], "next": after})

    @app.post("/razorpay/webhook")
    async def razorpay_webhook(request: Request) -> Response:
        """Razorpay's webhook (payment.captured, order.paid): credits a payment the page never confirmed.
        No session and no CSRF token: Razorpay's signature under RAZORPAY_WEBHOOK_SECRET is the proof."""
        if razorpay is None or not settings.razorpay_webhook_secret:
            return Response(status_code=404)
        if int(request.headers.get("content-length") or 0) > RAZORPAY_WEBHOOK_BYTES:
            return Response(status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > RAZORPAY_WEBHOOK_BYTES:
                return Response(status_code=413)
        if not payments.webhook_signed(settings.razorpay_webhook_secret, bytes(body),
                                       request.headers.get("x-razorpay-signature")):
            log.warning("payments: a Razorpay webhook with a missing or wrong signature was refused")
            return Response(status_code=400)
        try:
            payload = json.loads(bytes(body))
        except ValueError:
            return Response(status_code=200)  # signed but unreadable: sending it again won't help
        # The database down raises: a 5xx, and Razorpay sends it again later.
        done, alert = await payments.on_webhook(db, payload, prices(), datetime.now(ZoneInfo("Asia/Kolkata")).date())
        if done:
            log.info("payments: webhook: %s", done)
        if alert:
            await admin_alert("payments", alert)
        return Response(status_code=200)

    async def vobiz_renewals(rows: list[dict]) -> dict:
        """e164 -> the date Vobiz next renews it, for each number of the page with no rent date of ours (a
        number set up by hand, like the first one). Read-only; a slow or failed read just leaves it out."""
        async def one(e164: str):
            try:
                owned = await asyncio.wait_for(vobiz.reader.owned_one(e164), VOBIZ_READ_S)
            except (VobizError, asyncio.TimeoutError, httpx.HTTPError) as exc:
                log.warning("billing: Vobiz renewal of %s not read: %s", e164, exc)
                return e164, None
            return e164, owned.next_billing if owned is not None else None
        found = await asyncio.gather(*(one(n["e164"]) for n in rows if n.get("next") is None))
        return {e164: day for e164, day in found if day is not None}

    async def billing_for_sale(search: str) -> dict:
        """The first FOR_SALE_SHOWN landline numbers Vobiz has for sale, at our price (dashboard/numbers.py),
        for the Numbers & credits page. Read-only: buying stays on /numbers (NUMBERS=1)."""
        try:
            found = await asyncio.wait_for(numbers.available(vobiz, number_price(), search=search, page=1,
                                                             kind="landline"), VOBIZ_READ_S)
        except asyncio.TimeoutError:
            found = {"numbers": [], "error": "Our provider took too long to answer.", "total": 0, "source": ""}
        except httpx.HTTPError as exc:
            log.warning("billing: numbers for sale not read: %s", exc)
            found = {"numbers": [], "error": "Our provider couldn’t be reached.", "total": 0, "source": ""}
        return {**found, "numbers": found["numbers"][:FOR_SALE_SHOWN]}

    paid_with: dict[str, str] = {}  # payment id -> how it was paid ("UPI", "Card ending 4242"), read once from Razorpay

    async def payment_method(payment_id: str) -> str:
        """How a payment was paid, for its receipt: asked of Razorpay once (3 s at most), then remembered. "" when
        Razorpay isn't set up or doesn't answer in time: the receipt then just says Razorpay."""
        if payment_id in paid_with or razorpay is None:
            return paid_with.get(payment_id, "")
        try:
            label = payments.method_label(await asyncio.wait_for(razorpay.payment(payment_id), 3.0))
        except (payments.GatewayError, asyncio.TimeoutError, httpx.HTTPError) as exc:
            log.warning("payments: receipt: how %s was paid not read: %s", payment_id, exc)
            return ""
        if label:
            paid_with[payment_id] = label
        return label

    @app.get("/billing/receipts/{payment_id}")
    async def billing_receipt(request: Request, payment_id: str) -> Response:
        """A payment's receipt (Credit history's Receipt link): the whole page, or with X-Part: receipt only the
        receipt itself, which the billing page shows in a window over itself (app.js)."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/billing")
        if not credits.can_see_money(session):
            return render(request, "billing.html", {**context, "hidden": True}, 403)
        order = await payments.receipt(db, session, payment_id)
        if order is None:
            return render(request, "receipt.html", {**context, "order": None}, 404)
        tz = context["tz"]
        rate = prices().one_rate if prices() is not None else 0
        receipt = {"order": order, "number": payments.receipt_number(order),
                   "paid": order["paid_at"].astimezone(tz).strftime("%-d %b %Y, %-I:%M %p"),
                   "method": await payment_method(order["razorpay_payment_id"]),
                   "credit": order["amount_paise"] - order["fee_paise"],
                   "pack": bool(rate) and order["minutes"] * rate == order["amount_paise"] and not order["number_e164"],
                   "legal": settings.legal}
        if request.headers.get("x-part") == "receipt":
            return render(request, "_receipt.html", {**context, **receipt})
        return render(request, "receipt.html", {**context, **receipt})

    @app.get("/billing.csv")
    async def billing_csv(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not credits.can_see_money(session):
            return Response("Only the workspace's owner and managers can see its credits.\n", status_code=403,
                            media_type="text/plain")
        context = await shell(request, session, "/billing")
        overview = await credits.overview(db, session, credits.filters_of(request.query_params), context["tz"],
                                          limit=10_000)
        day = datetime.now(context["tz"])
        return Response(credits.csv_text(overview["rows"], context["tz"]), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="credits-{day:%Y-%m-%d}.csv"'})

    async def numbers_session(request: Request):
        """(session, shell context) for the numbers pages, or the Response to send instead."""
        if not settings.numbers_on:
            return None, Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/billing")
        if not credits.can_see_money(session):
            return None, render(request, "numbers.html", {**context, "hidden": True}, 403)
        return session, context

    def chosen_employee(request: Request, view: dict) -> str:
        """?for=<employee>: the employee whose Phone number card sent the owner here (part 7d),
        kept through the list to the buy page; "" unless it is one of those that can answer."""
        wanted = request.query_params.get("for", "")
        return wanted if any(str(e["id"]) == wanted for e in view["employees"]) else ""

    @app.get("/numbers")
    async def numbers_page(request: Request) -> Response:
        """The numbers for sale, by Landline and Mobile, at our price (dashboard/numbers.py). NUMBERS=1 only."""
        session, context = await numbers_session(request)
        if session is None:
            return context
        search = clean_search(request.query_params.get("q", ""))
        kind = request.query_params.get("type", "landline")
        kind = kind if kind in numbers.KINDS else "landline"
        page_n = request.query_params.get("page", "1")
        page_n = int(page_n) if page_n.isdigit() and 1 <= int(page_n) <= 1000 else 1
        price = number_price()
        found = await numbers.available(vobiz, price, search=search, page=page_n, kind=kind)
        view = await number_buy.standing(db, session)
        return render(request, "numbers.html", {**context, **found, "search": search, "price": price, "kind": kind,
                                                "for_employee": chosen_employee(request, view),
                                                "view": view, "cant_buy": number_buy.why_not(vobiz, view),
                                                "notice": request.query_params.get("notice", "")[:200]})

    @app.get("/numbers/buy")
    async def number_buy_page(request: Request) -> Response:
        """Confirm: the number, what it costs now, who answers it, the balance."""
        session, context = await numbers_session(request)
        if session is None:
            return context
        e164 = (request.query_params.get("e164") or "").strip()
        view = await number_buy.standing(db, session)
        cant = number_buy.why_not(vobiz, view)
        if cant:
            return RedirectResponse("/numbers?" + urlencode({"notice": cant}), status_code=303)
        try:
            found, quote = await number_buy.prepare(vobiz, number_price(), e164)
        except number_buy.BuyRefused as exc:
            return RedirectResponse("/numbers?" + urlencode({"notice": str(exc)}), status_code=303)
        return render(request, "number_buy.html", {**context, "e164": e164, "region": quote.name or found.region,
                                                   "for_employee": chosen_employee(request, view),
                                                   "quote": quote, "view": view,
                                                   "short": max(0, quote.first_month - view["balance"])})

    @app.post("/numbers/buy")
    async def number_buy_post(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session, context = await numbers_session(request)
        if session is None:
            return context
        e164 = (fields.get("e164") or "").strip()
        try:
            order_id = await number_buy.place(db, vobiz, number_price(), session, e164, fields.get("employee", ""),
                                              client_ip(request))
        except number_buy.BuyRefused as exc:
            return RedirectResponse("/numbers?" + urlencode({"notice": str(exc)}), status_code=303)
        start_order(order_id, session.workspace_id)
        return RedirectResponse(f"/numbers/orders/{order_id}", status_code=303)

    @app.get("/numbers/orders/{order_id}")
    async def number_order_page(request: Request, order_id: str) -> Response:
        session, context = await numbers_session(request)
        if session is None:
            return context
        order = await number_buy.order_view(db, session, order_id)
        if order is None:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        return render(request, "number_order.html", {**context, "order": order})

    # ------------------------------------------------------------------ leads and conversations

    templates.env.filters["mask"] = leads.mask
    templates.env.filters["mask_short"] = leads.mask_short
    templates.env.filters["stopwatch"] = leads.stopwatch
    templates.env.filters["pretty"] = leads.pretty
    templates.env.filters["length"] = leads.length
    templates.env.filters["money"] = call_cost.rupees_text
    templates.env.filters["language"] = leads.language
    templates.env.filters["field_kind"] = leads.kind_of
    templates.env.filters["outcome"] = leads.outcome_label
    templates.env.globals["OUTCOMES"] = leads.OUTCOMES
    templates.env.globals["DIRECTIONS"] = leads.DIRECTIONS
    # The tabs of Calls out (Phase 10a): the ones switched on, in order.
    templates.env.globals["callout_tabs"] = tuple(
        tab for tab, on in ((("/calls-out/campaigns", "Campaigns"), settings.campaigns_on),
                            (("/calls-out", "Callbacks and reminders"), settings.calls_out_on)) if on)
    templates.env.filters["why_called"] = leads.why_called
    templates.env.globals["when"] = leads.when
    templates.env.globals["check_note"] = leads.check_note

    def paged(request: Request, rows: list, filters: dict, base: str, view: str = "") -> dict:
        """One page of a list (?page=, PAGE_SIZE rows), and the links to the others."""
        pages = max(1, -(-len(rows) // PAGE_SIZE))
        try:
            page = min(max(1, int(request.query_params.get("page", "1"))), pages)
        except ValueError:
            page = 1
        first = (page - 1) * PAGE_SIZE

        def page_url(n: int) -> str:
            params = {k: v for k, v in leads.filters_of(filters).items() if v}
            if view:
                params["view"] = view
            if n > 1:
                params["page"] = str(n)
            return base + ("?" + urlencode(params) if params else "")
        return {"rows": rows[first:first + PAGE_SIZE],
                "pager": {"page": page, "pages": pages, "total": len(rows), "first": first + 1 if rows else 0,
                          "last": min(first + PAGE_SIZE, len(rows)), "url": page_url,
                          "near": [n for n in range(1, pages + 1) if n in (1, pages) or abs(n - page) <= 1]}}

    def list_context(filters: dict, view: str) -> dict:
        """What the Leads and Conversations pages' filter bars need."""
        return {"filters": filters, "search": filters["q"], "outcome": filters["outcome"], "view": view,
                "is_filtered": leads.filtered(filters), "RANGES": leads.RANGES, "SORTS": leads.SORTS,
                "page_query": leads.page_query, "when": leads.when, "due": due_text}

    @app.post("/theme")
    async def theme_switch(request: Request) -> Response:
        """Light or dark, remembered in this browser; back to the page it was chosen on."""
        data = await form(request)
        if data is None:
            return Response("Something went wrong. Go back and try again.", status_code=400)
        came = urlsplit(request.headers.get("referer", ""))  # back to the page it was chosen on, on this site only
        back = (came.path or "/") + (f"?{came.query}" if came.query else "")
        if came.netloc != request.headers.get("host") or not back.startswith("/") or back.startswith("//") or "\\" in back:
            back = "/"
        response = RedirectResponse(back, status_code=303)
        # Not HttpOnly: the switch's script sets it too, so the page changes without a reload.
        response.set_cookie(THEME_COOKIE, data.get("theme") if data.get("theme") in THEMES else "light", max_age=400 * 86400,
                            path="/", secure=settings.cookie_secure, samesite="lax")
        return response

    @app.get("/leads")
    async def leads_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/leads")
        filters = leads.filters_of(request.query_params)
        view = "cards" if request.query_params.get("view") == "cards" else ""
        listing = await leads.lead_list(db, session, filters, tz=context["tz"])
        page = paged(request, listing["leads"], filters, "/leads", view)
        tz, fields = context["tz"], listing["all_fields"]
        board = await leads.board(db, session, tz, fields)
        rows = page["rows"]
        for row in rows:
            row["enquiry"] = leads.enquiry(row, fields)
            row["place"] = leads.place_of(row, fields)
            row["place_key"] = leads.place_key_of(row, fields)
            row["follow"] = leads.follow_up(row["callback_at"], tz) if not row["done"] else ("", "")
        # The panel beside the list: ?sel= a lead (the first on the page unless closed with sel=none).
        sel = request.query_params.get("sel", "")
        selected = None
        if view != "cards" and sel != "none" and (sel or rows):
            selected = await leads.lead_detail(db, session, sel or str(rows[0]["id"]), tz)
        if selected:
            selected["enquiry"] = leads.enquiry(selected, fields)
            selected["place"] = leads.place_of(selected, fields)
            selected["place_key"] = leads.place_key_of(selected, fields)
            selected["money"] = leads.money_of(selected, fields)
            selected["follow"] = leads.follow_up(selected["callback_at"], tz)
            selected["intent"] = leads.INTENT.get(selected["outcome"] or "")
            selected["callback_input"] = (selected["callback_at"].astimezone(tz).strftime("%Y-%m-%dT%H:%M")
                                          if selected["callback_at"] else "")
            shown = {"name", "callback_time"} | set(leads.place_keys(fields)) | set(leads.MANUAL_KEYS)
            selected["more"] = [{"label": f["label"], "value": selected["fields"][f["key"]]}
                                for f in fields if selected["fields"].get(f["key"]) and f["key"] not in shown
                                and leads.kind_of(f["key"]) not in ("money", "need")]
            if selected["fields"].get("note"):
                selected["more"].append({"label": "Note", "value": selected["fields"]["note"]})
        here = str(request.url.path) + (f"?{request.url.query}" if request.url.query else "")
        return render(request, "leads.html", {**context, **listing, **list_context(filters, view), **board,
                                               "leads": rows, "pager": page["pager"],
                                               "limited": len(listing["leads"]) >= leads.LIST_LIMIT,
                                               "list_query": leads.list_query("leads", filters),
                                               "selected": selected, "sel": sel, "here": here,
                                               "STAGES": leads.STAGES, "INTENT": leads.INTENT,
                                               "OUTCOME_ICONS": leads.OUTCOME_ICONS,
                                               "EDITABLE_OUTCOMES": [k for k in leads.EDITABLE_OUTCOMES
                                                                     if k not in leads.NOT_LEADS],
                                               "NOT_LEADS": leads.NOT_LEADS,
                                               "add_error": request.query_params.get("add_error", "")[:200],
                                               "notice": {"added": "Lead added.", "done": "Marked done.",
                                                          "reopened": "Marked not done.",
                                                          "moved": "Follow-up moved."}.get(
                                                   request.query_params.get("saved", ""), "")})

    def leads_back(fields: dict, saved: str = "") -> str:
        """Back to the Leads page (or the call's page, or the Calendar) the form was sent from, never off the site,
        with ?saved= for its notice."""
        back = fields.get("back", "")
        parts = urlsplit(back)
        on_call = re.fullmatch(r"/conversations/[0-9a-f-]{36}", parts.path) is not None  # a call's page
        if (parts.path not in ("/leads", "/calendar") and not on_call) or parts.netloc or parts.scheme or "\\" in back:
            parts = urlsplit("/leads")
        query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("saved", "add_error")]
        if saved:
            query.append(("saved", saved))
        return parts.path + ("?" + urlencode(query) if query else "")

    @app.post("/leads/new")
    async def lead_add(request: Request) -> Response:
        """Add lead: someone the team heard from another way. No call, so no AI ever dials it."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/leads")
        error, lead_id = await leads.add_lead(db, session, fields, context["tz"], client_ip(request))
        if error:
            return RedirectResponse(f"/leads?{urlencode({'add_error': error})}#add-lead", status_code=303)
        return RedirectResponse(f"/leads?{urlencode({'sel': lead_id, 'saved': 'added'})}", status_code=303)

    @app.post("/leads/done")
    async def leads_done(request: Request) -> Response:
        """The list's ticked rows, marked done at once."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        n = await leads.done_many(db, session, fields.get("ids", "").split(","), client_ip(request))
        if n is None:
            return Response("You can't change these leads.\n", status_code=403, media_type="text/plain")
        return RedirectResponse(leads_back(fields, "done"), status_code=303)

    @app.post("/leads/{lead_id}/done")
    async def lead_done(request: Request, lead_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        done = fields.get("done") == "1"
        if not await leads.set_done_by_id(db, session, lead_id, done, client_ip(request)):
            return Response("You can't change this lead.\n", status_code=403, media_type="text/plain")
        return RedirectResponse(leads_back(fields, "done" if done else "reopened"), status_code=303)

    @app.post("/leads/{lead_id}/callback")
    async def lead_callback(request: Request, lead_id: str) -> Response:
        """The panel's Reschedule: the lead's follow-up moves to the date and time picked."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        tz = (await shell(request, session, "/leads"))["tz"]
        at, _ = leads.callback_from(fields.get("at", ""), tz)
        if at is None:
            return Response("Pick a date and a time.\n", status_code=400, media_type="text/plain")
        if not await leads.move_callback_by_id(db, session, lead_id, at, client_ip(request)):
            return Response("You can't change this lead.\n", status_code=403, media_type="text/plain")
        return RedirectResponse(leads_back(fields, "moved"), status_code=303)

    CSV_HEADERS = {"Cache-Control": "no-store"}

    async def full_export_gate(request: Request):
        """What a download with customers' full phone numbers must clear (21 Dec 2026): a signed-in owner
        (nobody else, whatever they send), the page's CSRF token and own origin, and the tick that they
        understand. Returns (session, None) to go on, or (None, the Response to send instead)."""
        session = await app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        fields = await form(request)
        if fields is None:
            return None, forbidden()
        if not session.can("owner"):
            return None, Response("Only the workspace's owner can download full phone numbers.\n", status_code=403,
                                  media_type="text/plain")
        if fields.get("confirm") != "1":
            return None, Response("Tick the box to confirm you want full phone numbers.\n", status_code=400,
                                  media_type="text/plain")
        return session, None

    @app.get("/leads.csv")
    async def leads_csv(request: Request) -> Response:
        """The leads as a spreadsheet. Phone numbers are masked, for everyone, whatever the address says:
        full numbers are /leads-full.csv's (the owner's confirmed, logged request)."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/leads")
        listing = await leads.lead_list(db, session, leads.filters_of(request.query_params), tz=context["tz"],
                                        limit=10_000)
        day = datetime.now(context["tz"])
        return Response(leads.csv_text(listing, context["tz"]), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="leads-{day:%Y-%m-%d}.csv"', **CSV_HEADERS})

    @app.post("/leads-full.csv")
    async def leads_full_csv(request: Request) -> Response:
        session, refused = await full_export_gate(request)
        if refused is not None:
            return refused
        context = await shell(request, session, "/leads")
        listing = await leads.lead_list(db, session, leads.filters_of(request.query_params), tz=context["tz"],
                                        limit=10_000)
        await activity.record_full_export(db, session, "leads.exported_full", "Leads", len(listing["leads"]), client_ip(request))
        day = datetime.now(context["tz"])
        return Response(leads.csv_text(listing, context["tz"], True), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="leads-{day:%Y-%m-%d}-full-numbers.csv"', **CSV_HEADERS})

    @app.get("/calendar")
    async def calendar_page(request: Request) -> Response:
        """The month (?m=2026-12; this month by default), or with ?from= the week of that date;
        either counted and shaded by ?show= (schedule.SHOWS: leads, backs, overdue; all by default)
        and narrowed to one AI employee by ?employee=. Beside it the day ?sel= (today, or the first
        day shown), and under it the call-backs that need someone; over it four cards."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/calendar")
        tz = context["tz"]
        today = datetime.now(tz).date()
        params = request.query_params
        show = schedule.parse_show(params.get("show", ""))
        employee = schedule.parse_employee(params.get("employee", ""))
        if "from" in params:
            start = schedule.parse_start(params.get("from", ""), today)
            days = (start, start + timedelta(days=schedule.DAYS))
        else:
            start = schedule.parse_month(params.get("m", ""), today)
            days = (start, schedule._month_add(start, 1))
        sel = schedule.parse_day(params.get("sel", ""), today)
        if not days[0] <= sel < days[1]:
            sel = today if days[0] <= today < days[1] else days[0]
        if "from" in params:
            view = await schedule.week(db, session, tz, start, show=show, employee=employee)
        else:
            view = await schedule.month(db, session, tz, start, show=show, employee=employee, sel=sel)
        async with db.workspace(session.workspace_id, session.user_id) as q:
            hired = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND hire_step = 'done'"
                                " ORDER BY created_at")
        return render(request, "calendar.html", {
            **context, **view, "cell_chips": schedule.CELL_CHIPS, "SHOWS": schedule.SHOWS,
            "employee": employee, "employees": hired, "sel": sel,
            "cb_error": params.get("cb_error", "")[:200], "SCHEDULE_KINDS": leads.SCHEDULE_KINDS,
            "cb_default": schedule.callback_default(sel, tz),
            "notice": {"added": "Callback scheduled.", "moved": "They already had an open lead, so its callback was moved.",
                       "done": "Marked done.", "reopened": "Marked not done."}.get(params.get("saved", ""), ""),
            "agenda": await schedule.day_agenda(db, session, tz, sel, employee),
            "attention": await schedule.attention(db, session, tz, employee),
            "cards": await schedule.calendar_cards(db, session, tz, employee),
            "show_url": lambda path="/calendar", show=show, week=None, **more: schedule.show_url(
                path, show, week, **{"employee": employee, **more}),
            "google": await gcal.connection(db, session) if settings.google_enabled else None,
            "google_on": settings.google_enabled})

    @app.post("/calendar/callback")
    async def calendar_schedule(request: Request) -> Response:
        """The Calendar's Schedule callback form: back to the month of the day it was set for, that
        day chosen, with a notice; or back where it was sent from with the form open and why not."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        tz = (await shell(request, session, "/calendar"))["tz"]
        error, _, how = await leads.schedule_callback(db, session, fields, tz, client_ip(request))
        back = urlsplit(fields.get("back", ""))
        keep = [(k, v) for k, v in parse_qsl(back.query) if k in ("employee", "show", "from", "m", "sel")]
        if back.path != "/calendar" or back.netloc or back.scheme:
            keep = []
        if error:
            return RedirectResponse("/calendar?" + urlencode(keep + [("cb_error", error)]) + "#schedule-callback",
                                    status_code=303)
        day = fields.get("callback_date", "")
        keep = [(k, v) for k, v in keep if k in ("employee", "show")]
        return RedirectResponse("/calendar?" + urlencode(keep + [("m", day[:7]), ("sel", day), ("saved", how)]),
                                status_code=303)

    def calendar_day_state(request: Request, tz: ZoneInfo) -> dict:
        """A Calendar day's place from its query: the day, the tab, the hour, the call-backs'
        status and the calls' filters, each checked."""
        params = request.query_params
        filters = leads.filters_of(params)
        return {"d": schedule.parse_day(params.get("d", ""), datetime.now(tz).date()).isoformat(),
                "tab": "backs" if params.get("tab") == "backs" else "calls",
                "hour": schedule.parse_hour(params.get("hour", "")),
                "show": params.get("show", "all") if params.get("show") in dict(schedule.STATUSES) else "all",
                **{k: filters[k] for k in schedule.DAY_FILTERS}}

    @app.get("/calendar/day")
    async def calendar_day_page(request: Request) -> Response:
        """One day's log (?d=): its calls (filtered as on Conversations) or its call-backs
        (?tab=backs, by status ?show=), one hour of it (?hour=), a page at a time (?before=, ?p=)."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/calendar")
        state = calendar_day_state(request, context["tz"])
        page = request.query_params.get("p", "1")
        found = await schedule.day(
            db, session, context["tz"], date.fromisoformat(state["d"]), tab=state["tab"], show=state["show"],
            hour=state["hour"], filters={k: state[k] for k in schedule.DAY_FILTERS},
            cursor=request.query_params.get("before", ""), page=int(page) if page.isdigit() else 1)
        async with db.workspace(session.workspace_id, session.user_id) as q:
            hired = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND hire_step = 'done'"
                                " ORDER BY created_at")
        return render(request, "calendar_day.html", {
            **context, **found, "state": state, "employees": hired,
            "day_url": lambda path="/calendar/day", **changes: schedule.day_url(state, path, **changes),
            "is_filtered": any(state[k] for k in schedule.DAY_FILTERS),
            "list_query": leads.list_query("calendar", {k: state[k] for k in schedule.DAY_FILTERS}, state["d"])})

    @app.get("/calendar/day.csv")
    async def calendar_day_csv(request: Request) -> Response:
        """A day's calls, with the page's filters and hour, as a spreadsheet: every one, not a page."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/calendar")
        tz = context["tz"]
        state = calendar_day_state(request, tz)
        on = date.fromisoformat(state["d"])
        first = datetime.combine(on, datetime.min.time(), tz)
        span = ((first.replace(hour=state["hour"]), first.replace(hour=state["hour"]) + timedelta(hours=1))
                if state["hour"] is not None else (first, first + timedelta(days=1)))
        calls = await leads.calls_list(db, session, {k: state[k] for k in schedule.DAY_FILTERS}, between=span,
                                       limit=100_000)
        return Response(leads.calls_csv_text(calls, tz), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="calls-{on:%Y-%m-%d}.csv"', **CSV_HEADERS})

    @app.post("/calendar/day-full.csv")
    async def calendar_day_full_csv(request: Request) -> Response:
        """The same day's calls with full phone numbers: the owner's confirmed, logged request (the page's
        filters travel in the address, as they do for the masked file)."""
        session, refused = await full_export_gate(request)
        if refused is not None:
            return refused
        context = await shell(request, session, "/calendar")
        tz = context["tz"]
        state = calendar_day_state(request, tz)
        on = date.fromisoformat(state["d"])
        first = datetime.combine(on, datetime.min.time(), tz)
        span = ((first.replace(hour=state["hour"]), first.replace(hour=state["hour"]) + timedelta(hours=1))
                if state["hour"] is not None else (first, first + timedelta(days=1)))
        calls = await leads.calls_list(db, session, {k: state[k] for k in schedule.DAY_FILTERS}, between=span,
                                       limit=100_000)
        await activity.record_full_export(db, session, "calendar.exported_full", f"Calls on {on:%-d %b %Y}", len(calls), client_ip(request))
        return Response(leads.calls_csv_text(calls, tz, True), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="calls-{on:%Y-%m-%d}-full-numbers.csv"', **CSV_HEADERS})

    @app.get("/calendar/overdue")
    async def calendar_overdue_page(request: Request) -> Response:
        """Every overdue call-back, by day: where the overdue strip's "and N more" leads."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/calendar")
        return render(request, "calendar_day.html", {**context, **await schedule.overdue_all(db, session, context["tz"])})

    # ------------------------------------------------------------------ calls out (Phase 9b, CALLS_OUT)

    @app.post(dialer.HANGUP_PATH + "/{outbound_id}/{given}")
    async def outbound_hangup_page(outbound_id: str, given: str, request: Request) -> Response:
        """Vobiz says a callback we placed has ended (Phase 9c, dashboard/dialer.py). The path carries an
        HMAC of the queue id; anything else is a 404. Answered quickly: Vobiz waits 3 s at most."""
        try:
            oid = str(uuid.UUID(outbound_id))
        except ValueError:
            return Response(status_code=404)
        if not dialer.token_ok(settings.secret, oid, given):
            log.warning("outbound: REJECTED a hang-up callback for %s with a wrong token", oid[:8])
            return Response(status_code=404)
        # 29 Dec 2026: the hang-up cause tells busy, no answer and a number that doesn't exist apart (only the
        # cause fields are read and logged, never the numbers)
        try:
            said = {k: v[:80] for k, v in parse_qsl((await request.body()).decode("utf-8", "replace")[:20000])
                    if "hangupcause" in k.lower().replace("_", "")}
        except Exception:  # noqa: BLE001 - not a form: as before, a no answer
            said = {}
        outcome, cause = pipeline_outcomes.hangup_status(said)
        why = {"busy": "Busy", "invalid_number": "Invalid number", "failed": "Call failed"}.get(outcome, "No answer")
        status, ws = await dialer.hung_up_why(db, oid, why, cause, outcome == "invalid_number")
        log.info("outbound %s: Vobiz says the call ended (%s); %s", oid[:8], cause or "no cause given",
                 f"not answered ({why}), now {status}" if status else "answered or already closed: nothing to do")
        if status and ws:
            try:
                await pipeline_outcomes.record_try(db, ws, oid, outcome, cause=cause, why=why)
            except Exception as exc:  # noqa: BLE001 - the outcome is a record; Vobiz gets its answer
                log.warning("outbound %s: outcome not written: %s", oid[:8], type(exc).__name__)
        return Response("ok\n", media_type="text/plain")

    CALLS_OUT_DONE = {"on": "AI callbacks are on.", "off": "AI callbacks are off. Calls waiting stay in the queue, paused.",
                      "reminders-on": "Reminder calls are on.",
                      "reminders-off": "Reminder calls are off. Reminders waiting stay in the queue, paused.",
                      "hours": "Hours saved.", "cancelled": "Taken off the queue.",
                      "blocked": "Number put on the do-not-call list.", "unblocked": "Number taken off the list."}

    async def calls_out_page_of(request: Request, session: auth.Session, extra: dict | None = None,
                                status: int = 200) -> Response:
        context = await shell(request, session, "/calls-out")
        found = await calls_out.overview(db, session, context["tz"])
        return render(request, "calls_out.html", {
            **context, **found, "done": CALLS_OUT_DONE.get(request.query_params.get("done", ""), ""),
            "DAY_NAMES": calls_out.DAY_NAMES, "GAPS": calls_out.GAPS, "ATTEMPTS": calls_out.ATTEMPTS,
            "earliest": calls_out.EARLIEST, "latest": calls_out.LATEST, "clock": calls_out.clock,
            "outbound_mode": settings.outbound,
            **(extra or {})}, status)

    async def calls_out_post(request: Request):
        """(session, form) for a Calls out form, or the Response to send instead."""
        if not settings.calls_out_on:
            return None, Response(status_code=404)
        fields = await form(request)
        if fields is None:
            return None, forbidden()
        session = await app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        if not calls_out.can_edit(session):
            return None, refused("Only the workspace's owner or a manager can change calls out.")
        return session, fields

    @app.get("/calls-out")
    async def calls_out_page(request: Request) -> Response:
        if not settings.calls_out_on:
            if settings.campaigns_on:
                return RedirectResponse("/calls-out/campaigns", status_code=303)
            return Response(status_code=404)
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await calls_out_page_of(request, session)

    @app.post("/calls-out/switch")
    async def calls_out_switch(request: Request) -> Response:
        session, fields = await calls_out_post(request)
        if session is None:
            return fields
        on = fields.get("on") == "1"
        kind = fields.get("kind") or "callbacks"
        if not await calls_out.switch(db, session, on, client_ip(request), kind=kind):
            return Response("Not allowed", status_code=403)
        done = ("on" if on else "off") if kind == "callbacks" else ("reminders-on" if on else "reminders-off")
        return RedirectResponse(f"/calls-out?done={done}", status_code=303)

    @app.post("/calls-out/hours")
    async def calls_out_hours(request: Request) -> Response:
        # Saved from the callbacks tab or, with back=campaigns, from the Campaigns tab (which shows the
        # card while callbacks are off too).
        if not (settings.calls_out_on or settings.campaigns_on):
            return Response(status_code=404)
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        to_campaigns = fields.get("back") == "campaigns" and settings.campaigns_on
        if not to_campaigns and not settings.calls_out_on:
            return Response(status_code=404)
        if not calls_out.can_edit(session):
            return refused("Only the workspace's owner or a manager can change calls out.")
        error = await calls_out.save_hours(db, session, fields, client_ip(request))
        if error:
            if to_campaigns:
                return await campaigns_page_of(request, session, {"hours_error": error}, 400)
            return await calls_out_page_of(request, session, {"hours_error": error}, 400)
        if to_campaigns:
            return RedirectResponse("/calls-out/campaigns?done=hours#hours", status_code=303)
        return RedirectResponse("/calls-out?done=hours#hours", status_code=303)

    @app.post("/calls-out/{call_id}/cancel")
    async def calls_out_cancel(call_id: str, request: Request) -> Response:
        session, fields = await calls_out_post(request)
        if session is None:
            return fields
        if not await calls_out.cancel(db, session, call_id, client_ip(request)):
            return refused("That call isn't waiting any more.")
        return RedirectResponse("/calls-out?done=cancelled", status_code=303)

    @app.post("/calls-out/block")
    async def calls_out_block(request: Request) -> Response:
        session, fields = await calls_out_post(request)
        if session is None:
            return fields
        error = await calls_out.block(db, session, fields.get("number", ""), client_ip(request))
        if error:
            return await calls_out_page_of(request, session, {"block_error": error,
                                                              "block_input": fields.get("number", "")[:30]}, 400)
        return RedirectResponse("/calls-out?done=blocked#do-not-call", status_code=303)

    @app.post("/calls-out/unblock")
    async def calls_out_unblock(request: Request) -> Response:
        session, fields = await calls_out_post(request)
        if session is None:
            return fields
        await calls_out.unblock(db, session, fields.get("number", ""), client_ip(request))
        return RedirectResponse("/calls-out?done=unblocked#do-not-call", status_code=303)

    # ------------------------------------------------------------------ campaigns (Phase 10a, CAMPAIGNS)

    CAMPAIGN_DONE = {"uploaded": "List uploaded and checked.", "hours": "Calling hours saved.", "columns": "Columns changed; the list was checked again.",
                     "deleted": "Campaign deleted, with its list.", "script": "Script saved.",
                     "edited": "Campaign changed.",
                     "paused": "Calls paused. Nobody is called until you resume.",
                     "resumed": "Calls resumed.", "stopped": "Campaign stopped. The calls still waiting were cancelled.",
                     "reset": "Script back to the starting one for this kind of campaign.",
                     "drafted": "Script drafted with AI and saved. Read it through, change what you like, and save.",
                     "drafted_checked": "Script drafted with AI and saved. Lines with a number that isn't in your "
                                        "facts were left out. Read it through and save.",
                     "cleared": "List removed. Upload another."}
    # Which step a refused form is shown again on (19 Dec 2026 designs: one page per step).
    CAMPAIGN_ERROR_STEP = {"upload_error": "upload", "columns_error": "columns", "script_error": "script",
                           "edit_error": "setup", "start_error": "review", "test_error": "practice"}

    async def campaign_session(request: Request):
        """(session, None) for a Campaigns page, or (None, the Response to send instead)."""
        if not settings.campaigns_on:
            return None, Response(status_code=404)
        session = await app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        return session, None

    async def campaigns_page_of(request: Request, session: auth.Session, extra: dict | None = None,
                                status: int = 200) -> Response:
        context = await shell(request, session, "/calls-out")
        found = await campaigns.listing(db, session)
        async with db.workspace(session.workspace_id, session.user_id) as q:
            tests_on = await campaign_tests.enabled(q)
        return render(request, "campaigns.html", {
            **context, **await calls_out.hours(db, session), **found, "tests_on": tests_on,
            "DAY_NAMES": calls_out.DAY_NAMES, "GAPS": calls_out.GAPS, "ATTEMPTS": calls_out.ATTEMPTS,
            "earliest": calls_out.EARLIEST, "latest": calls_out.LATEST, "clock": calls_out.clock, "KINDS": campaigns.KINDS, "PROMOTIONAL": campaigns.PROMOTIONAL,
            "SOURCES": campaigns.SOURCES, "MAX_CONTACTS": campaigns.MAX_CONTACTS, "outbound_mode": settings.outbound,
            "done": CAMPAIGN_DONE.get(request.query_params.get("done", ""), ""), "draft": {},
            **(extra or {})}, status)

    async def campaign_page_of(request: Request, session: auth.Session, campaign_id: str, extra: dict | None = None,
                               status: int = 200) -> Response:
        context = await shell(request, session, "/calls-out")
        found = await campaigns.page(db, session, campaign_id, datetime.now(context["tz"]).date(), settings.credits_on,
                                     context["tz"], leads.OUTCOMES)
        if found is None:
            return Response("No such campaign.\n", status_code=404, media_type="text/plain")
        extra = extra or {}
        # A draft is shown one step at a time; a started campaign as its progress, then its results.
        step = next((CAMPAIGN_ERROR_STEP[k] for k in CAMPAIGN_ERROR_STEP if k in extra), "") \
            or request.query_params.get("step", "")
        c = found["campaign"]
        if c["status"] != "draft" and step != "script":
            step = ""
        elif c["status"] == "draft" and (step not in campaigns.STEPS
                                         or (step in campaigns.NEEDS_LIST and not c["file_name"])):
            step = campaigns.first_step(c, found["script"]["script"].saved)
        tab = request.query_params.get("tab", "all")
        tab = campaigns.TAB_ALIASES.get(tab, tab)
        tab = tab if tab in campaigns.RESULT_TABS else "all"
        search = request.query_params.get("q", "")[:60]
        shown = campaigns.results_shown(found["results"], tab, search) if found["results"] else []
        employee = found["script"]["employee"]
        tests = await campaign_tests.view(db, session, found["campaign"]["id"]) if campaigns.can_edit(session) else None
        practice = {"tests": tests, "editable": campaigns.can_edit(session),
                    "test_calls_on": settings.test_calls_on and recorder.mode != "off" and employee is not None,
                    "test_call_socket": settings.test_call_socket or test_calls.PATH,
                    "practised": await test_calls.of_campaign(db, session, found["campaign"]["id"])
                    if employee is not None else []}
        steps = campaigns.step_states(c, found["script"]["script"].saved, bool(practice["practised"]))
        return render(request, "campaign.html", {
            **context, **found, **practice, "step": step, "STEPS": campaigns.STEPS, "STAGES": campaigns.STAGES, "steps_done": steps,
            "NEEDS_LIST": campaigns.NEEDS_LIST, "tab": tab, "RESULT_TABS": campaigns.RESULT_TABS, "CATEGORIES": campaigns.CATEGORIES, "search": search,
            "shown_rows": shown, "PROMOTIONAL": campaigns.PROMOTIONAL,
            "ROLES": campaigns.ROLES, "ROLE_LABELS": campaigns.ROLE_LABELS,
            "KINDS": campaigns.KINDS, "SOURCES": campaigns.SOURCES, "SCRIPT_VARIABLES": campaign_scripts.VARIABLES,
            "can_export_full": campaigns.can_export_full(session),
            "MAX_CONTACTS": campaigns.MAX_CONTACTS, "CONSENT_DAYS": campaigns.CONSENT_DAYS,
            "outbound_mode": settings.outbound, "when": leads.when, "OUTCOMES": leads.OUTCOMES,
            "campaign_calls_on": settings.campaign_calls_on,
            "started": request.query_params.get("started", ""),
            "tested": request.query_params.get("tested", ""),
            "open_edit": request.query_params.get("edit") == "1",  # the head's "Change name or type" opens the form
            "done": CAMPAIGN_DONE.get(request.query_params.get("done", ""), ""), **extra}, status)

    async def campaign_new_of(request: Request, session: auth.Session, extra: dict | None = None,
                              status: int = 200) -> Response:
        """Step 1 of a new campaign (19 Dec 2026 designs): what it is for, who calls, whose list."""
        context = await shell(request, session, "/calls-out")
        found = await campaigns.listing(db, session)
        return render(request, "campaign_new.html", {
            **context, "employees": found["employees"], "can_edit": found["can_edit"], "KINDS": campaigns.KINDS,
            "PROMOTIONAL": campaigns.PROMOTIONAL, "SOURCES": campaigns.SOURCES, "STEPS": campaigns.STEPS,
            "STAGES": campaigns.STAGES, "campaign_calls_on": settings.campaign_calls_on, "draft": {}, **(extra or {})}, status)

    @app.get("/calls-out/campaigns")
    async def campaigns_page(request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        return await campaigns_page_of(request, session)

    @app.post("/calls-out/campaigns")
    async def campaigns_create(request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        cid, error = await campaigns.create(db, session, fields, client_ip(request))
        if cid is None:
            return await campaign_new_of(request, session, {"create_error": error, "draft": {
                k: fields.get(k, "")[:100] for k in ("name", "kind", "employee_id", "list_source", "declare")}},
                403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{cid}?step=upload", status_code=303)

    @app.get("/calls-out/campaigns/new")
    async def campaign_new(request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        return await campaign_new_of(request, session)

    @app.get("/calls-out/campaigns/{campaign_id}/export.csv")
    async def campaign_export(campaign_id: str, request: Request) -> Response:
        """The Results page's report (19 Dec 2026 designs): everyone on the list and how their call went."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        context = await shell(request, session, "/calls-out")
        found = await campaigns.page(db, session, campaign_id, datetime.now(context["tz"]).date(), False,
                                     context["tz"], leads.OUTCOMES)
        if found is None or found["results"] is None:
            return Response("No such campaign, or it hasn't started.\n", status_code=404, media_type="text/plain")
        c = found["campaign"]
        # Always masked, whoever asks and whatever the address says (21 Dec 2026): full numbers have
        # their own request below.
        body = campaigns.export_csv(c, found["results"], found["script"]["script"].questions, context["tz"], False)
        slug = "".join(ch if ch.isalnum() else "-" for ch in c["name"].lower()).strip("-")[:40] or "campaign"
        return Response(body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{slug}-results.csv"',
                                 "Cache-Control": "no-store"})

    @app.post("/calls-out/campaigns/{campaign_id}/export-full.csv")
    async def campaign_export_full(campaign_id: str, request: Request) -> Response:
        """The report with customers' full phone numbers (21 Dec 2026): for the owner only, only when
        they ask for it and tick that they understand, never cached, and written to the Activity log
        before it is handed over. Everyone else, and a request without the tick, gets nothing."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        if not campaigns.can_export_full(session):
            return Response("Only the workspace's owner can download full phone numbers.\n", status_code=403, media_type="text/plain")
        if fields.get("confirm") != "1":
            return Response("Tick the box to confirm you want full phone numbers.\n", status_code=400, media_type="text/plain")
        context = await shell(request, session, "/calls-out")
        found = await campaigns.page(db, session, campaign_id, datetime.now(context["tz"]).date(), False,
                                     context["tz"], leads.OUTCOMES)
        if found is None or found["results"] is None:
            return Response("No such campaign, or it hasn't started.\n", status_code=404, media_type="text/plain")
        c = found["campaign"]
        await campaigns.log_full_export(db, session, c["name"], len(found["results"]["rows"]), client_ip(request))
        body = campaigns.export_csv(c, found["results"], found["script"]["script"].questions, context["tz"], True)
        slug = "".join(ch if ch.isalnum() else "-" for ch in c["name"].lower()).strip("-")[:40] or "campaign"
        return Response(body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{slug}-full-numbers.csv"',
                                 "Cache-Control": "no-store"})

    @app.post("/calls-out/campaigns/{campaign_id}/list/clear")
    async def campaign_list_clear(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        error = await campaigns.clear_list(db, session, campaign_id, client_ip(request))
        if error:
            return await campaign_page_of(request, session, campaign_id, {"upload_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=upload&done=cleared", status_code=303)

    @app.get("/calls-out/campaigns/{campaign_id}")
    async def campaign_page(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        return await campaign_page_of(request, session, campaign_id)

    @app.get("/calls-out/campaigns/{campaign_id}/contacts/{contact_id}")
    async def campaign_contact(campaign_id: str, contact_id: str, request: Request) -> Response:
        """One person on a campaign's list (21 Dec 2026): their profile, every call made to them and
        the call chosen (?call=), with its recording, transcript, summary and answers. ?tab= and ?q=
        are the results' tab and search it was opened from: Previous and Next follow that list."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        context = await shell(request, session, "/calls-out")
        found = await campaigns.contact_of(db, session, campaign_id, contact_id, context["tz"], leads.OUTCOMES,
                                           request.query_params.get("tab", "all"), request.query_params.get("q", "")[:60])
        if found is None:
            return Response("No such contact in this campaign.\n", status_code=404, media_type="text/plain")
        recorded = [a for a in found["attempts"] if a["recorded"]]
        wanted = request.query_params.get("call", "")
        chosen = next((a for a in recorded if a["call_id"] == wanted), None) \
            or next((a for a in reversed(recorded) if a["call_id"] == str(found["row"]["result_call_id"] or "")), None) \
            or (recorded[-1] if recorded else None)
        convo, playable, wave, picked = None, False, [], []
        if chosen is not None:
            convo = await leads.conversation(db, session, chosen["call_id"])
        if convo is not None:
            recordings_dir = await asyncio.to_thread(fetched.root_for, convo["call"]["recording_path"])
            files = recording.files(recordings_dir, convo["call"]["recording_path"])
            playable = bool(files and all(p.exists() for p in files))
            starts = leads.play_starts(convo["turns"], *recording.agent_spans(recordings_dir, convo["call"]["recording_path"]))
            for turn, start in zip(convo["turns"], starts):
                turn["start_s"] = start
            picked = leads.highlight(convo["turns"], convo["lead"], convo["fields"])
            wave = leads.wave(str(convo["call"]["id"]), 120)
        answers = []
        if convo is not None and convo["lead"]:
            held = convo["lead"]["fields"] or {}
            labelled = {f["key"] for f in convo["fields"]}
            answers = [{"label": f["label"], "value": str(held[f["key"]]), "campaign": f["key"].startswith("campaign_q")}
                       for f in convo["fields"] if held.get(f["key"]) not in (None, "")]
            # An answer to a question the script no longer has: still the person's words, so still shown.
            answers += [{"label": "Question " + key.removeprefix("campaign_q"), "value": str(value), "campaign": True}
                        for key, value in held.items() if key.startswith("campaign_q") and key not in labelled and value not in (None, "")]
            answers.sort(key=lambda a: not a["campaign"])
        return render(request, "campaign_contact.html", {
            **context, **found, "chosen": chosen, "convo": convo, "playable": playable, "wave": wave, "picked": picked,
            "answers": answers, "can_edit": campaigns.can_edit(session), "kinds": leads.KINDS, "when": leads.when,
            "ATTEMPT_TONES": campaigns.ATTEMPT_TONES, "OUTCOMES": leads.OUTCOMES, "CATEGORIES": campaigns.CATEGORIES})

    @app.post("/calls-out/campaigns/{campaign_id}/upload")
    async def campaign_upload(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        got = await upload(request)
        if got is None:
            return refused("That upload was refused: the file may be over 2 MB, or the form expired. Go back, reload "
                           "the page and try again.", 400)
        _, filename, data = got
        error = await campaigns.upload(db, session, campaign_id, filename, data, client_ip(request))
        if error:
            return await campaign_page_of(request, session, campaign_id, {"upload_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=upload&done=uploaded", status_code=303)

    @app.post("/calls-out/campaigns/{campaign_id}/columns")
    async def campaign_columns(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        error = await campaigns.set_columns(db, session, campaign_id, fields, client_ip(request))
        if error:
            return await campaign_page_of(request, session, campaign_id, {"columns_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=eligibility&done=columns", status_code=303)

    @app.post("/calls-out/campaigns/{campaign_id}/script")
    async def campaign_script(campaign_id: str, request: Request) -> Response:
        """The Script card: save it, go back to the starting one, or draft it with AI (Phase 10b)."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        action, done, ip = fields.get("action", "save"), "script", client_ip(request)
        try:
            if action == "reset":
                error, done = await campaign_scripts.reset(db, session, campaign_id, ip), "reset"
            elif action == "draft":
                error, dropped = await campaign_scripts.draft(db, session, campaign_id, fields, assistant,
                                                              meter(session), ip)
                done = "drafted_checked" if dropped else "drafted"
            else:
                error = await campaign_scripts.save(db, session, campaign_id, fields, ip)
        except (NotAvailable, LimitReached) as exc:
            error = str(exc)
        if error:
            # What was typed stays on the page, with why it wasn't saved.
            return await campaign_page_of(request, session, campaign_id, {"script_error": error,
                                                                         "typed": {k: fields.get(k, "") for k in fields.keys()}},
                                          403 if not campaigns.can_edit(session) else 400)
        if action == "continue":
            return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=practice", status_code=303)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=script&done={done}#script", status_code=303)

    @app.post("/calls-out/campaigns/{campaign_id}/practice")
    async def campaign_practice(campaign_id: str, request: Request) -> Response:
        """The Script card's "Practise a call": JSON with the one-use token, as an employee's test call."""
        if not settings.campaigns_on or not settings.test_calls_on:
            return JSONResponse({"error": "Practice calls are off."}, status_code=404)
        fields = await form(request)
        if fields is None:
            return JSONResponse({"error": "This page is out of date. Reload it and try again."}, status_code=403)
        session = await app_session(request)
        if session is None:
            return JSONResponse({"error": "Sign in again."}, status_code=401)
        try:
            started = await campaign_scripts.practice(db, session, campaign_id, recorder=recorder,
                                                      meter=meter(session))
        except employees.Refused as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        log.info("practice call %s started for campaign %s (at most %d s)", started.id[:8], campaign_id[:8],
                 started.max_seconds)
        return JSONResponse({"id": started.id, "token": started.token, "seconds": started.max_seconds,
                             "socket": settings.test_call_socket or test_calls.PATH})

    @app.post("/calls-out/campaigns/{campaign_id}/edit")
    async def campaign_edit(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        error = await campaigns.update(db, session, campaign_id, fields, client_ip(request))
        if error:
            return await campaign_page_of(request, session, campaign_id, {"edit_error": error, "edit_typed": fields},
                                          403 if not campaigns.can_edit(session) else 400)
        then = "upload" if fields.get("next") == "upload" else "setup"
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step={then}&done=edited", status_code=303)

    @app.post("/calls-out/campaigns/{campaign_id}/start")
    async def campaign_start(campaign_id: str, request: Request) -> Response:
        """Phase 10c: the campaign's calls go in the queue (CAMPAIGN_CALLS)."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        tz = (await shell(request, session, "/calls-out"))["tz"]
        error, queued = await campaigns.start(db, session, campaign_id, datetime.now(tz), tz, client_ip(request),
                                              settings.campaign_calls_on, settings.credits_on,
                                              reviewed=fields.get("reviewed") == "1")
        if error:
            return await campaign_page_of(request, session, campaign_id, {"start_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?started={queued}#calls", status_code=303)

    async def campaign_state(campaign_id: str, verb: str, request: Request) -> Response:
        """Pause, resume or stop a started campaign's calls."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        error = await campaigns.set_state(db, session, campaign_id, verb, client_ip(request), settings.campaign_calls_on,
                                          settings.credits_on, reviewed=fields.get("reviewed") == "1")
        if error:
            return await campaign_page_of(request, session, campaign_id, {"start_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        done = {"pause": "paused", "resume": "resumed", "stop": "stopped"}[verb]
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?done={done}#calls", status_code=303)

    def campaign_state_route(verb: str):
        async def route(campaign_id: str, request: Request) -> Response:
            return await campaign_state(campaign_id, verb, request)
        return route

    for _verb in campaigns.STATE_VERBS:
        app.post(f"/calls-out/campaigns/{{campaign_id}}/{_verb}")(campaign_state_route(_verb))

    @app.post("/calls-out/campaigns/{campaign_id}/test")
    async def campaign_test(campaign_id: str, request: Request) -> Response:
        """Real test calls to the first few people on the list (workspaces switched on only)."""
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        tz = (await shell(request, session, "/calls-out"))["tz"]
        error, n = await campaign_tests.start(db, session, campaign_id, campaign_test_placer, datetime.now(tz), tz,
                                              client_ip(request))
        if error:
            return await campaign_page_of(request, session, campaign_id, {"test_error": error},
                                          403 if not campaigns.can_edit(session) else 400)
        return RedirectResponse(f"/calls-out/campaigns/{campaign_id}?step=practice&tested={n}#tests", status_code=303)

    @app.post("/calls-out/campaigns/{campaign_id}/delete")
    async def campaign_delete(campaign_id: str, request: Request) -> Response:
        session, other = await campaign_session(request)
        if session is None:
            return other
        fields = await form(request)
        if fields is None:
            return forbidden()
        if not await campaigns.delete(db, session, campaign_id, client_ip(request)):
            return refused("Only the workspace's owner or a manager can delete a campaign that hasn't started.")
        return RedirectResponse("/calls-out/campaigns?done=deleted", status_code=303)

    @app.get("/conversations")
    async def conversations_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/conversations")
        filters = {**leads.filters_of(request.query_params), "open": ""}
        calls = await leads.calls_list(db, session, filters, tz=context["tz"])
        async with db.workspace(session.workspace_id, session.user_id) as q:
            hired = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND hire_step = 'done'"
                                " ORDER BY created_at")
        page = paged(request, calls, filters, "/conversations")
        return render(request, "conversations.html", {
            **context, **list_context(filters, ""), "calls": page["rows"], "pager": page["pager"], "employees": hired,
            "summary": await leads.calls_summary(db, session, calls), "limited": len(calls) >= leads.LIST_LIMIT,
            "list_query": leads.list_query("conversations", filters), "see_costs": session.can("owner", "manager")})

    @app.get("/conversations.csv")
    async def conversations_csv(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/conversations")
        calls = await leads.calls_list(db, session, leads.filters_of(request.query_params), tz=context["tz"],
                                       limit=10_000)
        day = datetime.now(context["tz"])
        return Response(leads.calls_csv_text(calls, context["tz"]), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="conversations-{day:%Y-%m-%d}.csv"', **CSV_HEADERS})

    @app.post("/conversations-full.csv")
    async def conversations_full_csv(request: Request) -> Response:
        session, refused = await full_export_gate(request)
        if refused is not None:
            return refused
        context = await shell(request, session, "/conversations")
        calls = await leads.calls_list(db, session, leads.filters_of(request.query_params), tz=context["tz"],
                                       limit=10_000)
        await activity.record_full_export(db, session, "conversations.exported_full", "Conversations", len(calls), client_ip(request))
        day = datetime.now(context["tz"])
        return Response(leads.calls_csv_text(calls, context["tz"], True), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="conversations-{day:%Y-%m-%d}-full-numbers.csv"', **CSV_HEADERS})

    @app.get("/conversations/{call_id}")
    async def conversation_page(request: Request, call_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        found = await leads.conversation(db, session, call_id)
        if found is None:
            return Response("No such conversation in this workspace.\n", status_code=404, media_type="text/plain")
        recordings_dir = await asyncio.to_thread(fetched.root_for, found["call"]["recording_path"])
        playable = recording.files(recordings_dir, found["call"]["recording_path"])
        # Where each turn begins in the recording: the player lights the one being heard.
        starts = leads.play_starts(found["turns"], *recording.agent_spans(recordings_dir,
                                                                          found["call"]["recording_path"]))
        for turn, start in zip(found["turns"], starts):
            turn["start_s"] = start
        picked = leads.highlight(found["turns"], found["lead"], found["fields"])
        # The list it was opened from goes beside it (Leads with that page's search and filter, or
        # Conversations), the open call lit, so the next one is a click away.
        # From a Calendar day (?from=calendar&d=), that day's calls.
        source = request.query_params.get("from", "")
        source = source if source in ("leads", "calendar") else "conversations"
        on = schedule.parse_day(request.query_params.get("d", ""), None) if source == "calendar" else None
        source = "conversations" if source == "calendar" and on is None else source
        filters = leads.filters_of(request.query_params)
        if source != "leads":
            filters["open"] = ""
        context = await shell(request, session, {"leads": "/leads", "calendar": "/calendar"}.get(source, "/conversations"))
        day_span = None
        if on is not None:
            first = datetime.combine(on, datetime.min.time(), context["tz"])
            day_span = (first, first + timedelta(days=1))
        items = await leads.side_list(db, session, source, filters, context["tz"], between=day_span)
        newer, older = leads.neighbours(items, str(found["call"]["id"]))
        if source == "calendar":
            list_label = f"Calls · {on:%a} {on.day} {on:%b}"
            back = schedule.day_url({"d": on.isoformat(), **{k: filters[k] for k in schedule.DAY_FILTERS}})
            back_label = f"{on:%a} {on.day} {on:%b}"
        else:
            list_label = back_label = "Leads" if source == "leads" else "Conversations"
            back = ("/leads" if source == "leads" else "/conversations") + leads.page_query(filters)
        return render(request, "conversation.html", {
            **context, **found,
            "picked": picked, "kinds": leads.KINDS,
            "when": leads.when, "playable": bool(playable and all(p.exists() for p in playable)),
            "wave": leads.wave(str(found["call"]["id"]), 120),
            "source": source, "items": items, "newer": newer, "older": older,
            "list_query": leads.list_query(source, filters, on.isoformat() if on else ""), "list_filters": filters,
            "list_day": on.isoformat() if on else "", "list_label": list_label, "back_label": back_label,
            "is_filtered": leads.filtered(filters),
            "outcomes": {k: leads.OUTCOMES[k] for k in leads.EDITABLE_OUTCOMES},
            "lead_error": request.query_params.get("lead_error", "")[:200],
            "lead_saved": request.query_params.get("saved") == "lead",
            "lead_moved": request.query_params.get("saved") == "moved",
            "back": back})

    @app.post("/conversations/{call_id}/lead")
    async def conversation_lead(request: Request, call_id: str) -> Response:
        """A lead's page: correct its details, outcome and call-back time, or delete it."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        source = fields.get("from", "")
        back = leads.list_query(source, leads.filters_of(fields), fields.get("d", ""))
        if fields.get("action") == "delete":
            if not await leads.delete_lead(db, session, call_id, client_ip(request)):
                return Response("You can't delete this lead.\n", status_code=403, media_type="text/plain")
            on = schedule.parse_day(fields.get("d", ""), None) if source == "calendar" else None
            if on is not None:
                return RedirectResponse(schedule.day_url({"d": on.isoformat()}), status_code=303)
            listing = "/leads" if source == "leads" else "/conversations"
            return RedirectResponse(f"{listing}{leads.page_query(leads.filters_of(fields))}", status_code=303)
        context = await shell(request, session, "/leads")
        error = await leads.edit_lead(db, session, call_id, fields, context["tz"], client_ip(request))
        if error:
            joiner = "&" if "?" in back else "?"
            return RedirectResponse(f"/conversations/{call_id}{back}{joiner}{urlencode({'lead_error': error})}#lead",
                                    status_code=303)
        joiner = "&" if "?" in back else "?"
        return RedirectResponse(f"/conversations/{call_id}{back}{joiner}saved=lead#lead", status_code=303)

    @app.post("/conversations/{call_id}/done")
    async def conversation_done(request: Request, call_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not await leads.set_done(db, session, call_id, fields.get("done") == "1", client_ip(request)):
            if in_page(request):
                return JSONResponse({"ok": False, "error": "You can't change this lead."}, status_code=403)
            return Response("You can't change this lead.\n", status_code=403, media_type="text/plain")
        if in_page(request):
            return JSONResponse({"ok": True})
        then = fields.get("next", "")  # Home or the Calendar's Next to call: back there, never off the site
        if (then == "/" or then.startswith("/calendar")) and "//" not in then and "\\" not in then:
            return RedirectResponse(then, status_code=303)
        back = leads.list_query(fields.get("from", ""), leads.filters_of(fields), fields.get("d", ""))
        return RedirectResponse(f"/conversations/{call_id}{back}", status_code=303)

    def in_page(request: Request) -> bool:
        """Sent by app.js in the background (Home's call-back actions): answered in JSON, not a page."""
        return request.headers.get("x-requested-with") == "fetch"

    @app.post("/conversations/{call_id}/callback")
    async def conversation_callback(request: Request, call_id: str) -> Response:
        """Home's Snooze (snooze=1h or tomorrow) and Reschedule (at=, a date and time): moves the
        lead's call-back. Back to Home, or JSON when sent in the background."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        tz = (await shell(request, session, "/"))["tz"]
        at = schedule.snooze_until(fields.get("snooze", ""), tz)
        if at is None:
            at, _ = leads.callback_from(fields.get("at", ""), tz)
        if at is None:
            error = "Pick a date and a time."
            if in_page(request):
                return JSONResponse({"ok": False, "error": error}, status_code=400)
            return Response(error + "\n", status_code=400, media_type="text/plain")
        if not await leads.move_callback(db, session, call_id, at, client_ip(request)):
            if in_page(request):
                return JSONResponse({"ok": False, "error": "You can't change this lead."}, status_code=403)
            return Response("You can't change this lead.\n", status_code=403, media_type="text/plain")
        if in_page(request):
            return JSONResponse({"ok": True, "when": schedule.relative(at, datetime.now(tz))})
        return RedirectResponse("/#callbacks", status_code=303)

    @app.post("/callbacks/stale")
    async def callbacks_stale(request: Request) -> Response:
        """Home's "Reschedule all to tomorrow": every stale call-back moves to 10 am tomorrow."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        tz = (await shell(request, session, "/"))["tz"]
        now = datetime.now(tz)
        moved = await leads.move_callbacks(db, session, now - timedelta(days=schedule.OVERDUE_DAYS),
                                           now - timedelta(days=schedule.STALE_DAYS),
                                           schedule.snooze_until("tomorrow", tz, now), client_ip(request))
        if moved is None:
            if in_page(request):
                return JSONResponse({"ok": False, "error": "You can't change these leads."}, status_code=403)
            return Response("You can't change these leads.\n", status_code=403, media_type="text/plain")
        if in_page(request):
            return JSONResponse({"ok": True, "moved": moved})
        return RedirectResponse("/#callbacks", status_code=303)

    @app.get("/conversations/{call_id}/recording.wav")
    async def conversation_recording(request: Request, call_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return Response("Sign in first.\n", status_code=401, media_type="text/plain")
        found = await leads.conversation(db, session, call_id)
        wav = None
        if found:
            stem = found["call"]["recording_path"]
            wav = recording.mixed(await asyncio.to_thread(fetched.root_for, stem), stem)
        if wav is None:
            return Response("No recording for this call.\n", status_code=404, media_type="text/plain")
        response = ranged(request, wav, "audio/wav")
        if request.query_params.get("download") == "1":  # the page's Download button: saved, not played
            async with db.workspace(session.workspace_id, session.user_id) as q:
                workspace = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
            started = found["call"]["started_at"].astimezone(ZoneInfo(workspace["timezone"]))
            response.headers["Content-Disposition"] = (
                f'attachment; filename="call-{started:%Y-%m-%d-%H%M}-{str(found["call"]["id"])[:8]}.wav"')
        return response

    @app.get("/activity")
    async def activity_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.can("owner"):
            return await page(request, "/activity", "later.html",
                              {"title": "Activity", "phase": None, "owner_only": True}, 403)
        rows = await activity.recent(db, session)
        return render(request, "activity.html", {**await shell(request, session, "/activity"), "rows": rows,
                                                 "when": leads.when})

    @app.get("/tasks")
    async def tasks_page(request: Request) -> Response:
        """Task history (Phase 2d): what the background helpers did for this business, and whether each is healthy. The workspace is the
        signed-in session's; nothing in the address can name another."""
        if not tasks_on:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.can(*task_view.CAN_VIEW):
            return await page(request, "/tasks", "later.html", {"title": "Task history", "phase": None, "note_title": "For owners and managers",
                                                                "note": "Only an owner or a manager of this workspace can see its task history."}, 403)
        context = await shell(request, session, "/tasks")
        filters = task_view.parse(request.query_params)
        overview = await task_view.overview(db, session.workspace_id, settings)
        shown = None
        if settings.task_runs:  # the overview already found the history unreadable: say so at once rather than wait for it again
            shown = (await task_view.history(db, session.workspace_id, filters, context["tz"]) if overview.attempts_ok
                     else task_view.task_history.Page(ok=False, reason="unavailable"))
        return render(request, "tasks.html", {**context, "overview": overview, "filters": filters, "history": shown,
                                              "lines": task_view.lines(shown) if shown is not None and shown.ok else [], "when": leads.when,
                                              "outcomes": task_view.OUTCOMES, "services": task_view.ATTEMPT_SERVICES, "labels": task_view.STATE_LABELS,
                                              "now": datetime.now(context["tz"])}, 200)

    # ------------------------------------------------------------------ performance

    PERFORMANCE_FILTERS = ("employee", "period", "from", "to")

    @app.get("/performance")
    async def performance_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await shell(request, session, "/performance")
        query = request.query_params
        period, period_error = performance.period_of(query.get("period", performance.DEFAULT_PERIOD),
                                                     query.get("from", ""), query.get("to", ""),
                                                     datetime.now(context["tz"]).date())
        found = await performance.report(db, session, context["tz"], period, query.get("employee", ""))
        answered = next((e for e in found["employees"] if str(e["id"]) == query.get("answered", "")), None)
        filters = urlencode({k: query[k][:40] for k in PERFORMANCE_FILTERS if query.get(k)})
        here = "/performance" + ("?" + filters if filters else "")
        return render(request, "performance.html", {
            **context, **found, "PERIODS": performance.PERIODS, "period_error": period_error,
            "answered": answered, "error": query.get("error", "")[:300], "here": here,
            "can_answer": employees.can_edit(session), "hour_label": performance.hour_label,
            "seconds_text": performance.seconds_text, "day_label": performance.day_label})

    @app.post("/performance/answer")
    async def performance_answer(request: Request) -> Response:
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = fields.get("back", "")
        back = back if back.startswith("/performance") and not back.startswith("//") else "/performance"
        employee_id = fields.get("employee", "")
        try:
            await employees.add_fact(db, session, employee_id, fields.get("answer", ""),
                                     answers=performance.answer_ids(fields.get("questions", "")))
        except employees.Refused as exc:
            return with_error(back, str(exc))
        return RedirectResponse(back + ("&" if "?" in back else "?") + urlencode({"answered": employee_id}) + "#questions",
                                status_code=303)

    # ------------------------------------------------------------------ hiring and employees

    def refused(message: str, status: int = 403) -> Response:
        return Response(message + "\n", status_code=status, media_type="text/plain")

    async def editor(request: Request) -> auth.Session | Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not employees.can_edit(session):
            return refused("Only the workspace's owner or a manager can change its employees.")
        return session

    @app.post("/hire/start")
    async def hire_start(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            employee_id = await employees.create(db, session, fields.get("job", ""), fields.get("language", ""))
        except employees.Refused as exc:
            return await home_page(request, "/hire", {"hire_error": str(exc)}, 400)
        return RedirectResponse(f"/hire/{employee_id}/business", status_code=303)

    @app.post("/hire/describe")
    async def hire_describe(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        words = fields.get("words", "").strip()
        if len(words) < 10:
            return await home_page(request, "/hire", {"describe_error": "Say in a sentence or two what the job is.",
                                                  "words": words[:1000]}, 400)
        # The kind of business their words describe ("my dental clinic": a clinic's template).
        job = catalogue.enquiry_job(catalogue.match_industry(words))
        context = await shell(request, session, "/")
        try:
            ws_name = context["workspace"]["name"]  # "Asha's workspace" is no business's name: not given
            try:
                draft = await assistant.draft_job(words, "" if onboarding.is_default_name(ws_name) else ws_name,
                                                  context["workspace"]["city"],
                                                  catalogue.starting_point(job), meter(session))
            except NotAvailable:
                # No assistant (production, until it is turned on): the template, with their words
                # as what the job is for. Free; they read and change it all at review.
                draft = catalogue.with_words(catalogue.starting_point(job), words)
            employee_id = await employees.create(db, session, job.key, fields.get("language", ""), draft=draft,
                                                 words=words)
        except (NotAvailable, LimitReached, employees.Refused) as exc:
            return await home_page(request, "/hire", {"describe_error": str(exc), "words": words[:1000]}, 400)
        return RedirectResponse(f"/hire/{employee_id}/business", status_code=303)

    @app.post("/hire/read")
    async def hire_read(request: Request) -> Response:
        """The hire chat's document (a brochure, price list or notes; PDF, Word, text or Markdown):
        what it says that the chat asks, as JSON, so the chat asks only the rest. Nothing is kept:
        the form sends the file again with the answers (hire_new). No AI action is used."""
        sent = await upload_pairs(request)
        if sent is None:
            return JSONResponse({"ok": False, "error": "That file is over 20 MB, or this page is out of date. "
                                                      "Reload it and try again."}, status_code=413)
        session = await editor(request)
        if isinstance(session, Response):
            return JSONResponse({"ok": False, "error": "Only the owner or a manager can hire."}, status_code=403)
        _pairs, filename, data = sent
        try:
            found, passages = await asyncio.to_thread(read_doc, filename, data)
        except knowledge.ReadError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "name": Path(filename).name[:80], "passages": len(passages), "found": found})

    def read_doc(filename: str, data: bytes) -> tuple[dict, list[dict]]:
        """A hire document's answers to the start form's questions (drafting.doc_brief; only the
        languages and asks the form offers) and its passages; knowledge.ReadError if unreadable."""
        lines = knowledge.file_lines(filename, data)
        passages = knowledge.file_passages(filename, data, lines)
        found = drafting.doc_brief(lines)
        found["lang"] = [code for code in found["lang"] if code in dict(HIRE_LANGUAGES)]
        found["ask"] = [key for key in found["ask"] if key in dict(HIRE_ASKS)]
        return found, passages

    @app.post("/hire/new")
    async def hire_new(request: Request) -> Response:
        """Hire flow v2: the owner's description (and website, and a document) in; the drafting
        page out. Sent as multipart when the form carries a document; a box the owner left empty
        that the document answers takes the document's words (the chat does this as they go)."""
        doc, read_error = None, ""
        if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
            sent = await upload_pairs(request)
            if sent is None:
                return refused("That file is over 20 MB, or this form has expired. Go back, reload the page and try again.", 413)
            pairs, filename, data = sent
            fields, ticked = dict(pairs), {}
            for name, value in pairs:
                ticked.setdefault(name, []).append(value)
        else:
            fields = await form(request, BIG_FORM_BYTES)
            if fields is None:
                return forbidden()
            ticked = parse_qs((await request.body()).decode("utf-8", "replace"))
            filename, data = "", b""
        session = await editor(request)
        if isinstance(session, Response):
            return session
        if data:
            try:
                found, passages = await asyncio.to_thread(read_doc, filename, data)
                doc = (Path(filename).name, [{**p, "kind": "file"} for p in passages])
                for key in ("biz", "offer", "hours", "website", "ask_more", "words"):
                    if not fields.get(key, "").strip() and found[key]:
                        fields[key] = found[key]
                for key in ("lang", "ask"):
                    if not ticked.get(key) and found[key]:
                        ticked[key] = found[key]
            except knowledge.ReadError as exc:
                read_error = f"{Path(filename).name[:80]}: {exc}"
        words, site = guided_words(fields, ticked), fields.get("website", "").strip()
        if knowledge.means_no_site(site):  # "no", "లేదు": no website, not a wrong one
            site = ""
        error_field = ""
        try:
            if read_error:
                raise employees.Refused(read_error)
            try:
                url = knowledge.site_url(site) if site else ""
            except knowledge.ReadError:
                error_field = "website"  # the chat reopens at the website question, not the first
                raise
            employee_id = await employees.create_described(db, session, words, site_url=url, doc=doc)
        except (knowledge.ReadError, employees.Refused) as exc:
            kept = {k: fields.get(k, "")[:1000] for k in ("biz", "offer", "hours", "ask_more", "words")}
            kept |= {"lang": ticked.get("lang", []), "ask": ticked.get("ask", [])}
            return await home_page(request, "/hire", {"describe_error": str(exc), "guided": kept,
                                                      "website": site[:200], "error_field": error_field}, 400)
        start_draft(session, employee_id)
        return RedirectResponse(f"/hire/{employee_id}/drafting", status_code=303)

    async def write_draft(session: auth.Session, employee_id) -> None:
        """Reads the website (if it is not read yet), drafts the employee and checks it
        (drafting.make_draft), then puts it in for review. Failing, the drafting page says why."""
        try:
            inputs = await employees.drafting_inputs(db, session, str(employee_id))
            if inputs is None:
                return
            site, passages, title = inputs["site"], [], ""
            if site and site["status"] == "pending":
                try:
                    pages = await asyncio.to_thread(knowledge.read_site, site["url"], fetch)
                    passages = await asyncio.to_thread(knowledge.site_passages, pages)
                    title = knowledge.site_title(pages, knowledge.site_url(site["url"]))
                    await employees.site_read(db, session, site["id"], passages, len(pages), title)
                except knowledge.ReadError as exc:  # drafted from their words alone; review says why
                    await employees.fail_source(db, session, site["id"], str(exc))
            elif site and site["status"] == "ready":
                passages, title = list(site["passages"] or []), site["title"]
            # A document the owner gave comes first: it is what they chose to say.
            passages = [{**p, "kind": "file", "source_id": doc["id"]} for doc in inputs.get("files", [])
                        for p in (doc["passages"] or [])] + passages
            sources = drafting.sources_from(inputs["words"], passages, owner_id=inputs["owner_id"],
                                            site_id=site["id"] if site else None)
            draft = await drafting.make_draft(assistant, inputs["words"], sources, meter(session), city=inputs["city"])
            await employees.apply_draft(db, session, inputs["id"], draft, site_title=title)
        except (NotAvailable, LimitReached) as exc:
            await employees.fail_draft(db, session, employee_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the owner sees a message; the log has the reason
            log.exception("drafting an employee failed")
            await employees.fail_draft(db, session, employee_id, "Something went wrong writing the draft. Try again.")

    def start_draft(session: auth.Session, employee_id) -> None:
        task = asyncio.create_task(write_draft(session, employee_id))
        reading.add(task)
        task.add_done_callback(reading.discard)

    @app.post("/hire/{employee_id}/review")
    async def hire_review_save(request: Request, employee_id: str) -> Response:
        """Hire flow v2's review, one form: facts ticked and changed, questions answered or
        skipped, a fact added, who it is and what it asks; then save, go live or redo the draft."""
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = f"/hire/{employee_id}/review"
        action = fields.get("action", "save")
        # Left empty, the business's name and city are still to answer (Go live says so): saving
        # the rest of the page must not wait for them.
        for key in ("business_name", "city"):
            if key in fields and not fields[key].strip():
                del fields[key]
        try:
            await employees.save_facts(db, session, employee_id, fields)
            await employees.answer_gaps(db, session, employee_id, fields)
            if fields.get("new_fact", "").strip():
                await employees.add_fact(db, session, employee_id, fields["new_fact"])
            await employees.save(db, session, employee_id, "draft", fields)
            if "city" in fields and session.can("owner"):
                await employees.save_city(db, session, fields["city"], client_ip(request))
            if action == "redo":
                await employees.redraft(db, session, employee_id, fields.get("words"))
                start_draft(session, employee_id)
                return RedirectResponse(f"/hire/{employee_id}/drafting", status_code=303)
            if action == "next":  # "Next: Test call" (or the Phone number step, with test calls off)
                step = "test" if test_call_gate() else "number"
                await employees.advance(db, session, employee_id, step)
                return RedirectResponse(f"/hire/{employee_id}/{step}", status_code=303)
            if action == "live":
                await employees.publish(db, session, employee_id, client_ip(request), recorder=recorder,
                                        require_test_call=test_call_gate(),
                                        meter=meter(session))
                # The review's "Answer calls on +91 ..." (a free number) or "Move +91 ... here" (another
                # employee's, ticked by the owner: that one stops answering it).
                attach_to, moving = fields.get("attach_number") or fields.get("move_number"), not fields.get("attach_number")
                moved_from = None
                if attach_to:
                    try:
                        _, moved_from = await number_requests.attach(db, session, employee_id, attach_to,
                                                                     client_ip(request), move=moving)
                    except employees.Refused as exc:  # hired all the same; the number is still free
                        return with_error(went_live(employee_id), str(exc))
                return RedirectResponse(went_live(employee_id) + (f"&moved_from={moved_from}" if moved_from else ""),
                                        status_code=303)
        except employees.Refused as exc:
            return with_error(back, str(exc))
        anchor = ("#needs" if "skip" in fields or "unskip" in fields or any(k.startswith("answer_") and v.strip()
                                                                              for k, v in fields.items())
                  else "#never" if "remove_rule" in fields or fields.get("new_rule", "").strip()
                  else "#who" if fields.get("pick_name") else "#knowledge" if fields.get("new_fact", "").strip()
                  # the review's tab the owner was on (18 Dec 2026 designs)
                  else f"#{fields['tab']}" if fields.get("tab") in ("facts", "voice", "greeting", "steps", "details", "rules")
                  else "")
        return RedirectResponse(back + "?saved=1" + anchor, status_code=303)

    @app.post("/hire/{employee_id}/redraft")
    async def hire_redraft(request: Request, employee_id: str) -> Response:
        """The drafting page's "Try again", after a draft failed."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.redraft(db, session, employee_id)
        except employees.Refused as exc:
            return with_error(f"/hire/{employee_id}/drafting", str(exc))
        start_draft(session, employee_id)
        return RedirectResponse(f"/hire/{employee_id}/drafting", status_code=303)

    @app.post("/hire/{employee_id}/advance")
    async def hire_advance(request: Request, employee_id: str) -> Response:
        """The Test call step's "Test call complete": on to the next step."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        step = fields.get("to", "")
        try:
            await employees.advance(db, session, employee_id, step)
        except employees.Refused as exc:
            return with_error(f"/hire/{employee_id}/review", str(exc))
        return RedirectResponse(f"/hire/{employee_id}/{step}", status_code=303)

    @app.post("/hire/{employee_id}/number")
    async def hire_number_save(request: Request, employee_id: str) -> Response:
        """The Phone number step (18 Dec 2026): a free number, or one another employee answers moved here
        (both put on it when it is published), or asking us for one; or none for now. Then Publish."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = f"/hire/{employee_id}/number"
        choice = fields.get("option", "")
        try:
            if choice == "attach":
                await employees.plan_number(db, session, employee_id, fields.get("number", ""))
            elif choice == "move":
                if fields.get("confirm") != "1":
                    return with_error(back, "Tick that the other employee stops answering it, then continue.")
                await employees.plan_number(db, session, employee_id, fields.get("move_number", ""), move=True)
            elif choice == "request":
                await employees.plan_number(db, session, employee_id, "")
                if not settings.number_requests_on:
                    return with_error(back, "Asking for a number isn't open yet.")
                async with db.workspace(session.workspace_id, session.user_id) as q:
                    asked = (await number_requests.standing(q, employees._uuid(employee_id)))["number_request"]
                if asked is None:
                    name = await number_requests.ask(db, session, employee_id, fields.get("note", ""), client_ip(request))
                    async with db.workspace(session.workspace_id, session.user_id) as q:
                        workspace = await q.one("SELECT name FROM workspaces WHERE id = %(ws)s")
                    note = " ".join(fields.get("note", "").split())[:number_requests.NOTE_CHARS]
                    await admin_alert("numbers", f"{workspace['name']} asked for a phone number for {name}"
                                                 f" ({employee_id[:8]})" + (f': "{note}"' if note else "")
                                                 + ". Connect one with ./deploy.sh assign-number; open requests:"
                                                 " ./deploy.sh numbers-admin requests")
            elif choice == "later":
                await employees.plan_number(db, session, employee_id, "")
            else:
                return with_error(back, "Choose how it gets a phone number.")
            await employees.advance(db, session, employee_id, "publish")
        except employees.Refused as exc:
            return with_error(back, str(exc))
        return RedirectResponse(f"/hire/{employee_id}/publish", status_code=303)

    @app.post("/hire/{employee_id}/publish")
    async def hire_publish(request: Request, employee_id: str) -> Response:
        """The Publish step's "Publish and go live": the draft frozen as version 1 (employees.publish),
        then the number picked on the Phone number step put on it."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        context = await employee_context(request, session, employee_id, "/hire")
        if context is None:
            return refused("No such employee in this workspace.", 404)
        planned, moving = context["employee"].get("hire_number") or "", context["employee"].get("hire_number_move")
        try:
            await employees.publish(db, session, employee_id, client_ip(request), recorder=recorder,
                                    require_test_call=test_call_gate(), meter=meter(session))
        except employees.Refused as exc:
            return with_error(f"/hire/{employee_id}/publish", str(exc))
        moved_from = None
        if planned and not context["number"]:
            try:
                _, moved_from = await number_requests.attach(db, session, employee_id, planned, client_ip(request),
                                                             move=bool(moving))
            except employees.Refused as exc:  # live all the same; the number is chosen again on its page
                return with_error(went_live(employee_id), str(exc))
        return RedirectResponse(went_live(employee_id) + (f"&moved_from={moved_from}" if moved_from else ""),
                                status_code=303)

    async def number_card(session: auth.Session, eid) -> dict:
        """The Phone number card's choices (dashboard/number_requests.py): (a) the workspace's free
        numbers, (b) buying (NUMBERS), (c) asking us (NUMBER_REQUESTS), and an open request."""
        async with db.workspace(session.workspace_id, session.user_id) as q:
            found = await number_requests.standing(q, eid)
        return {**found, "numbers_on": settings.numbers_on, "can_buy": credits.can_see_money(session),
                "number_requests_on": settings.number_requests_on}

    def test_call_gate() -> bool:
        """Test calls are on here, so an employee's first go-live waits for one (compose.FACT_TOPICS)."""
        return bool(settings.test_calls_on and recorder is not None and recorder.mode != "off")

    async def employee_context(request: Request, session: auth.Session, employee_id: str, path: str) -> dict | None:
        found = await employees.load(db, session, employee_id, require_test_call=test_call_gate())
        if found is None:
            return None
        return {**await shell(request, session, path), **found, "editable": employees.can_edit(session),
                "error": request.query_params.get("error", "")[:300], "saved": request.query_params.get("saved") == "1",
                "hours": Hours.from_json(found["employee"].get("booking")),
                "booking_form": {"days": DAY_NAMES, "slots": SLOT_MINUTES, "notices": NOTICE_MINUTES,
                                 "ahead": range(1, MAX_AHEAD_DAYS + 1), "per_slot": range(1, PER_SLOT_MAX + 1)},
                "google": await gcal.connection(db, session) if settings.google_enabled else None,
                **await number_card(session, found["employee"]["id"]),
                "test_calls_on": settings.test_calls_on and recorder.mode != "off",
                "test_call_socket": settings.test_call_socket or test_calls.PATH}

    @app.get("/hire/{employee_id}/{step}")
    async def hire_step(request: Request, employee_id: str, step: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if step not in ("business", "drafting", *employees.HIRE_STEPS):
            return refused("Not found", 404)
        context = await employee_context(request, session, employee_id, "/hire")
        if context is None:
            return refused("No such employee in this workspace.", 404)
        employee = context["employee"]
        if employee["hire_step"] == "done":
            return RedirectResponse(f"/employees/{employee_id}", status_code=303)
        if employee["hire_flow"] == 2:
            # Six steps (18 Dec 2026): while drafting, only the drafting page; after it, any step up to the
            # furthest reached, and the test call only with test calls on.
            reached = employee["hire_step"]
            if step == "test" and not context["test_calls_on"]:
                step = "number"
            if step != reached and (reached not in employees.HIRE_STEPS or step not in employees.HIRE_STEPS
                                    or employees.furthest(reached, step) != reached):
                return RedirectResponse(f"/hire/{employee_id}/{reached}", status_code=303)
            extra: dict = {"step": step, "reached": reached, "topics": fact_topics(context["facts"]),
                           "numbers_on": settings.numbers_on, "ai_left": await ai_left(session)}
            if step == "review":
                extra["spoken"] = catalogue.languages(catalogue.job(employee["job_type"]))
            if step in ("test", "publish") and context["test_calls_on"]:
                extra["test_calls"] = await test_calls.recent(db, session, employee_id)
                # The test call that counts for the checklist (compose.TEST_CALL_SECONDS, the owner spoke).
                extra["tested_call"] = next((t for t in extra["test_calls"] if t["ended"] and t["turns"]
                                             and (t["seconds"] or 0) >= compose.TEST_CALL_SECONDS), None)
                extra["when"] = leads.when
            if step == "publish":
                extra["final"] = final_checklist(context, extra.get("test_calls") or [])
            if step == "number":
                current = prices()
                extra["rent_paise"] = current.number_rent if current else 0
            template = {"drafting": "hire_drafting.html", "review": "hire_review2.html", "test": "hire_test.html",
                        "number": "hire_number.html", "publish": "hire_publish.html"}[step]
            return render(request, template, {**context, **extra})
        if step not in ("business", "review"):
            return refused("Not found", 404)
        return render(request, f"hire_{step}.html", {**context, "step": step, "numbers_on": settings.numbers_on,
                                                     "ai_left": await ai_left(session)})

    # The employee page's tabs. With HIRE_V2 on (hire flow v2, part 7b): Overview, Knowledge,
    # Behaviour, Voice & language, Phone number, Calls & leads; off, the tabs as they were.
    EMPLOYEE_TABS = {"script": "Call script", "knowledge": "Knowledge", "instructions": "Instructions",
                     "details": "Details to collect", "voice": "Voice & language", "rules": "Calling rules",
                     "settings": "Settings"}
    # 18 Dec 2026 designs: Overview, Knowledge, Call settings (how it talks, what it collects, its
    # voice, languages and number), Versions, Activity. "voice" and "phone" open Call settings.
    # 29 Dec 2026 (AI Employee 2.0): Instructions, what it is told, layer by layer (dashboard/instructions.py).
    # 30 Dec 2026 (runtime and tools work): Runtime (what it really runs on; RUNTIME_TAB) after Instructions, and the
    # Actions tab is now Tools & Actions. Its key stays "actions", so every old link and form keeps working; "tools"
    # is a second name for it.
    EMPLOYEE_TABS_V2 = {"overview": "Overview", "knowledge": "Knowledge", "instructions": "Instructions",
                        "runtime": "Runtime", "actions": "Tools & Actions", "behaviour": "Call settings",
                        "versions": "Versions", "calls": "Activity"}
    TAB_ALIASES_V2 = {"voice": "behaviour", "phone": "behaviour", "tools": "actions"}
    # Where each part of the page is, as (tab, anchor), with the old tabs and with the new: so a
    # form's "tab", an old link or a new one each land where that part now is.
    TAB_PLACES = {
        "script": (("script", ""), ("behaviour", "")),
        "behaviour": (("script", ""), ("behaviour", "")),
        "details": (("details", ""), ("behaviour", "details")),
        "rules": (("rules", ""), ("behaviour", "never")),
        "booking": (("settings", "booking"), ("behaviour", "booking")),
        "settings": (("settings", ""), ("overview", "")),
        "overview": (("settings", ""), ("overview", "")),
        "phone": (("settings", "phone-number"), ("behaviour", "phone-number")),
        "knowledge": (("knowledge", ""), ("knowledge", "")),
        "instructions": (("instructions", ""), ("instructions", "")),
        "actions": (("settings", ""), ("actions", "")),
        "tools": (("settings", ""), ("actions", "")),
        "runtime": (("settings", ""), ("overview", "")),  # only reached with RUNTIME_TAB off: not a tab then
        "voice": (("voice", ""), ("behaviour", "voice")),
        "versions": (("settings", ""), ("versions", "")),
        "calls": (("script", ""), ("calls", "")),
        "gaps": (("knowledge", ""), ("knowledge", "needs")),
        "prices": (("knowledge", ""), ("knowledge", "prices")),
        "facts": (("knowledge", ""), ("knowledge", "facts")),
    }

    def employee_tabs() -> dict[str, str]:
        if not settings.hire_v2:
            return EMPLOYEE_TABS
        return EMPLOYEE_TABS_V2 if settings.runtime_tab else {k: v for k, v in EMPLOYEE_TABS_V2.items() if k != "runtime"}

    def tab_place(tab: str) -> tuple[str, str]:
        old, new = TAB_PLACES.get(tab, TAB_PLACES["overview" if settings.hire_v2 else "script"])
        return new if settings.hire_v2 else old

    def back_to(employee_id: str, where: str, tab: str = "", **query: str) -> str:
        """Where a form goes back to: its hire step, or a tab of the employee's page (and the part
        of it the form is in)."""
        params = "&".join(f"{k}={v}" for k, v in query.items() if v)
        if where in ("business", "review"):
            return f"/hire/{employee_id}/{where}" + (f"?{params}" if params else "")
        tab, anchor = tab_place(tab)
        return f"/employees/{employee_id}?tab={tab}" + (f"&{params}" if params else "") + (f"#{anchor}" if anchor else "")

    def went_live(employee_id: str) -> str:
        """After the review's last button: Overview says whether it is live or needs a number."""
        return back_to(employee_id, "", "overview" if settings.hire_v2 else "script", live="1")

    def with_error(url: str, message: str) -> RedirectResponse:
        from urllib.parse import quote
        url, hash_, anchor = url.partition("#")
        return RedirectResponse(url + ("&" if "?" in url else "?") + "error=" + quote(message[:300]) + hash_ + anchor,
                                status_code=303)

    @app.post("/hire/{employee_id}/business/about")
    async def hire_about(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            # The business's name is the employee's own; the city is the workspace's (owner only).
            await employees.save(db, session, employee_id, "business", {"business_name": fields.get("business_name", "")})
            if "city" in fields and session.can("owner"):
                await employees.save_city(db, session, fields["city"], client_ip(request))
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "business"), str(exc))
        return RedirectResponse(back_to(employee_id, "business"), status_code=303)

    async def read_website(session: auth.Session, source_id, url: str) -> None:
        try:
            pages = await asyncio.to_thread(knowledge.read_site, url, fetch)
            passages = await asyncio.to_thread(knowledge.site_passages, pages)
            drafts = await assistant.facts(passages, meter(session))
            await employees.finish_source(db, session, source_id, drafts, len(pages),
                                          title=knowledge.site_title(pages, knowledge.site_url(url)))
        except knowledge.ReadError as exc:
            await employees.fail_source(db, session, source_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the owner sees a message; the log has the reason
            log.exception("reading a website failed")
            await employees.fail_source(db, session, source_id, "Something went wrong reading the website. Try again.")

    @app.post("/employees/{employee_id}/website")
    async def employee_website(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = back_to(employee_id, fields.get("from", ""), "knowledge")
        try:
            url = knowledge.site_url(fields.get("url", ""))
            source_id = await employees.new_source(db, session, employee_id, "website", url=url)
        except (knowledge.ReadError, employees.Refused) as exc:
            return with_error(back, str(exc))
        task = asyncio.create_task(read_website(session, source_id, url))
        reading.add(task)
        task.add_done_callback(reading.discard)
        return RedirectResponse(back, status_code=303)

    @app.post("/employees/{employee_id}/upload")
    async def employee_upload(request: Request, employee_id: str) -> Response:
        sent = await upload(request)
        if sent is None:
            return refused("That file is over 20 MB, or this form has expired. Go back, reload the page and try again.", 413)
        fields, filename, data = sent
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = back_to(employee_id, fields.get("from", ""), "knowledge")
        try:
            passages = await asyncio.to_thread(knowledge.file_passages, filename, data)
            source_id = await employees.new_source(db, session, employee_id, "file", filename=filename)
            drafts = await assistant.facts(passages, meter(session))
            await employees.finish_source(db, session, source_id, drafts)
        except (knowledge.ReadError, employees.Refused) as exc:
            return with_error(back, str(exc))
        return RedirectResponse(back, status_code=303)

    @app.post("/employees/{employee_id}/facts")
    async def employee_facts(request: Request, employee_id: str) -> Response:
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        where = fields.get("from", "")
        try:
            await employees.save_facts(db, session, employee_id, fields)
            if where == "business" and fields.get("action") == "next":
                await employees.set_step(db, session, employee_id, "review")
                return RedirectResponse(back_to(employee_id, "review"), status_code=303)
        except employees.Refused as exc:
            return with_error(back_to(employee_id, where, "knowledge"), str(exc))
        return RedirectResponse(back_to(employee_id, where, "knowledge", saved="1"), status_code=303)

    @app.post("/employees/{employee_id}/discard")
    async def employee_discard(request: Request, employee_id: str) -> Response:
        """"Discard changes": the draft goes back to the live version."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        tab = fields.get("tab", "")
        # The Versions tab's "Go back to this version" (phase 5): an earlier version becomes the draft, to publish.
        version = int(fields["version"]) if fields.get("version", "").isdigit() else None
        try:
            n = await employees.discard(db, session, employee_id, client_ip(request), version)
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", tab), str(exc))
        if version is not None:
            return RedirectResponse(back_to(employee_id, "", tab, restored=str(n)), status_code=303)
        return RedirectResponse(back_to(employee_id, "", tab, discarded="1"), status_code=303)

    @app.post("/employees/{employee_id}/facts/order")
    async def employee_facts_order(request: Request, employee_id: str) -> Response:
        """The Knowledge tab's drag handles: the facts in the order they were dropped in."""
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.reorder_facts(db, session, employee_id, [i for i in fields.get("order", "").split(",") if i])
        except employees.Refused as exc:
            return Response(str(exc), status_code=400, media_type="text/plain")
        return Response(status_code=204)

    @app.post("/employees/{employee_id}/facts/add")
    async def employee_fact_add(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = back_to(employee_id, fields.get("from", ""), "knowledge")
        try:
            await employees.add_fact(db, session, employee_id, fields.get("text", ""))
        except employees.Refused as exc:
            return with_error(back, str(exc))
        return RedirectResponse(back, status_code=303)

    @app.post("/employees/{employee_id}/prices")
    async def employee_prices(request: Request, employee_id: str) -> Response:
        """Knowledge's Prices card: this employee's price rule ('' = the business's) and the business's own."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.set_price_policy(db, session, employee_id, fields.get("own", ""),
                                             fields.get("business") or None, client_ip(request))
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", "prices"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "prices", prices="saved"), status_code=303)

    # ------------------------------------------------------------------ the business profile (phase 4)

    @app.get("/business")
    async def business_page(request: Request) -> Response:
        """The business profile, its industry's suggestions, and what it offers (dashboard/business.py)."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return await page(request, "/business", "business.html", {
            "b": await business.load(db, session), "error": request.query_params.get("error", "")[:300],
            "done": request.query_params.get("saved", ""), "open_id": request.query_params.get("open", "")})

    async def business_form(request: Request, run, anchor: str, done: str) -> Response:
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        try:
            await run(session, fields)
        except business.Refused as exc:
            return with_error(f"/business#{anchor}", str(exc))
        return RedirectResponse(f"/business?saved={done}#{anchor}", status_code=303)

    @app.post("/business/profile")
    async def business_profile(request: Request) -> Response:
        return await business_form(request, lambda s, f: business.save_profile(db, s, f, client_ip(request)),
                                   "profile", "profile")

    @app.post("/business/fields")
    async def business_fields(request: Request) -> Response:
        async def run(s, f):
            if f.get("action") == "suggested":
                await business.use_suggested(db, s, client_ip(request))
            else:
                await business.save_fields(db, s, f, client_ip(request))
        return await business_form(request, run, "fields", "fields")

    @app.post("/business/offerings")
    async def business_offering_add(request: Request) -> Response:
        return await business_form(request, lambda s, f: business.save_offering(db, s, f, client_ip(request)),
                                   "offerings", "added")

    @app.post("/business/offerings/{offering_id}")
    async def business_offering(request: Request, offering_id: str) -> Response:
        async def run(s, f):
            if f.get("action") == "remove":
                await business.remove_offering(db, s, offering_id, client_ip(request))
            else:
                await business.save_offering(db, s, f, client_ip(request), offering_id)
        return await business_form(request, run, "offerings", "offering")

    @app.post("/employees/{employee_id}/documents")
    async def employee_documents(request: Request, employee_id: str) -> Response:
        """Knowledge's documents: one approved (its facts may reach calls at the next publish) or taken off calls."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.approve_document(db, session, employee_id, fields.get("source", ""),
                                             fields.get("action") == "approve", client_ip(request))
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", "facts"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "facts", documents=fields.get("action", "")), status_code=303)

    @app.post("/employees/{employee_id}/questions")
    async def employee_questions(request: Request, employee_id: str) -> Response:
        """Knowledge's questions from calls: an answer becomes an FAQ fact (to publish) and closes the questions it
        answers; Dismiss closes them with no fact (a price question once the team has called back)."""
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        ids = performance.answer_ids(fields.get("questions", ""))
        try:
            if fields.get("action") == "dismiss":
                await employees.dismiss_questions(db, session, employee_id, ids)
                done = "dismissed"
            else:
                await employees.add_fact(db, session, employee_id, fields.get("answer", ""), answers=ids, topic="faq",
                                         keywords=performance.words(fields.get("question", ""))[:12])
                done = "answered"
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", "gaps"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "gaps", questions=done), status_code=303)

    @app.post("/employees/{employee_id}/gaps")
    async def employee_gaps(request: Request, employee_id: str) -> Response:
        """Knowledge's "Needs your answer" (HIRE_V2): an answer becomes a fact, to publish."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.answer_gaps(db, session, employee_id, fields)
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", "gaps"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "gaps"), status_code=303)

    @app.post("/employees/{employee_id}/save/{section}")
    async def employee_save(request: Request, employee_id: str, section: str) -> Response:
        fields = await form(request, BIG_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        tab = {"review": "", "script": "script", "rules": "rules", "details": "details", "voice": "voice",
               "settings": "settings", "knowledge": "knowledge"}.get(section, "script")
        where = "review" if section == "review" else "business" if fields.get("from") == "business" else ""
        try:
            switched = await employees.save(db, session, employee_id, section, fields)
            if section == "review" and fields.get("action") == "back":
                await employees.set_step(db, session, employee_id, "business")
                return RedirectResponse(back_to(employee_id, "business"), status_code=303)
            if section == "review" and fields.get("action") == "live":
                await employees.publish(db, session, employee_id, client_ip(request), recorder=recorder,
                                        require_test_call=test_call_gate(),
                                        meter=meter(session))
                return RedirectResponse(went_live(employee_id), status_code=303)
        except employees.Refused as exc:
            return with_error(back_to(employee_id, where, tab), str(exc))
        anchor = fields.get("action") in ("add_step",) or "remove_step" in fields or "remove_rule" in fields
        return RedirectResponse(back_to(employee_id, where, tab, saved="" if anchor else "1", opening=switched or ""),
                                status_code=303)

    @app.post("/employees/{employee_id}/booking")
    async def employee_booking(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            await employees.save_booking(db, session, employee_id, fields)
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", "booking"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "booking", saved="1"), status_code=303)

    @app.get("/employees")
    async def employees_page(request: Request) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        everyone = await employees.employee_list(db, session)
        show = request.query_params.get("show", "")
        show = show if show in employees.STATE_NAMES else ""
        counts = {"all": len(everyone), **{s: sum(e["state"] == s for e in everyone) for s in employees.STATE_NAMES}}
        return render(request, "employees.html", {
            **await shell(request, session, "/employees"), "when": leads.when, "show": show, "counts": counts,
            "employees": [e for e in everyone if not show or e["state"] == show],
            "deleted": request.query_params.get("deleted", "")[:80]})

    @app.get("/employees/{employee_id}")
    async def employee_page(request: Request, employee_id: str) -> Response:
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        context = await employee_context(request, session, employee_id, "/employees")
        if context is None:
            return refused("No such employee in this workspace.", 404)
        if context["employee"]["hire_step"] != "done":
            return RedirectResponse(f"/hire/{employee_id}/{context['employee']['hire_step']}", status_code=303)
        tabs = employee_tabs()
        tab = request.query_params.get("tab", "") or tab_place("")[0]
        if settings.hire_v2 and tab in TAB_ALIASES_V2:  # an old link to Voice or Phone number: Call settings
            tab = TAB_ALIASES_V2[tab]
        if tab not in tabs:  # an old tab's link: the tab (and part) it is on now
            tab, anchor = tab_place(tab)
            rest = [(k, v) for k, v in request.query_params.multi_items() if k != "tab"]
            return RedirectResponse(f"/employees/{employee_id}?" + urlencode([("tab", tab), *rest])
                                    + (f"#{anchor}" if anchor else ""), status_code=303)
        extra: dict = {}
        if settings.hire_v2 and tab == "overview":
            extra["week"] = next((e for e in await employees.employee_list(db, session) if str(e["id"]) == employee_id),
                                 None)
            extra["stats"] = await employees.overview(db, session, employee_id, str(context["tz"]))
            extra["calls"] = await leads.calls_list(db, session, {"employee": str(context["employee"]["id"])},
                                                    tz=context["tz"], limit=5)
        if settings.hire_v2:
            extra["greeting_url"] = (f"/employees/{employee_id}/greeting.wav"
                                     if greeting_file(context) is not None else "")
        if request.query_params.get("moved_from"):  # a number just moved here: the notice, with Undo
            extra["moved_from"] = await number_requests.moved_from(db, session, employee_id,
                                                                   request.query_params["moved_from"])
        if tab == "actions":  # 29 Dec 2026 (AI Employee 2.0 phase 3): what it may do, what it needs, how it went
            extra["act"] = await actions.view(db, session, employee_id, actions.Flags(
                credits_on=settings.credits_on, whatsapp_on=settings.whatsapp != "off",
                outbound_on=settings.outbound != "off", google_on=settings.google_enabled,
                calls_out_on=settings.calls_out_on, campaigns_on=settings.campaigns_on), datetime.now(timezone.utc))
            # 30 Dec 2026 (Phase 2a): the Inventory view of the same tab. Without ?view= the tab is exactly what it was.
            extra["tools_on"] = settings.tools_tab
            extra["tools_view"] = ""
            wanted = request.query_params.get("view", "")
            if settings.tools_tab and wanted in ("inventory", "detail") and extra["act"] is not None:
                extra["tools"] = await tools.view(db, session, employee_id, settings, act=extra["act"])
                extra["tools_view"] = wanted
                if wanted == "detail":
                    extra["tool"] = tools.detail(extra["tools"], request.query_params.get("id", ""))
                    if extra["tool"] is None:
                        return refused("No such capability.", 404)
        if tab == "runtime":  # 30 Dec 2026: what it runs on, and which version each running agent serves (read-only)
            extra["rt"] = await runtime.view(db, session, employee_id, settings,
                                             unpublished=bool(context.get("unpublished")))
        if tab == "instructions":
            extra["ins"] = await instructions.view(db, session, employee_id, which=request.query_params.get("view", ""),
                                                   language=request.query_params.get("lang", ""))
        if context["test_calls_on"] and tab in ("overview", "calls"):
            extra["test_calls"] = await test_calls.recent(db, session, employee_id)
        if settings.hire_v2 and tab == "calls":
            mine = {"employee": str(context["employee"]["id"])}
            extra["calls"] = await leads.calls_list(db, session, mine, tz=context["tz"], limit=EMPLOYEE_PAGE_ROWS)
            extra["leads"] = (await leads.lead_list(db, session, mine, tz=context["tz"],
                                                    limit=EMPLOYEE_PAGE_ROWS))["leads"]
        page = render(request, "employee.html", {**context, **extra, "tab": tab, "tabs": tabs,
                                                 "hire_v2": settings.hire_v2, "numbers_on": settings.numbers_on,
                                                 "can_buy": credits.can_see_money(session),
                                                 "state_names": employees.STATE_NAMES,
                                                 "went_live": request.query_params.get("live") == "1", "when": leads.when,
                                                 "published": request.query_params.get("published", "")})
        if tab == "runtime" or (tab == "actions" and extra.get("tools_view")):
            page.headers["Cache-Control"] = "no-store"
        return page

    @app.get("/employees/{employee_id}/tools.json")
    async def employee_tools_json(request: Request, employee_id: str) -> Response:
        """The Inventory as JSON (all of it, or one capability with ?id=): the same sign-in, workspace and role rule as the tab (any member,
        read-only; another workspace's employee is a 404), the same facts, no more."""
        session = await app_session(request)
        if session is None:
            return JSONResponse({"error": "Sign in again."}, status_code=401, headers={"Cache-Control": "no-store"})
        if not (settings.hire_v2 and settings.tools_tab):
            return JSONResponse({"error": "Not found."}, status_code=404, headers={"Cache-Control": "no-store"})
        data = await tools.view(db, session, employee_id, settings)
        if data is None:
            return JSONResponse({"error": "No such employee in this workspace."}, status_code=404, headers={"Cache-Control": "no-store"})
        wanted = request.query_params.get("id", "")
        if wanted:
            one = tools.detail(data, wanted)
            if one is None:
                return JSONResponse({"error": "No such capability."}, status_code=404, headers={"Cache-Control": "no-store"})
            return JSONResponse({"schema": data["schema"], "employee": data["employee"], "capability": one}, headers={"Cache-Control": "no-store"})
        return JSONResponse(tools.to_json(data), headers={"Cache-Control": "no-store"})

    @app.get("/employees/{employee_id}/runtime.json")
    async def employee_runtime_json(request: Request, employee_id: str) -> Response:
        """The Runtime tab as JSON, for inspection and tests: the same sign-in, workspace and role rule as the tab
        (any member, read-only; another workspace's employee is a 404), the same facts, no more."""
        session = await app_session(request)
        if session is None:
            return JSONResponse({"error": "Sign in again."}, status_code=401, headers={"Cache-Control": "no-store"})
        if not (settings.hire_v2 and settings.runtime_tab):
            return JSONResponse({"error": "Not found."}, status_code=404, headers={"Cache-Control": "no-store"})
        found = await employees.load(db, session, employee_id, require_test_call=test_call_gate())
        data = await runtime.view(db, session, employee_id, settings, unpublished=bool((found or {}).get("unpublished"))) \
            if found is not None else None
        if data is None:
            return JSONResponse({"error": "No such employee in this workspace."}, status_code=404,
                                headers={"Cache-Control": "no-store"})
        return JSONResponse(runtime.to_json(data), headers={"Cache-Control": "no-store"})

    def greeting_file(context: dict) -> Path | None:
        """The published version's recorded greeting on this machine, if there is one."""
        live = context.get("live")
        stored = (live or {}).get("greeting_clip") or ""
        if not stored or recorder is None:
            return None
        root = Path(recorder.clips_dir).resolve()
        first = backend_of({"voice": context["employee"].get("voice") or {}})
        for backend in (first, "sarvam" if first == "cartesia" else "cartesia"):
            path = Path(stored.replace("{backend}", backend)).resolve()
            if path.is_relative_to(root) and path.suffix == ".wav" and path.is_file():
                if "{backend}" not in stored or backend in path.name:
                    return path
        return None

    @app.get("/employees/{employee_id}/greeting.wav")
    async def employee_greeting(request: Request, employee_id: str) -> Response:
        """The live page's greeting player: the clip callers hear first (recorded when it was published)."""
        session = await app_session(request)
        if session is None:
            return Response("Sign in first.\n", status_code=401, media_type="text/plain")
        found = await employees.load(db, session, employee_id)
        path = greeting_file(found) if found else None
        if path is None:
            return Response("No greeting recorded.\n", status_code=404, media_type="text/plain")
        return ranged(request, path.read_bytes(), "audio/wav")

    @app.post("/employees/{employee_id}/rewrite")
    async def employee_rewrite(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = back_to(employee_id, "", "script")
        instruction = fields.get("instruction", "").strip()
        if len(instruction) < 5:
            return with_error(back, "Say what to change, in a sentence.")
        found = await employees.load(db, session, employee_id, require_test_call=test_call_gate())
        if found is None:
            return refused("No such employee in this workspace.", 404)
        try:
            steps, note = await assistant.rewrite(list(found["employee"]["steps"]), instruction, meter(session))
            await employees.propose(db, session, employee_id, steps, note)
        except (NotAvailable, LimitReached, employees.Refused) as exc:
            return with_error(back, str(exc))
        return RedirectResponse(back, status_code=303)

    @app.post("/employees/{employee_id}/proposal")
    async def employee_proposal(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        await employees.settle_proposal(db, session, employee_id, fields.get("keep") == "1")
        return RedirectResponse(back_to(employee_id, "", "script"), status_code=303)

    # ------------------------------------------------------------------ a phone number (part 7d)

    def number_back(employee_id: str, fields: dict, **query: str) -> str:
        """Back to the page the card was on: the review (a draft), or the employee's tab."""
        where = fields.get("back", "")
        if where == "review":
            return back_to(employee_id, "review", **query)
        if where == "number":  # the hiring's Phone number step
            params = "&".join(f"{k}={v}" for k, v in query.items() if v)
            return f"/hire/{employee_id}/number" + (f"?{params}" if params else "")
        return back_to(employee_id, "", where if where in ("overview", "phone") else "phone", **query)

    @app.post("/employees/{employee_id}/number/request")
    async def number_request(request: Request, employee_id: str) -> Response:
        """(c) "Ask us to connect a number": kept, and we are alerted."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = number_back(employee_id, fields)
        if not settings.number_requests_on:
            return with_error(back, "Asking for a number isn't open yet.")
        try:
            name = await number_requests.ask(db, session, employee_id, fields.get("note", ""), client_ip(request))
        except employees.Refused as exc:
            return with_error(back, str(exc))
        async with db.workspace(session.workspace_id, session.user_id) as q:
            workspace = await q.one("SELECT name FROM workspaces WHERE id = %(ws)s")
        note = " ".join(fields.get("note", "").split())[:number_requests.NOTE_CHARS]
        await admin_alert("numbers", f"{workspace['name']} asked for a phone number for {name} ({employee_id[:8]})"
                                     + (f': "{note}"' if note else "")
                                     + ". Connect one with ./deploy.sh assign-number; open requests:"
                                     " ./deploy.sh numbers-admin requests")
        return RedirectResponse(number_back(employee_id, fields, requested="1"), status_code=303)

    @app.post("/employees/{employee_id}/number/cancel")
    async def number_request_cancel(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        await number_requests.cancel(db, session, employee_id, client_ip(request))
        return RedirectResponse(number_back(employee_id, fields), status_code=303)

    @app.post("/employees/{employee_id}/number/attach")
    async def number_attach(request: Request, employee_id: str) -> Response:
        """(a) "Answer calls on +91 ...": one of the workspace's free numbers, on this employee; or
        (a2) "Move it here": one another employee answers, once the owner ticked that it stops."""
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        back = number_back(employee_id, fields)
        moving = fields.get("move") == "1"
        if moving and fields.get("confirm") != "1":
            return with_error(back, "Tick that the other employee stops answering it, then move it.")
        try:
            _, moved_from = await number_requests.attach(db, session, employee_id, fields.get("number", ""),
                                                         client_ip(request), move=moving)
        except employees.Refused as exc:
            return with_error(back, str(exc))
        return RedirectResponse(number_back(employee_id, fields, attached="1", moved_from=moved_from or ""),
                                status_code=303)

    # ------------------------------------------------------------------ test calls (TEST_CALLS)

    @app.post("/employees/{employee_id}/test-call")
    async def test_call_start(request: Request, employee_id: str) -> Response:
        """The page's "Start a test call": JSON with the one-use token for the agent's socket."""
        if not settings.test_calls_on:
            return JSONResponse({"error": "Test calls are off."}, status_code=404)
        fields = await form(request)
        if fields is None:
            return JSONResponse({"error": "This page is out of date. Reload it and try again."}, status_code=403)
        session = await app_session(request)
        if session is None:
            return JSONResponse({"error": "Sign in again."}, status_code=401)
        try:
            started = await test_calls.start(db, session, employee_id, recorder=recorder, meter=meter(session))
        except employees.Refused as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        log.info("test call %s started for employee %s (at most %d s)", started.id[:8], employee_id[:8],
                 started.max_seconds)
        return JSONResponse({"id": started.id, "token": started.token, "seconds": started.max_seconds,
                             "socket": settings.test_call_socket or test_calls.PATH})

    @app.get("/employees/{employee_id}/test-calls/{call_id}")
    async def test_call_result(request: Request, employee_id: str, call_id: str) -> Response:
        """A test call's transcript, as the page shows it once the call has ended."""
        session = await app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not settings.test_calls_on:
            return refused("Not found", 404)
        found = await test_calls.one(db, session, employee_id, call_id)
        employee = await employees.load(db, session, employee_id, require_test_call=test_call_gate()) if found else None
        if found is None or employee is None:
            return refused("No such test call.", 404)
        context = {**await shell(request, session, "/employees"), "call": found, "when": leads.when,
                   "name": employee["employee"]["name"], "employee_id": employee_id}
        # test_call.js asks for the transcript alone (?part=1) to show it in the card.
        return render(request, "_test_call_result.html" if request.query_params.get("part") == "1"
                      else "test_call.html", context)

    @app.post("/employees/{employee_id}/publish")
    async def employee_publish(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        tab = fields.get("tab", "script")
        try:
            n = await employees.publish(db, session, employee_id, client_ip(request), recorder=recorder,
                                        require_test_call=test_call_gate(),
                                        meter=meter(session))
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", tab), str(exc))
        return RedirectResponse(back_to(employee_id, "", tab, published=str(n)), status_code=303)

    @app.post("/employees/{employee_id}/instructions")
    async def employee_instructions_save(request: Request, employee_id: str) -> Response:
        """The Instructions tab: this employee's own instructions, or (scope=business) the business's, shared by
        all its AI employees. Either waits as a draft until published."""
        fields = await form(request, TRAIN_FORM_BYTES)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        business = fields.get("scope") == "business"
        try:
            if fields.get("restore"):
                if business:
                    await instructions.restore_business(db, session, fields["restore"], client_ip(request))
                else:
                    await instructions.restore_employee(db, session, employee_id, fields["restore"], client_ip(request))
                changed = True
            elif business:
                changed = await instructions.save_business(db, session, fields.get("text", ""),
                                                           fields.get("summary", ""), client_ip(request))
            else:
                changed = await instructions.save_employee(db, session, employee_id, fields.get("text", ""),
                                                           fields.get("summary", ""), client_ip(request))
        except instructions.Refused as exc:
            return with_error(back_to(employee_id, "", "instructions"), str(exc))
        return RedirectResponse(back_to(employee_id, "", "instructions",
                                        ins=("business" if business else "employee") if changed else "same"),
                                status_code=303)

    @app.post("/employees/{employee_id}/status")
    async def employee_status(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        status = "paused" if fields.get("status") == "paused" else "live"
        try:
            await employees.set_status(db, session, employee_id, status, client_ip(request))
        except employees.Refused as exc:
            return with_error(back_to(employee_id, "", fields.get("tab", "script")), str(exc))
        return RedirectResponse(back_to(employee_id, "", fields.get("tab", "script")), status_code=303)

    @app.post("/employees/{employee_id}/delete")
    async def employee_delete(request: Request, employee_id: str) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            name = await employees.delete(db, session, employee_id, client_ip(request))
        except employees.Refused as exc:
            if fields.get("from") == "confirm":
                return with_error(f"/employees/{employee_id}/delete", str(exc))
            return with_error(back_to(employee_id, "", "settings"), str(exc))
        return RedirectResponse("/employees" + ("?" + urlencode({"deleted": name}) if name else ""), status_code=303)

    @app.get("/employees/{employee_id}/delete")
    async def employee_delete_page(request: Request, employee_id: str) -> Response:
        session = await editor(request)
        if isinstance(session, Response):
            return session
        try:
            found = await employees.deletion(db, session, employee_id)
        except employees.Refused:
            found = None
        if found is None:
            return refused("No such employee in this workspace.", 404)
        return render(request, "employee_delete.html", {
            **await shell(request, session, "/employees"), **found,
            "error": request.query_params.get("error", "")[:300]})

    whatsapp_web.add_routes(app, SimpleNamespace(
        db=db, settings=settings, graph=wa_graph, form=form, render=render, shell=shell, app_session=app_session,
        refused=refused, forbidden=forbidden, client_ip=client_ip))

    for path, (title, phase) in LATER.items():
        app.get(path)(later(path, title, phase))

    return app
