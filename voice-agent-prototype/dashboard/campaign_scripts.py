"""A campaign's script (Phase 10b): what its calls say and aim for, drafted, checked and practised.

    view = await campaign_scripts.view(q, campaign)                      # for the campaign's page
    error = await campaign_scripts.save(db, session, cid, fields, ip)   # the owner's form
    error = await campaign_scripts.reset(db, session, cid, ip)          # back to the kind's starting script
    error = await campaign_scripts.draft(db, session, cid, fields, assistant, meter, ip)   # with AI
    started = await campaign_scripts.practice(db, session, cid, recorder=..., meter=...)  # a browser call

The script itself (its parts, its checks, the opening and the note the agent gets) is
voice_agent/campaign_script.py, shared with the agent so both say the same thing. A practice call is
a browser test call (dashboard/test_calls.py) of the campaign's employee carrying the script and the
list's first contact, so the owner hears the opening and plays the person called. It is free, like
any test call, and counts against the same 10 minutes a day.

An AI draft (ASSISTANT=sarvam, a paid request counted like the hire screens') is checked against the
employee's facts and the owner's words: a line with a number neither has is left out, as with drafted
facts (dashboard/grounding.py).
"""

from __future__ import annotations

import json
import uuid
from datetime import date

from dashboard import activity, compose, test_calls
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.grounding import unsupported_numbers
from voice_agent import campaign_script as cs
from voice_agent import pricing
from voice_agent.outbound import CAMPAIGN_GRACE_S

# The words the owner may put in braces (21 Dec 2026): the ones voice_agent/campaign_script.py's _fill
# really fills in for each contact (test_campaign_scripts checks this list against it, so it can't
# drift), with where it fills them: the opening and the offer are filled, nothing else is. The offer
# can't hold itself, so {offer} and {offer_for} are for the opening only.
VARIABLES = (
    ("name", "The person's name from your list; “you” if the list has none.", ("opening", "offer")),
    ("business", "Your business's name, as your AI employee says it.", ("opening", "offer")),
    ("offer", "What you offer, from Key benefits; “our services” if that is empty.", ("opening",)),
    ("offer_for", "“ for ” and your offer, like “ for rooftop solar”; nothing if there is no offer.", ("opening",)),
)

MAX_FACTS = 40  # sent with an AI draft
WORDS_CHARS = 600


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def _id(campaign_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(campaign_id))
    except ValueError:
        return None


def said_date(day: date | None) -> str:
    return f"{day.day} {day:%B %Y}" if day else ""


async def _employee(q, campaign: dict) -> dict | None:
    """The campaign's employee, with what callers hear: its name, the business, its languages."""
    if not campaign.get("employee_id"):
        return None
    row = await q.one("SELECT e.id, e.name, e.business_name, e.languages, e.status, w.name AS workspace"
                      " FROM employees e JOIN workspaces w ON w.id = e.workspace_id"
                      " WHERE e.workspace_id = %(ws)s AND e.id = %(id)s", id=campaign["employee_id"])
    if row is None:
        return None
    row["business"] = compose.business_name(row, {"name": row["workspace"]})
    row["languages"] = tuple(code for code in (row["languages"] or ["en"]) if code in cs.LANGUAGES) or ("en",)
    return row


def reserve_of(prices: pricing.Pricing, script: cs.Script, voice_backend: str) -> int:
    """The most one call of this script can cost (paise): its longest call plus the minute's grace
    before the agent cuts it (voice_agent/outbound.py campaign_limit_s), at the voice's rate."""
    return pricing.call_charge(prices, script.max_minutes * 60 + CAMPAIGN_GRACE_S, voice_backend)


async def reserve(q, campaign: dict) -> int | None:
    """A campaign's reserve with its script and employee as they are now (Phase 10d); None when
    pricing.json can't be read."""
    try:
        prices = pricing.load_pricing()
    except (pricing.PricingError, OSError, ValueError):
        return None
    row = await q.one("SELECT voice FROM employees WHERE workspace_id = %(ws)s AND id = %(e)s",
                      e=campaign["employee_id"]) if campaign.get("employee_id") else None
    backend = str(((row or {}).get("voice") or {}).get("backend", ""))
    return reserve_of(prices, cs.from_json(campaign.get("script") or {}, campaign["kind"]), backend)


async def _sample(q, campaign: dict) -> cs.Contact:
    """Who a practice call plays: the list's first usable contact, or someone with no name."""
    row = await q.one("SELECT name, related_on, fields FROM campaign_contacts WHERE workspace_id = %(ws)s"
                      " AND campaign_id = %(id)s AND skipped = '' ORDER BY row_n LIMIT 1", id=campaign["id"])
    if row is None:
        return cs.Contact()
    fields = row["fields"] if isinstance(row["fields"], dict) else {}
    return cs.Contact(name=cs.spoken_name(row["name"]), related_on=said_date(row["related_on"]),
                      fields={str(k)[:40]: str(v)[:120] for k, v in list(fields.items())[:15] if v})


def script_of(campaign: dict, employee: dict | None) -> cs.Script:
    language = employee["languages"][0] if employee else "en"
    return cs.from_json(campaign.get("script") or {}, campaign["kind"], language)


async def view(q, campaign: dict) -> dict:
    """The Script card: the script (the kind's starting one until saved), the choices, and what the
    first contact would hear and what the employee is told."""
    employee = await _employee(q, campaign)
    script = script_of(campaign, employee)
    contact = await _sample(q, campaign)
    agent, business = (employee["name"], employee["business"]) if employee else ("", "your business")
    return {"script": script, "employee": employee, "contact": contact,
            "closes": cs.CLOSES, "minutes": cs.MINUTES,
            "languages": {code: cs.LANGUAGES[code] for code in (employee["languages"] if employee else ("en",))},
            "opening": cs.opening(script, contact, agent, business),
            "note": cs.note(script, contact, business, books=False),
            "limits": {"questions": cs.MAX_QUESTIONS, "objections": cs.MAX_OBJECTIONS, "rules": cs.MAX_RULES,
                       "text": cs.TEXT_CHARS, "offer": cs.OFFER_CHARS},
            "editable": campaign["status"] in ("draft", "paused"),
            "staff": await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s ORDER BY lower(name)")}


async def _editable(q, session: Session, campaign_id: str) -> tuple[dict | None, str]:
    if not can_edit(session):
        return None, "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    campaign = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE",
                           id=cid) if cid else None
    if campaign is None:
        return None, "That campaign doesn't exist."
    if campaign["status"] == "running":
        return None, "Pause the campaign before changing its script."
    if campaign["status"] in ("stopped", "finished"):
        return None, f"This campaign has {campaign['status']}: its script can't be changed."
    return campaign, ""


async def _store(q, session: Session, campaign: dict, script: cs.Script, action: str, ip: str | None) -> None:
    await q.execute("UPDATE campaigns SET script = %(script)s::jsonb WHERE workspace_id = %(ws)s AND id = %(id)s",
                    id=campaign["id"], script=json.dumps(script.as_json(), ensure_ascii=False))
    await activity.add(q, session, action, target=campaign["name"], after=cs.CLOSES[script.close], ip=ip)
    await _refresh_reserve(q, campaign["id"])


async def _refresh_reserve(q, campaign_id) -> None:
    """A started campaign's reserve follows its script and employee as they change (Phase 10d)."""
    fresh = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s", id=campaign_id)
    if fresh is None or fresh["status"] == "draft" or (paise := await reserve(q, fresh)) is None:
        return
    await q.execute("UPDATE campaigns SET reserve_paise = %(r)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                    id=campaign_id, r=paise)


async def save(db: Database, session: Session, campaign_id: str, fields, ip: str | None) -> str:
    """The owner's script, checked and saved; "" when done, else why not."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign, error = await _editable(q, session, campaign_id)
        if campaign is None:
            return error
        employee = await _employee(q, campaign)
        if "employee_id" in fields:  # the employee who makes the calls, chosen with the script
            wanted = _id(fields["employee_id"])
            employee = await _employee(q, {"employee_id": wanted}) if wanted else None
            if employee is None:
                return "Choose the AI employee who makes the calls."
        script, error = cs.from_form(fields, campaign["kind"], employee["languages"] if employee else ("en",))
        if script is None:
            return error  # nothing changed, the employee neither
        if employee is not None and employee["id"] != campaign["employee_id"]:
            await q.execute("UPDATE campaigns SET employee_id = %(emp)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            id=campaign["id"], emp=employee["id"])
            # A paused campaign's calls still waiting are made by the new employee (Phase 10c).
            await q.execute("UPDATE outbound_calls SET employee_id = %(emp)s WHERE workspace_id = %(ws)s"
                            " AND campaign_id = %(id)s AND status = 'queued'", id=campaign["id"], emp=employee["id"])
        await _store(q, session, campaign, script, "campaign.script", ip)
    return ""


async def reset(db: Database, session: Session, campaign_id: str, ip: str | None) -> str:
    """Back to the kind's starting script (campaigns.script emptied)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign, error = await _editable(q, session, campaign_id)
        if campaign is None:
            return error
        await q.execute("UPDATE campaigns SET script = '{}' WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=campaign["id"])
        await activity.add(q, session, "campaign.script", target=campaign["name"], after="Starting script", ip=ip)
        await _refresh_reserve(q, campaign["id"])
    return ""


def grounded(found: dict, start: cs.Script, sources: list[str]) -> tuple[dict, int]:
    """The AI's script with every line that has a number the sources don't left out (the opening
    goes back to the starting one); and how many were left out."""
    def ok(text: object) -> bool:
        return isinstance(text, str) and not unsupported_numbers(text, sources)

    dropped = 0
    out = {}
    opening = found.get("opening")
    out["opening"] = opening if ok(opening) and opening.strip() else start.opening
    dropped += bool(isinstance(opening, str) and opening.strip() and not ok(opening))
    for key in ("questions", "rules"):
        items = [x for x in found.get(key) or [] if isinstance(x, str)]
        out[key] = [x for x in items if ok(x)]
        dropped += len(items) - len(out[key])
    pairs = [o for o in found.get("objections") or [] if isinstance(o, dict)]
    out["objections"] = [o for o in pairs if ok(o.get("if")) and ok(o.get("say"))]
    dropped += len(pairs) - len(out["objections"])
    return out, dropped


async def draft(db: Database, session: Session, campaign_id: str, fields, assistant, meter,
                ip: str | None) -> tuple[str, int]:
    """The opening, questions, answers to concerns and rules drafted by the assistant from the goal,
    what the calls are about and the employee's facts, then saved; ("", lines left out) or (why not, 0).
    NotAvailable and LimitReached are raised for the caller to show."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign, error = await _editable(q, session, campaign_id)
        if campaign is None:
            return error, 0
        employee = await _employee(q, campaign)
        if employee is None:
            return "Choose the AI employee who makes the calls first.", 0
        facts = [r["text"] for r in await q.all(
            "SELECT text FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND enabled"
            " ORDER BY pinned DESC, position, created_at LIMIT %(n)s", id=employee["id"], n=MAX_FACTS)]
    current = script_of(campaign, employee)
    close = fields.get("close") if fields.get("close") in cs.CLOSES else current.close
    offer = cs._line(fields.get("offer"), cs.OFFER_CHARS) or current.offer
    if not offer:
        return "Say what the calls are about first: the product, offer, booking or payment.", 0
    language = fields.get("language") if fields.get("language") in employee["languages"] else current.language
    words = " ".join(str(fields.get("words") or "").split())[:WORDS_CHARS]
    start = cs.playbook(campaign["kind"], language)
    brief = {"business": employee["business"], "kind": campaign["kind"].replace("_", " "),
             "goal": cs.CLOSES[close], "offer": offer, "words": words, "language": cs.LANGUAGES[language],
             "facts": facts, "start": {**start.as_json(), "offer": offer, "close": close}}
    found = await assistant.draft_campaign(brief, meter)
    checked, dropped = grounded(found, start, [*facts, offer, words, employee["business"]])
    script = cs.from_json({**checked, "close": close, "offer": offer, "language": language,
                           "max_minutes": current.max_minutes}, campaign["kind"], language)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign, error = await _editable(q, session, campaign_id)
        if campaign is None:
            return error, 0
        await _store(q, session, campaign, script, "campaign.drafted", ip)
    return "", dropped


async def practice(db: Database, session: Session, campaign_id: str, *, recorder, meter=None) -> test_calls.Started:
    """A browser test call of the campaign's employee, opened as the campaign's calls will be, with
    the list's first contact. Refused (employees.Refused), saying why."""
    from dashboard.employees import Refused  # noqa: PLC0415 - employees is large; only this needs it

    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can practise a campaign.")
    cid = _id(campaign_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s",
                               id=cid) if cid else None
        if campaign is None:
            raise Refused("That campaign doesn't exist.")
        employee = await _employee(q, campaign)
        if employee is None:
            raise Refused("Choose the AI employee who makes the calls first.")
        script = script_of(campaign, employee)
        contact = await _sample(q, campaign)
    if not script.saved:
        raise Refused("Save the script first: say what the calls are about, then save.")
    practised = {"kind": campaign["kind"], "script": script.as_json(),
                 "contact": {"name": contact.name, "related_on": contact.related_on, "fields": contact.fields}}
    return await test_calls.start(db, session, str(employee["id"]), recorder=recorder, meter=meter,
                                  campaign=practised, campaign_id=cid, longest=script.max_minutes * 60)
