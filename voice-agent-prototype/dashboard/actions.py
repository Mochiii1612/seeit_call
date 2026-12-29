"""What an AI employee may do, whether what it needs works, and how it went (AI Employee 2.0, phase 3, 29 Dec 2026).

    view = await view(db, session, employee_id, flags, now)   # the employee's Actions tab

No new switches and no new engine: each action reads the switches that already decide it (the employee's own
settings, Calls out, Campaigns, the Pipeline's rules, its WhatsApp number, the server's flags) and the records
its runs leave (calls, leads, outbound_calls, whatsapp_messages, unanswered_questions), and links to the page
where it is changed. Each action is one of:

    on        it runs
    off       switched off by the business
    blocked   switched on, but something it needs is missing (said in `why`): it can't run
    server    not offered on this server yet (a flag such as OUTBOUND is off)

Integrations (the phone line, credit, WhatsApp, Google Calendar, the Google Sheet, team updates) are each ok,
warn, bad or none (not set up). Failures are the last 7 days' calls that gave up, messages that failed and calls
that broke, newest first, with phone numbers masked.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from voice_agent import prices
from voice_agent.booking import Hours

WINDOW_DAYS = 7
FAILURES_SHOWN = 12
LOW_CREDIT_PAISE = 5000  # ₹50: below this the AI's calls wait (pipeline_pilot.LOW_CREDIT_PAISE)


@dataclass(frozen=True)
class Flags:
    credits_on: bool
    whatsapp_on: bool
    outbound_on: bool
    google_on: bool
    calls_out_on: bool
    campaigns_on: bool


def _uuid(raw) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _action(key: str, title: str, what: str, state: str, href: str, *, why: str = "", last_at=None,
            runs: int | None = None, fails: int | None = None, scope: str = "", link: str = "Settings") -> dict:
    return {"key": key, "title": title, "what": what, "state": state, "why": why, "href": href, "link": link,
            "last_at": last_at, "runs": runs, "fails": fails, "scope": scope}


async def view(db: Database, session: Session, employee_id: str, flags: Flags, now: datetime) -> dict | None:
    """Everything the Actions tab shows; None if the employee is not in this workspace."""
    eid = _uuid(employee_id)
    if eid is None:
        return None
    since = now - timedelta(days=WINDOW_DAYS)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        e = await q.one("SELECT id, name, status, live_version_id, unknown_action, booking, price_policy, hire_step"
                        " FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
        if e is None:
            return None
        ws = await q.one("SELECT pipeline, pipeline_rules, price_policy FROM workspaces WHERE id = %(ws)s")
        number = await q.one("SELECT e164, rent_due_since, rent_paid_until FROM phone_numbers WHERE workspace_id = %(ws)s"
                             " AND employee_id = %(id)s AND status = 'active' ORDER BY created_at LIMIT 1", id=eid)
        calls = await q.one(
            "SELECT max(started_at) FILTER (WHERE direction = 'inbound') AS last_in,"
            " count(*) FILTER (WHERE direction = 'inbound' AND started_at >= %(since)s) AS in_7d,"
            " count(*) FILTER (WHERE failure <> '' AND started_at >= %(since)s) AS broke_7d"
            " FROM calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid, since=since)
        booked = await q.one(
            "SELECT max(l.created_at) AS last, count(*) FILTER (WHERE l.created_at >= %(since)s) AS n FROM leads l"
            " WHERE l.workspace_id = %(ws)s AND l.employee_id = %(id)s AND l.outcome = 'booked'", id=eid, since=since)
        messages = await q.one(
            "SELECT max(created_at) AS last, count(*) FILTER (WHERE created_at >= %(since)s) AS n FROM leads"
            " WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND outcome = 'call_back'", id=eid, since=since)
        callout = await q.one("SELECT callbacks_on, reminders_on FROM callout_settings WHERE workspace_id = %(ws)s")
        outbound = {r["purpose"]: r for r in await q.all(
            "SELECT purpose, greatest(max(last_try_at), max(closed_at)) AS last,"
            " count(*) FILTER (WHERE status = 'done' AND closed_at >= %(since)s) AS done,"
            " count(*) FILTER (WHERE status = 'gave_up' AND closed_at >= %(since)s) AS gave_up,"
            " count(*) FILTER (WHERE status IN ('queued', 'calling')) AS waiting"
            " FROM outbound_calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s GROUP BY purpose",
            id=eid, since=since)}
        campaigns = await q.one(
            "SELECT count(*) AS n, count(*) FILTER (WHERE status = 'running') AS running FROM campaigns"
            " WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
        runs = await q.one("SELECT count(*) FILTER (WHERE state = 'running') AS running FROM pipeline_runs"
                           " WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
        wa = await q.one("SELECT id, display_number, verified_name, ai_on, status, status_note FROM whatsapp_numbers"
                         " WHERE workspace_id = %(ws)s AND employee_id = %(id)s ORDER BY created_at LIMIT 1", id=eid)
        wa_sent = await q.one(
            "SELECT max(m.at) AS last, count(*) FILTER (WHERE m.at >= %(since)s AND m.status <> 'failed') AS n,"
            " count(*) FILTER (WHERE m.at >= %(since)s AND m.status = 'failed') AS failed"
            " FROM whatsapp_messages m JOIN whatsapp_chats c ON c.workspace_id = m.workspace_id AND c.id = m.chat_id"
            " WHERE m.workspace_id = %(ws)s AND c.number_id = %(n)s AND m.direction = 'out' AND m.author = 'ai'",
            n=wa["id"] if wa else None, since=since)
        calendar = await q.one("SELECT google_email, status, problem, synced_at FROM calendar_connections"
                               " WHERE workspace_id = %(ws)s")
        sheet = await q.one("SELECT status, problem, synced_at FROM pipeline_sheets WHERE workspace_id = %(ws)s") \
            if ws["pipeline"] else None
        team = await q.one("SELECT on_, recipients FROM pipeline_team_settings WHERE workspace_id = %(ws)s") \
            if ws["pipeline"] else None
        credit = (await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger"
                              " WHERE workspace_id = %(ws)s"))["paise"] if flags.credits_on else None
        price_asked = (await q.one(
            "SELECT count(*) AS n, max(created_at) AS last FROM unanswered_questions WHERE workspace_id = %(ws)s"
            " AND employee_id = %(id)s AND kind = 'price' AND NOT dismissed AND resolved_fact_id IS NULL", id=eid))
        gave_up = await q.all(
            "SELECT purpose, to_number, result, hangup_cause, closed_at AS at FROM outbound_calls"
            " WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND status = 'gave_up' AND closed_at >= %(since)s"
            " ORDER BY closed_at DESC LIMIT %(n)s", id=eid, since=since, n=FAILURES_SHOWN)
        wa_failed = await q.all(
            "SELECT c.phone, m.error, m.template, m.at FROM whatsapp_messages m"
            " JOIN whatsapp_chats c ON c.workspace_id = m.workspace_id AND c.id = m.chat_id"
            " WHERE m.workspace_id = %(ws)s AND c.number_id = %(n)s AND m.direction = 'out' AND m.status = 'failed'"
            " AND m.at >= %(since)s ORDER BY m.at DESC LIMIT %(lim)s",
            n=wa["id"] if wa else None, since=since, lim=FAILURES_SHOWN)
        broke = await q.all(
            "SELECT id, from_number, failure, started_at AS at FROM calls WHERE workspace_id = %(ws)s"
            " AND employee_id = %(id)s AND failure <> '' AND started_at >= %(since)s ORDER BY started_at DESC"
            " LIMIT %(n)s", id=eid, since=since, n=FAILURES_SHOWN)

    tab = f"/employees/{eid}"
    published = e["live_version_id"] is not None and e["hire_step"] == "done"
    paused = e["status"] == "paused"
    no_credit = credit is not None and credit < LOW_CREDIT_PAISE
    actions = []

    # Answering its number
    if not published:
        state, why = "blocked", "Not published yet"
    elif paused:
        state, why = "off", "Paused"
    elif number is None:
        state, why = "blocked", "No phone number"
    elif number["rent_due_since"] is not None:
        state, why = "on", "The number's rent is due: pay it or the number is released"
    else:
        state, why = "on", ""
    actions.append(_action(
        "answer", "Answer calls", f"Picks up calls to {number['e164'] if number else 'its number'}, around the clock.",
        state, f"{tab}?tab=overview", why=why, last_at=calls["last_in"], runs=calls["in_7d"], fails=calls["broke_7d"],
        link="Overview"))

    # Taking a message when its facts don't answer
    on = (e["unknown_action"] or "confirm") == "message"
    actions.append(_action(
        "message", "Take a message", "When it doesn't know an answer, it takes the caller's details for your team to "
        "call back, instead of guessing.", "on" if on else "off", f"{tab}?tab=behaviour",
        why="" if on else "It says it will check and confirm instead", last_at=messages["last"], runs=messages["n"],
        link="Call settings"))

    # Booking on the call
    hours = Hours.from_json(e["booking"])
    actions.append(_action(
        "book", "Book appointments on the call", "Offers free times and books one while the caller is on the line"
        + (f" ({hours.summary()})." if hours.on else "."), "on" if hours.on else "off", f"{tab}?tab=behaviour#booking",
        why="" if hours.on else "Booking hours are off", last_at=booked["last"], runs=booked["n"], link="Booking hours"))

    # Calling back people who asked
    def outbound_action(key: str, purpose: str, title: str, what: str, switched: bool | None, href: str,
                        link: str, scope: str = "For all your AI employees") -> dict:
        row = outbound.get(purpose) or {}
        if not (flags.outbound_on and flags.calls_out_on):
            state, why = "server", "Calls out aren't on for this server yet"
        elif not switched:
            state, why = "off", ""
        elif no_credit:
            state, why = "blocked", "Credit is below ₹50: calls wait until you add credit"
        elif not published or paused:
            state, why = "blocked", "Paused" if paused else "Not published yet"
        else:
            state, why = "on", ""
        return _action(key, title, what, state, href, why=why, last_at=row.get("last"),
                       runs=row.get("done", 0), fails=row.get("gave_up", 0), scope=scope, link=link)

    actions.append(outbound_action(
        "callbacks", "callback", "Call back callers who asked",
        "Rings back people who asked for a call at a time they chose, within your calling hours.",
        bool(callout and callout["callbacks_on"]), "/calls-out", "Calls out"))
    actions.append(outbound_action(
        "reminders", "reminder", "Remind booked callers",
        "Calls the day before an appointment to remind them, and notes if they can't come.",
        bool(callout and callout["reminders_on"]), "/calls-out", "Calls out"))
    if flags.campaigns_on:
        a = outbound_action("campaigns", "campaign", "Campaign calls", "Calls the people on a list you upload, with "
                            "the campaign's script.", campaigns["n"] > 0, "/calls-out/campaigns", "Campaigns", scope="")
        if a["state"] == "off":
            a["why"] = "No campaign uses this employee"
        elif a["state"] == "on":
            a["why"] = (f"{campaigns['running']} campaign{'' if campaigns['running'] == 1 else 's'} running"
                        if campaigns["running"] else "No campaign running now")
        actions.append(a)
    if ws["pipeline"]:
        rules = ws["pipeline_rules"] or {}
        a = outbound_action("pipeline", "pipeline", "Pipeline calls", "Calls the people in your Pipeline lists and "
                            "follows up after each call, by your rules.", any(v is not False for v in rules.values())
                            or not rules, "/pipeline/calls", "Pipeline rules", scope="")
        if a["state"] == "on" and runs["running"]:
            a["why"] = f"{runs['running']} list{'' if runs['running'] == 1 else 's'} being called now"
        actions.append(a)

    # WhatsApp
    if not flags.whatsapp_on:
        state, why = "server", "WhatsApp isn't on for this server yet"
    elif wa is None:
        state, why = "off", "No WhatsApp number is linked to this employee"
    elif wa["status"] != "connected":
        state, why = "blocked", wa["status_note"] or "The WhatsApp number isn't connected"
    elif not wa["ai_on"]:
        state, why = "off", "AI replies are switched off"
    else:
        state, why = "on", ""
    actions.append(_action(
        "whatsapp", "Reply on WhatsApp", "Answers messages to "
        + (wa["display_number"] if wa else "your WhatsApp number") + " from what it knows, and hands over to your team.",
        state, "/whatsapp", why=why, last_at=wa_sent["last"], runs=wa_sent["n"], fails=wa_sent["failed"],
        link="WhatsApp"))

    # Price questions for the team (phase 2)
    policy = prices.policy_of(e["price_policy"], ws["price_policy"])
    actions.append(_action(
        "prices", "Pass price questions to your team", "Never says a price; notes each caller who asks, for your team "
        "to call back.", "on" if policy == "team" else "off", f"{tab}?tab=knowledge#prices",
        why="" if policy == "team" else f"It talks about prices itself: {prices.NAMES[policy].lower()}",
        last_at=price_asked["last"] if policy == "team" else None,
        runs=price_asked["n"] if policy == "team" else None, link="Prices"))

    # What it needs
    integrations = []
    if number is None:
        integrations.append({"key": "line", "name": "Phone line", "state": "warn", "text": "No number yet: callers can't reach it",
                             "href": f"{tab}?tab=behaviour#phone-number"})
    else:
        integrations.append({"key": "line", "name": "Phone line", "state": "warn" if number["rent_due_since"] else "ok",
                             "text": number["e164"] + (": rent due" if number["rent_due_since"] else ""),
                             "href": "/numbers"})
    if credit is not None:
        integrations.append({"key": "credit", "name": "Credit for calls", "state": "bad" if no_credit else "ok",
                             "text": f"₹{credit / 100:,.2f}" + (": calls wait below ₹50" if no_credit else ""),
                             "href": "/billing"})
    if flags.whatsapp_on:
        integrations.append({"key": "whatsapp", "name": "WhatsApp",
                             "state": "none" if wa is None else "ok" if wa["status"] == "connected" else "bad",
                             "text": "Not linked to this employee" if wa is None else
                             f"{wa['verified_name'] or wa['display_number']}" + (
                                 "" if wa["status"] == "connected" else f": {wa['status_note'] or wa['status']}"),
                             "href": "/whatsapp"})
    if flags.google_on:
        integrations.append({"key": "calendar", "name": "Google Calendar",
                             "state": "none" if calendar is None else "ok" if calendar["status"] == "connected" else "bad",
                             "text": "Not connected (optional: bookings show on Callvilo's Calendar)" if calendar is None
                             else (calendar["google_email"] or "Connected") if calendar["status"] == "connected"
                             else calendar["problem"] or "Needs connecting again", "href": "/settings#calendar"})
        if ws["pipeline"]:
            integrations.append({"key": "sheet", "name": "Google Sheet",
                                 "state": "none" if sheet is None else "ok" if sheet["status"] == "connected" else "bad",
                                 "text": "Not connected (optional)" if sheet is None else "Connected"
                                 if sheet["status"] == "connected" else sheet["problem"] or "Needs connecting again",
                                 "href": "/pipeline#sheet"})
    if ws["pipeline"]:
        recipients = len((team or {}).get("recipients") or [])
        integrations.append({"key": "team", "name": "Team updates on WhatsApp",
                             "state": "ok" if team and team["on_"] else "none",
                             "text": f"On, to {recipients} team member{'' if recipients == 1 else 's'}"
                             if team and team["on_"] else "Off", "href": "/pipeline/whatsapp#team"})

    # What went wrong
    labels = {"callback": "Call-back", "reminder": "Reminder", "campaign": "Campaign call", "pipeline": "Pipeline call"}
    failures = [{"at": r["at"], "what": f"{labels.get(r['purpose'], 'Call')} to {mask(r['to_number'])} gave up",
                 "why": r["result"] or r["hangup_cause"] or "", "href": "/calls-out"} for r in gave_up]
    failures += [{"at": r["at"], "what": f"WhatsApp to {mask(r['phone'])} failed"
                  + (f" ({r['template']})" if r["template"] else ""), "why": r["error"] or "", "href": "/whatsapp"}
                 for r in wa_failed]
    failures += [{"at": r["at"], "what": f"Call from {mask(r['from_number'])} broke off", "why": r["failure"],
                  "href": f"/conversations/{r['id']}"} for r in broke]
    failures.sort(key=lambda f: f["at"], reverse=True)

    return {
        "actions": actions, "integrations": integrations, "failures": failures[:FAILURES_SHOWN],
        "on": sum(1 for a in actions if a["state"] == "on"),
        "blocked": sum(1 for a in actions if a["state"] == "blocked"),
        "problems": sum(1 for i in integrations if i["state"] == "bad"), "window": WINDOW_DAYS,
    }
