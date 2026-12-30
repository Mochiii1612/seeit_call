"""Which facts reach calls, and how healthy an employee's knowledge is (29 Dec 2026, AI Employee 2.0 phase 2;
migrations/0076).

    state = fact_state(fact, policy, today)     # "" on calls, "off", "expired", "price" (left out: never says prices)
                                                # or "unapproved" (from a document not approved, phase 5)
    facts = on_calls(facts, policy, today)      # what a publish freezes into the version (dashboard/employees.py)
    card = health(facts, sources, questions, policy, today)   # the Knowledge tab's Knowledge health card

A fact reaches calls when it is switched on, its "valid until" day has not passed (India time), and, for an
employee that never says a price (voice_agent/prices.py "team"), it states no price. The Knowledge tab, the
Instructions tab's preview and the publish all use on_calls(), so what the owner sees is what callers get.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from voice_agent import prices

INDIA = ZoneInfo("Asia/Kolkata")
EXPIRING_DAYS = 14   # "valid until" this close: the card says it is about to go
CHECK_AGAIN_DAYS = 180  # a fact checked longer ago than this counts as not checked
STALE_SITE_DAYS = 90
CORE_TOPICS = (("services", "what you offer"), ("hours", "your opening hours"), ("location", "where you are"))

# A fact's topic, as the owner picks it (drafting.TOPICS plus two more for phase 2).
TOPICS = {"": "No topic", "services": "Services", "prices": "Prices", "hours": "Hours", "location": "Location",
          "contact": "Contact", "policies": "Policies", "faq": "FAQ", "other": "Other"}


def today() -> date:
    return datetime.now(INDIA).date()


def fact_state(fact: dict, policy: str, on: date, unapproved: frozenset | set = frozenset()) -> str:
    """Why a fact is left out of calls, or "" when it is on them. `unapproved`: the ids of documents not approved
    (phase 5): the facts read from one stay off calls."""
    if not fact.get("enabled", True):
        return "off"
    if fact.get("source_id") is not None and fact["source_id"] in unapproved:
        return "unapproved"
    if fact.get("expires_on") is not None and fact["expires_on"] < on:
        return "expired"
    if policy == "team" and prices.is_price_fact(fact.get("topic") or "", fact.get("text") or ""):
        return "price"
    return ""


def on_calls(facts: list[dict], policy: str, on: date, unapproved: frozenset | set = frozenset()) -> list[dict]:
    return [f for f in facts if not fact_state(f, policy, on, unapproved)]


def unapproved_ids(sources: list[dict], gone_live: bool) -> frozenset:
    """The documents whose facts stay off calls: uploaded files, read, not approved, of an employee that has gone
    live (before its first go-live the owner reviews every fact while hiring, and going live approves them)."""
    if not gone_live:
        return frozenset()
    return frozenset(s["id"] for s in sources if s.get("kind") == "file" and s.get("approved_at") is None)


def _checked(fact: dict, now: datetime) -> bool:
    return fact.get("verified_at") is not None and now - fact["verified_at"] <= timedelta(days=CHECK_AGAIN_DAYS)


def health(facts: list[dict], sources: list[dict], questions: int, price_questions: int, policy: str,
           on: date, now: datetime, eid, unapproved: frozenset | set = frozenset()) -> dict:
    """The Knowledge health card: {"items": [{"key", "tone" ok|warn|bad, "text", "href"}], "todo": n, "used": n}."""
    tab = f"/employees/{eid}?tab=knowledge"
    used = on_calls(facts, policy, on, unapproved)
    states = [fact_state(f, policy, on, unapproved) for f in facts]
    expired = states.count("expired")
    hidden = states.count("price")
    expiring = sum(1 for f, s in zip(facts, states) if not s and f.get("expires_on") is not None
                   and f["expires_on"] <= on + timedelta(days=EXPIRING_DAYS))
    unchecked = sum(1 for f in used if not _checked(f, now))
    flagged = sum(1 for f in used if f.get("flagged"))
    items = [{"key": "used", "tone": "ok" if used else "bad",
              "text": (f"{len(used)} of {len(facts)} facts reach calls" if facts else "No facts yet: callers' questions "
                       "go unanswered"), "href": f"{tab}#facts"}]
    if flagged:
        items.append({"key": "flagged", "tone": "warn", "href": f"{tab}#facts",
                      "text": f"{flagged} fact{'' if flagged == 1 else 's'} to check: a promise or a claim callers may hold you to"})
    if unchecked:
        items.append({"key": "unchecked", "tone": "warn", "href": f"{tab}#facts",
                      "text": f"{unchecked} fact{'' if unchecked == 1 else 's'} not marked checked"
                              + (f" in the last {CHECK_AGAIN_DAYS // 30} months" if any(f.get('verified_at') for f in used) else "")})
    if expired:
        items.append({"key": "expired", "tone": "bad", "href": f"{tab}#facts",
                      "text": f"{expired} fact{'' if expired == 1 else 's'} past {'its' if expired == 1 else 'their'} "
                              "valid-until date: left out of calls"})
    if expiring:
        items.append({"key": "expiring", "tone": "warn", "href": f"{tab}#facts",
                      "text": f"{expiring} fact{'' if expiring == 1 else 's'} expire{'s' if expiring == 1 else ''} "
                              f"in the next {EXPIRING_DAYS} days"})
    if hidden:
        items.append({"key": "price", "tone": "ok", "href": f"{tab}#prices",
                      "text": f"{hidden} fact{'' if hidden == 1 else 's'} with prices kept off calls (your price rule)"})
    docs = sum(1 for src in sources if src.get("id") in unapproved and src.get("status") == "ready")
    if docs:
        held = states.count("unapproved")
        items.append({"key": "documents", "tone": "warn", "href": f"{tab}#documents",
                      "text": f"{docs} document{'' if docs == 1 else 's'} not approved: "
                              f"{held} fact{'' if held == 1 else 's'} from {'it' if docs == 1 else 'them'} kept off calls"})
    if questions:
        items.append({"key": "questions", "tone": "warn", "href": f"{tab}#needs",
                      "text": f"{questions} question{'' if questions == 1 else 's'} from calls with no answer yet"})
    if price_questions:
        items.append({"key": "price_questions", "tone": "warn", "href": f"{tab}#needs",
                      "text": f"{price_questions} caller{'' if price_questions == 1 else 's'} asked the price: "
                              "for your team to call back"})
    topics = {(f.get("topic") or "") for f in used}
    missing = [words for key, words in CORE_TOPICS if key not in topics]
    if used and missing and len(missing) < len(CORE_TOPICS):
        items.append({"key": "topics", "tone": "warn", "href": f"{tab}#facts",
                      "text": "No fact filed under " + " or ".join(missing)})
    website = next((s for s in sources if s["kind"] == "website"), None)
    if website is not None:
        if website["status"] == "failed":
            items.append({"key": "website", "tone": "bad", "href": f"{tab}#website-heading",
                          "text": "The website couldn't be read: " + (website.get("error") or "try again")})
        elif website.get("fetched_at") and now - website["fetched_at"] > timedelta(days=STALE_SITE_DAYS):
            days = (now - website["fetched_at"]).days
            items.append({"key": "website", "tone": "warn", "href": f"{tab}#website-heading",
                          "text": f"Website last read {days} days ago: read it again if it changed"})
    todo = sum(1 for i in items if i["tone"] != "ok")
    return {"items": items, "todo": todo, "used": len(used)}
