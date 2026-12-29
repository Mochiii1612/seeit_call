"""Team WhatsApp updates (29 Dec 2026, the Live Campaign Monitor's phase 5; migrations/0074).

The team's own WhatsApp numbers hear how the calling goes, from the records only (the Live page's figures):
when a run starts, every N people called, when someone books (counselling confirmed, a meeting booked, an
admission confirmed), when a call ends interested, when a run is paused, held back by a low calling balance,
completed or stopped, and once a day at the time the owner picks.

WhatsApp's business API can't post into groups, so each update goes to each chosen member's own phone (at most
5), as one approved message: TEAM_UPDATE, a UTILITY template the owner sends Meta for review from the Pipeline's
WhatsApp page. Until Meta approves it nothing is sent, and nothing piles up: only what happened since the updates
were switched on and in the last FRESH is reported.

Each update to each member is written once before it is sent (pipeline_team_updates, unique by what set it off
and its key), so a restart or a second dashboard never sends it twice. WhatsApp's status webhook moves it on
(sent, delivered, read, failed: dashboard/whatsapp.py). At most MAX_A_DAY to one number a day.

    view = await settings_view(db, session)
    await save(db, session, fields, ip)
    sent, refused = await submit_template(db, graph, secret, session, base_url, ip)
    n = await send_test(db, graph, secret, session, ip)
    lines = await once(db, graph, secret, now, held_why)     # the worker (dashboard/web.py pipeline_forever)
"""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from dashboard import activity, pipeline, pipeline_bookings, pipeline_live, pipeline_whatsapp
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from dashboard.whatsapp_api import MetaError, unseal

Refused = pipeline.Refused

TEAM_UPDATE = pipeline_whatsapp.Template(
    "callvilo_team_update", "UTILITY",
    "Hello {{1}}, here is your {{2}} calling update: {{3}}.\n\nCalls: {{4}}\nWhatsApp: {{5}}\nBookings: {{6}}\n\n"
    "These figures come from your Callvilo records. This is an automatic update, please don't reply to it.",
    example=("Parthiv", "MayInKrish", "calling started on the Students list (40 people)",
             "12 of 40 done: 9 talked, 3 not reached, 28 waiting; 4 interested",
             "9 sent: 7 delivered, 5 read, 0 failed", "2 counselling, 1 meeting, 0 admissions"),
    shown=("[their name]", "", "[what happened]", "[the calls]", "[the WhatsApps]", "[the bookings]"),
    tokens=("name", "business", "event", "calls", "whatsapp", "bookings"))

TRIGGERS = {"started": "Calling started", "progress": "Progress", "booking": "A booking",
            "hot_lead": "An interested caller", "paused": "Calling paused", "held": "Calls held back",
            "completed": "Calling completed", "stopped": "Calling stopped", "daily": "Daily summary",
            "test": "Test"}
SWITCHES = (("on_start", "When a run starts"),
            ("on_booking", "When someone books: counselling confirmed, a meeting booked, an admission confirmed"),
            ("on_hot_lead", "When a call ends interested"),
            ("on_pause", "When a run is paused"),
            ("on_held", "When calls are held back by a low calling balance (once a day per run)"),
            ("on_end", "When a run is completed or stopped"))
MAX_RECIPIENTS = 5
MAX_A_DAY = 40  # updates to one number in a day
FRESH = timedelta(hours=2)  # older events aren't reported (the template was under review, the number was off)
SEND_AT_ONCE = 20
EVERY_S = 60
RECENT_SHOWN = 12
VALUE_MAX = 240
BOOKED = (("counselling", "confirmed"), ("meeting", "booked"), ("admission", "confirmed"))
NOT_HOT = re.compile(r"\b(low|medium|moderate|not)\b", re.I)
SHEETS = {"students": "Students", "colleges": "Colleges"}
STATE = {"sending": ("Being sent", "info"), "sent": ("Sent", "info"), "delivered": ("Delivered", "ok"),
         "read": ("Read", "ok"), "failed": ("Failed", "no")}
ORDER = ("sending", "sent", "delivered", "read")


def clean(value: object) -> str:
    """A template value: one line (Meta refuses new lines, tabs and runs of spaces in one), clipped."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return (text[:VALUE_MAX - 1] + "…") if len(text) > VALUE_MAX else (text or "—")


def first_name(name: str) -> str:
    words = (name or "").split()
    return words[0][:60] if words else "there"


def _when(at: datetime, tz: ZoneInfo) -> str:
    local = at.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b}, {local.hour % 12 or 12}:{local.minute:02d} " \
           f"{'am' if local.hour < 12 else 'pm'}"


# ------------------------------------------------------------------ the figures, in words


def run_lines(v: dict) -> tuple[str, str, str]:
    """(calls, WhatsApp, bookings) of a run, from the Live page's own figures."""
    f, wa, b = v["figures"], v["wa"]["counts"], v["booked"]
    calls = (f"{f['done']} of {f['total']} done: {f['talked']} talked, {f['not_reached']} not reached, "
             f"{f['remaining']} waiting; {f['interested']} interested, {f['deciding']} deciding, "
             f"{f['callbacks']} to call back, {f['not_interested']} not interested")
    whats = (f"{wa['attempted']} sent or due: {wa['delivered']} delivered, {wa['read']} read, {wa['sent']} not "
             f"delivered yet, {wa['failed']} failed, {wa['pending']} waiting")
    books = (f"{b['counselling']} counselling, {b['meetings']} meetings, {b['admissions']} admissions confirmed"
             + (f", {b['in_progress']} in progress" if b["in_progress"] else ""))
    return calls, whats, books


async def day_lines(q, start: datetime) -> tuple[str, str, str]:
    """(calls, WhatsApp, bookings) since `start` (the day's), across the workspace. In its transaction."""
    c = await q.one(
        "SELECT count(*) FILTER (WHERE status = 'talked') AS talked, count(*) FILTER (WHERE status = 'short') AS short,"
        " count(*) FILTER (WHERE status IN ('no_answer', 'busy', 'invalid', 'failed')) AS missed,"
        " count(*) FILTER (WHERE outcome = 'interested') AS interested,"
        " count(*) FILTER (WHERE outcome IN ('needs_counselling', 'callback_requested')) AS deciding,"
        " count(*) FILTER (WHERE outcome = 'not_interested') AS no"
        " FROM pipeline_call_outcomes WHERE workspace_id = %(ws)s AND started_at >= %(s)s", s=start)
    w = await q.one(
        "SELECT count(*) AS n, count(*) FILTER (WHERE m.status IN ('delivered', 'read')) AS delivered,"
        " count(*) FILTER (WHERE m.status = 'read') AS read, count(*) FILTER (WHERE m.status = 'failed') AS failed"
        " FROM whatsapp_messages m JOIN whatsapp_chats c ON c.id = m.chat_id AND c.workspace_id = m.workspace_id"
        " WHERE m.workspace_id = %(ws)s AND m.direction = 'out' AND m.author = 'ai' AND m.at >= %(s)s"
        " AND EXISTS (SELECT 1 FROM pipeline_people p WHERE p.workspace_id = m.workspace_id AND p.phone = c.phone)",
        s=start)
    b = {(r["track"], r["status"]): r["n"] for r in await q.all(
        "SELECT track, status, count(*) AS n FROM pipeline_bookings WHERE workspace_id = %(ws)s"
        " AND updated_at >= %(s)s GROUP BY track, status", s=start)}
    calls = (f"{c['talked'] + c['short'] + c['missed']} today: {c['talked']} talked, {c['short']} short, "
             f"{c['missed']} not reached; {c['interested']} interested, {c['deciding']} deciding, "
             f"{c['no']} not interested")
    whats = f"{w['n']} sent today: {w['delivered']} delivered, {w['read']} read, {w['failed']} failed"
    books = (f"{b.get(('counselling', 'confirmed'), 0)} counselling confirmed, {b.get(('meeting', 'booked'), 0)} "
             f"meetings booked, {b.get(('admission', 'confirmed'), 0)} admissions confirmed today")
    return calls, whats, books


# ------------------------------------------------------------------ the settings


DEFAULTS = {"on_": False, "recipients": [], "on_start": True, "every_n": 25, "on_booking": True, "on_hot_lead": True,
            "on_pause": True, "on_held": True, "on_end": True, "daily_at": None, "since": None,
            "updated_by_name": "", "updated_at": None}


async def _settings(q) -> dict:
    row = await q.one("SELECT * FROM pipeline_team_settings WHERE workspace_id = %(ws)s")
    return dict(row) if row else dict(DEFAULTS)


async def _members(q) -> list[dict]:
    return await q.all("SELECT u.id, u.name, u.phone, m.role FROM memberships m JOIN users u ON u.id = m.user_id"
                       " WHERE m.workspace_id = %(ws)s ORDER BY (m.role = 'owner') DESC, u.name, u.created_at")


async def settings_view(db: Database, session: Session) -> dict:
    """The Team updates section of the Pipeline's WhatsApp page."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        s = await _settings(q)
        members = await _members(q)
        number = await pipeline_whatsapp._number(q)
        version = await q.one(
            "SELECT status, reason, submitted_at FROM pipeline_templates WHERE workspace_id = %(ws)s"
            " AND number_id = %(n)s AND base = %(b)s AND language = %(l)s ORDER BY version DESC LIMIT 1",
            n=number["id"] if number else None, b=TEAM_UPDATE.name, l=pipeline_whatsapp.LANGUAGE)
        recent = await q.all(
            "SELECT u.trigger, u.headline, u.phone, u.status, u.error, u.created_at, us.name"
            " FROM pipeline_team_updates u LEFT JOIN users us ON us.id = u.user_id"
            " WHERE u.workspace_id = %(ws)s ORDER BY u.created_at DESC LIMIT %(n)s", n=RECENT_SHOWN)
    chosen = {str(r) for r in s["recipients"]}
    sample = pipeline_whatsapp.filled(TEAM_UPDATE, TEAM_UPDATE.example)
    state = (version or {}).get("status") or ""
    return {"team": {
        "on": s["on_"], "every_n": s["every_n"], "daily_at": s["daily_at"].strftime("%H:%M") if s["daily_at"] else "",
        "switches": [{"key": k, "label": label, "on": s[k]} for k, label in SWITCHES],
        "members": [{"id": str(m["id"]), "name": m["name"] or "A member", "role": m["role"],
                     "phone": mask(m["phone"]) if m["phone"] else "", "has_phone": bool(m["phone"]),
                     "chosen": str(m["id"]) in chosen} for m in members],
        "chosen": len(chosen), "max": MAX_RECIPIENTS, "number": bool(number), "template": version,
        "approved": state == "APPROVED", "state": state.replace("_", " ").capitalize() if state else "",
        "sample": sample, "updated_by": s["updated_by_name"], "updated_at": s["updated_at"],
        "recent": [{"trigger": TRIGGERS.get(r["trigger"], r["trigger"]), "headline": r["headline"],
                    "who": r["name"] or mask(r["phone"]), "state": STATE.get(r["status"], (r["status"], "info"))[0],
                    "tone": STATE.get(r["status"], (r["status"], "info"))[1], "error": r["error"],
                    "at": r["created_at"].astimezone(tz)} for r in recent],
        "can_edit": pipeline.can_edit(session)}}


async def save(db: Database, session: Session, fields: dict, ip: str | None) -> None:
    """The owner's choices: on or off, who gets them, what sets one off, every how many, the daily time."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the team updates.")
    on = bool(fields.get("on"))
    raw_n = (fields.get("every_n") or "0").strip()
    if not raw_n.isdigit() or int(raw_n) > 1000:
        raise Refused("Every how many people: a whole number from 0 (never) to 1000.")
    daily = (fields.get("daily_at") or "").strip()
    try:
        daily_at = time.fromisoformat(daily) if daily else None
    except ValueError:
        raise Refused("The daily summary's time isn't a time.") from None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        members = await _members(q)
        chosen = [m for m in members if fields.get(f"to_{m['id']}")]
        if len(chosen) > MAX_RECIPIENTS:
            raise Refused(f"Choose at most {MAX_RECIPIENTS} people.")
        if any(not m["phone"] for m in chosen):
            raise Refused("Someone chosen has no phone number on their sign-in, so WhatsApp can't reach them.")
        if on and not chosen:
            raise Refused("Choose who gets the updates first.")
        before = await _settings(q)
        switches = {k: bool(fields.get(k)) for k, _ in SWITCHES}
        await q.execute(
            "INSERT INTO pipeline_team_settings (workspace_id, on_, recipients, on_start, every_n, on_booking,"
            " on_hot_lead, on_pause, on_held, on_end, daily_at, since, updated_by_name, updated_at)"
            " VALUES (%(ws)s, %(on)s, %(r)s, %(on_start)s, %(n)s, %(on_booking)s, %(on_hot_lead)s, %(on_pause)s,"
            " %(on_held)s, %(on_end)s, %(daily)s, CASE WHEN %(on)s THEN now() END, %(by)s, now())"
            " ON CONFLICT (workspace_id) DO UPDATE SET on_ = EXCLUDED.on_, recipients = EXCLUDED.recipients,"
            " on_start = EXCLUDED.on_start, every_n = EXCLUDED.every_n, on_booking = EXCLUDED.on_booking,"
            " on_hot_lead = EXCLUDED.on_hot_lead, on_pause = EXCLUDED.on_pause, on_held = EXCLUDED.on_held,"
            " on_end = EXCLUDED.on_end, daily_at = EXCLUDED.daily_at,"
            # switched on now: only what happens from now on is reported
            " since = CASE WHEN EXCLUDED.on_ AND NOT pipeline_team_settings.on_ THEN now()"
            "              ELSE pipeline_team_settings.since END,"
            " updated_by_name = EXCLUDED.updated_by_name, updated_at = now()",
            on=on, r=[m["id"] for m in chosen], n=int(raw_n), daily=daily_at, by=(session.name or "")[:120],
            **switches)
        what = "off" if not on else f"on, to {len(chosen)} " + ("person" if len(chosen) == 1 else "people")
        await activity.add(q, session, "pipeline.team_updates", target="Team updates on WhatsApp",
                           before="on" if before["on_"] else "off", after=what, ip=ip)


async def submit_template(db: Database, graph, secret: bytes, session: Session, base_url: str,
                          ip: str | None) -> str:
    """Sends Meta the team update for review (once per number); its status as Meta gave it."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can send the message for review.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        number = await pipeline_whatsapp._number(q)
        if number is None:
            raise Refused("Connect a WhatsApp number first.")
        done = await q.one("SELECT status FROM pipeline_templates WHERE workspace_id = %(ws)s AND number_id = %(n)s"
                           " AND base = %(b)s AND language = %(l)s LIMIT 1", n=number["id"], b=TEAM_UPDATE.name,
                           l=pipeline_whatsapp.LANGUAGE)
    if done is not None:
        raise Refused("The team update is with Meta already: this page shows its review.")
    token = unseal(secret, session.workspace_id, number["token"])
    if token is None:
        raise Refused("The WhatsApp number's access can't be read. Connect it again.")
    reason = ""
    try:
        answer = await graph.create_template(token, number["waba_id"],
                                             pipeline_whatsapp.create_body(TEAM_UPDATE, base_url))
        meta_id, state, category = str(answer.get("id") or ""), str(answer.get("status") or "PENDING"), \
            str(answer.get("category") or TEAM_UPDATE.category)
    except MetaError as exc:  # on the WhatsApp account already (another workspace on it sent it)?
        try:
            found = {(r.get("name"), r.get("language")): r for r in await graph.templates(token, number["waba_id"])}
        except MetaError:
            found = {}
        row = found.get((TEAM_UPDATE.name, pipeline_whatsapp.LANGUAGE))
        if row is None:
            raise Refused(f"Meta refused it: {exc}") from None
        meta_id, state, category = str(row.get("id") or ""), str(row.get("status") or "PENDING"), \
            str(row.get("category") or TEAM_UPDATE.category)
        reason = str(row.get("rejected_reason") or "")
    state = re.sub(r"[^A-Z_]", "", state.upper())[:30] or "PENDING"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute(
            "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, category, meta_id, status,"
            " reason, body, base) VALUES (%(ws)s, %(n)s, %(name)s, %(l)s, %(c)s, %(m)s, %(s)s, %(r)s, %(b)s,"
            " %(name)s) ON CONFLICT (number_id, name, language) DO NOTHING",
            n=number["id"], name=TEAM_UPDATE.name, l=pipeline_whatsapp.LANGUAGE, c=category[:40], m=meta_id[:40],
            s=state, r=pipeline_whatsapp._reason(reason), b=TEAM_UPDATE.body)
        await activity.add(q, session, "pipeline.template", target=TEAM_UPDATE.name, after=state, ip=ip)
    return state


# ------------------------------------------------------------------ sending


async def _send(db: Database, graph, secret: bytes, ws_id, number: dict, live: dict, business: str,
                trigger: str, key: str, run_id, headline: str, lines: tuple[str, str, str],
                people: list[dict], tz: ZoneInfo, now: datetime) -> list[str]:
    """One update to each of `people`, each written first (so never twice) and then sent."""
    template = pipeline_whatsapp.as_version(TEAM_UPDATE, live)
    params = list(live["params"] or ())
    out = []
    day = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    for person in people:
        values = pipeline_whatsapp.in_order(
            TEAM_UPDATE, tuple(clean(v) for v in (first_name(person["name"]), business, headline, *lines)), params)
        body = pipeline_whatsapp.filled(template, values)
        async with db.workspace(ws_id, None) as q:
            today = (await q.one("SELECT count(*) AS n FROM pipeline_team_updates WHERE workspace_id = %(ws)s"
                                 " AND phone = %(p)s AND created_at >= %(d)s", p=person["phone"], d=day))["n"]
            if today >= MAX_A_DAY:
                out.append(f"team update {trigger} to {mask(person['phone'])}: not sent ({MAX_A_DAY} today already)")
                continue
            row = await q.one(
                "INSERT INTO pipeline_team_updates (workspace_id, run_id, trigger, key, user_id, phone, headline, body)"
                " VALUES (%(ws)s, %(run)s, %(t)s, %(k)s, %(u)s, %(p)s, %(h)s, %(b)s)"
                " ON CONFLICT (workspace_id, trigger, key, phone) DO NOTHING RETURNING id",
                run=run_id, t=trigger, k=key[:200], u=person["id"], p=person["phone"], h=clean(headline)[:300],
                b=body[:1500])
        if row is None:
            continue  # sent already (or being sent by the other dashboard)
        meta_token = unseal(secret, ws_id, number["token"])
        try:
            if meta_token is None:
                raise MetaError("the number's access can't be read: connect it again", code=190)
            wamid, error = await graph.send_template(
                meta_token, number["phone_number_id"], template.name, pipeline_whatsapp.LANGUAGE,
                pipeline_whatsapp.send_components(template, values, ""), phone=person["phone"]), ""
        except MetaError as exc:
            wamid, error = None, str(exc)
        async with db.workspace(ws_id, None) as q:
            await q.execute("UPDATE pipeline_team_updates SET wamid = %(w)s, error = %(e)s,"
                            " status = CASE WHEN %(w)s = '' THEN 'failed' ELSE 'sent' END"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s",
                            w=str(wamid or "")[:200], e=error[:300], id=row["id"])
        out.append(f"team update {trigger} to {mask(person['phone'])}: " + ("sent" if wamid else f"failed ({error[:120]})"))
    return out


def _system(ws_id) -> SimpleNamespace:
    """The worker reads the Live page's figures as the workspace, with nobody signed in."""
    return SimpleNamespace(workspace_id=ws_id, user_id=None)


async def _ready(q) -> tuple[dict | None, dict | None, list[dict], str, ZoneInfo, dict]:
    """(the number, the approved team update, who gets it, the business's name, the timezone, the settings)."""
    ws = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
    tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
    s = await _settings(q)
    number = await pipeline_whatsapp._number(q)
    live = await pipeline_whatsapp.live_version(q, number["id"], TEAM_UPDATE) if number else None
    people = await q.all("SELECT u.id, u.name, u.phone FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE m.workspace_id = %(ws)s AND u.id = ANY(%(r)s) AND u.phone IS NOT NULL",
                         r=list(s["recipients"]))
    business = await pipeline_whatsapp.business_name(q) or "Callvilo"
    return number, live, people, business, tz, s


async def _due(q, s: dict, tz: ZoneInfo, now: datetime, held_why: str) -> list[dict]:
    """What has happened that the settings report and isn't older than FRESH, oldest first."""
    since = max(s["since"] or now, now - FRESH)
    due = []
    runs = await q.all("SELECT * FROM pipeline_runs WHERE workspace_id = %(ws)s AND (state IN ('running', 'paused')"
                       " OR ended_at >= %(s)s) ORDER BY started_at", s=since)
    for run in runs:
        sheet = SHEETS.get(run["sheet"], run["sheet"])
        rid = str(run["id"])
        if s["on_start"] and run["started_at"] >= since:
            due.append({"trigger": "started", "key": rid, "run": rid, "at": run["started_at"],
                        "headline": f"calling started on the {sheet} list ({run['people']} people), by "
                                    f"{run['started_by_name'] or 'the team'}"})
        if s["on_pause"] and run["state"] == "paused" and run["paused_at"] >= since:
            due.append({"trigger": "paused", "key": f"{rid}:{run['paused_at'].isoformat()}", "run": rid,
                        "at": run["paused_at"], "headline": f"calling on the {sheet} list is paused: nothing new is"
                                                            " dialled until someone resumes it"})
        if s["on_end"] and run["state"] in ("completed", "stopped") and run["ended_at"] >= since:
            done = "completed: every first call came to an end" if run["state"] == "completed" else \
                f"stopped by {run['ended_by_name'] or 'the team'}"
            due.append({"trigger": run["state"], "key": rid, "run": rid, "at": run["ended_at"],
                        "headline": f"calling on the {sheet} list {done}"})
        if run["state"] == "running" and (s["every_n"] or (s["on_held"] and held_why)):
            due.append({"trigger": "check", "run": rid, "at": now, "sheet": sheet})  # needs its figures: below
    if s["on_booking"]:
        for b in await q.all(
                "SELECT b.id, b.track, b.status, b.at, b.mode, b.run_id, b.updated_at, b.updated_by_name, p.name,"
                " p.phone FROM pipeline_bookings b JOIN pipeline_people p ON p.id = b.person_id"
                " AND p.workspace_id = b.workspace_id WHERE b.workspace_id = %(ws)s AND b.updated_at >= %(s)s"
                " AND (b.track, b.status) IN (('counselling', 'confirmed'), ('meeting', 'booked'),"
                " ('admission', 'confirmed')) ORDER BY b.updated_at", s=since):
            what = pipeline_bookings.label(b["track"], b["status"]).lower()
            if b["track"] == "counselling":
                what = "counselling confirmed"
            when = f", {_when(b['at'], tz)}" if b["at"] else ""
            mode = pipeline_bookings.MODES.get(b["mode"], "") if b["mode"] else ""
            due.append({"trigger": "booking", "key": f"{b['id']}:{b['status']}", "run": str(b["run_id"] or "") or None,
                        "at": b["updated_at"],
                        "headline": f"{what} for {b['name'] or mask(b['phone'])}{when}"
                                    + (f" ({mode.lower()})" if mode else "")
                                    + (f", by {b['updated_by_name']}" if b["updated_by_name"] else "")})
    if s["on_hot_lead"]:
        for o in await q.all(
                "SELECT o.id, o.run_id, o.interest_level, o.intent, o.summary, o.created_at, p.name, p.phone, p.kind"
                " FROM pipeline_call_outcomes o JOIN pipeline_people p ON p.id = o.person_id"
                " AND p.workspace_id = o.workspace_id WHERE o.workspace_id = %(ws)s AND o.outcome = 'interested'"
                " AND o.created_at >= %(s)s ORDER BY o.created_at", s=since):
            if NOT_HOT.search(o["interest_level"] or ""):
                continue
            who = (o["name"] or "Someone") + f" ({mask(o['phone'])})"
            about = o["intent"] or o["summary"]
            due.append({"trigger": "hot_lead", "key": str(o["id"]), "run": str(o["run_id"] or "") or None,
                        "at": o["created_at"],
                        "headline": f"{who} is interested" + (f": {about}" if about else "")
                                    + ". Open Callvilo to follow up"})
    if s["daily_at"]:
        local = now.astimezone(tz)
        at = local.replace(hour=s["daily_at"].hour, minute=s["daily_at"].minute, second=0, microsecond=0)
        if at <= local < at + FRESH and at >= since.astimezone(tz) - FRESH:
            due.append({"trigger": "daily", "key": local.date().isoformat(), "run": None, "at": at,
                        "headline": f"the summary of {local:%a} {local.day} {local:%b} so far", "day": True})
    return sorted(due, key=lambda d: d["at"])


async def _workspace(db: Database, graph, secret: bytes, ws_id, now: datetime, held_why: str) -> list[str]:
    async with db.workspace(ws_id, None) as q:
        number, live, people, business, tz, s = await _ready(q)
        if not (s["on_"] and number and live and people):
            return []
        due = await _due(q, s, tz, now, held_why)
    lines, views, sent = [], {}, 0

    async def figures(run_id) -> tuple[str, str, str]:
        if run_id is None:  # not from a run: the latest run's, else the day's
            async with db.workspace(ws_id, None) as q:
                run_id = (await q.one("SELECT id FROM pipeline_runs WHERE workspace_id = %(ws)s ORDER BY"
                                      " (state IN ('running', 'paused')) DESC, started_at DESC LIMIT 1") or {}).get("id")
        if run_id is None:
            async with db.workspace(ws_id, None) as q:
                start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
                return await day_lines(q, start)
        run_id = str(run_id)
        if run_id not in views:
            views[run_id] = await pipeline_live.view(db, _system(ws_id), run_id, now, bool(held_why))
        return run_lines(views[run_id])

    for d in due:
        if sent >= SEND_AT_ONCE:
            break
        if d["trigger"] == "check":  # a running run: a progress report every N, a held-back one once a day
            v = views.get(d["run"]) or await pipeline_live.view(db, _system(ws_id), d["run"], now, bool(held_why))
            views[d["run"]] = v
            f = v["figures"]
            if s["every_n"] and f["total"] and f["done"] >= s["every_n"] and f["done"] < f["total"]:
                k = f["done"] // s["every_n"]
                d2 = {"trigger": "progress", "key": f"{d['run']}:{k}", "run": d["run"],
                      "headline": f"{k * s['every_n']} people called on the {d['sheet']} list"
                                  f" ({f['percent']}% done)"}
                got = await _send(db, graph, secret, ws_id, number, live, business, d2["trigger"], d2["key"],
                                  d2["run"], d2["headline"], run_lines(v), people, tz, now)
                lines += got
                sent += len(got)
            if s["on_held"] and held_why and f["remaining"]:
                key = f"{d['run']}:{now.astimezone(tz).date().isoformat()}"
                got = await _send(db, graph, secret, ws_id, number, live, business, "held", key, d["run"],
                                  f"calls on the {d['sheet']} list are held back: Callvilo's calling balance is low,"
                                  f" so {f['remaining']} people wait. Calls start by themselves after a top-up",
                                  run_lines(v), people, tz, now)
                lines += got
                sent += len(got)
            continue
        if d.get("day"):
            async with db.workspace(ws_id, None) as q:
                start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
                figs = await day_lines(q, start)
        else:
            figs = await figures(d["run"])
        got = await _send(db, graph, secret, ws_id, number, live, business, d["trigger"], d["key"], d["run"],
                          d["headline"], figs, people, tz, now)
        lines += got
        sent += len(got)
    return lines


async def once(db: Database, graph, secret: bytes, now: datetime | None = None, held_why: str = "") -> list[str]:
    """One look in every workspace with team updates on: what is due goes out. A log line each."""
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        spaces = await q.all("SELECT workspace_id FROM pipeline_team_workspaces()")
    lines = []
    for s in spaces:
        try:
            lines += await _workspace(db, graph, secret, s["workspace_id"], now, held_why)
        except Refused:
            continue  # the Pipeline was switched off
        except Exception as exc:  # noqa: BLE001 - the other workspaces still get theirs
            lines.append(f"team updates not sent this time: {type(exc).__name__}: {str(exc)[:160]}")
    return lines


async def send_test(db: Database, graph, secret: bytes, session: Session, ip: str | None) -> int:
    """A test update now, to everyone chosen, with the latest run's figures (or today's)."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can send a test.")
    now = datetime.now(timezone.utc)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        number, live, people, business, tz, s = await _ready(q)
        if number is None:
            raise Refused("Connect a WhatsApp number first.")
        if live is None:
            raise Refused("Meta hasn't approved the team update yet: send it for review, then try again.")
        if not people:
            raise Refused("Choose who gets the updates and save first.")
        run = await q.one("SELECT id FROM pipeline_runs WHERE workspace_id = %(ws)s"
                          " ORDER BY (state IN ('running', 'paused')) DESC, started_at DESC LIMIT 1")
        if run is None:
            figs = await day_lines(q, now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0))
        await activity.add(q, session, "pipeline.team_update_test", target="Team updates on WhatsApp",
                           after=f"to {len(people)}", ip=ip)
    if run is not None:
        figs = run_lines(await pipeline_live.view(db, _system(session.workspace_id), str(run["id"]), now, False))
    # one test a minute: a double click doesn't send (and charge for) two
    lines = await _send(db, graph, secret, session.workspace_id, number, live, business, "test",
                        now.strftime("%Y-%m-%dT%H:%M"),
                        str(run["id"]) if run else None, "a test of the team updates, sent from the WhatsApp page",
                        figs, people, tz, now)
    if not lines:
        raise Refused("A test went less than a minute ago: wait a moment before sending another.")
    failed = [line for line in lines if ": failed" in line or "not sent" in line]
    if len(failed) == len(lines):
        raise Refused("WhatsApp didn't take it: " + failed[0].split(": ", 1)[-1])
    return len(lines) - len(failed)


async def status(q, wamid: str, st: str, why: str) -> int:
    """WhatsApp's status for one of the team updates (the webhook, in the number's workspace): never goes back."""
    return await q.execute(
        "UPDATE pipeline_team_updates SET"
        " status = CASE WHEN %(st)s = 'failed' THEN 'failed' WHEN status = 'failed' THEN status"
        "               WHEN array_position(%(order)s::text[], status) < array_position(%(order)s::text[], %(st)s)"
        "               THEN %(st)s ELSE status END,"
        " error = CASE WHEN %(st)s = 'failed' THEN %(why)s ELSE error END"
        " WHERE workspace_id = %(ws)s AND wamid = %(w)s", st=st, order=list(ORDER), why=(why or "")[:300], w=wamid)


async def live_line(q) -> dict:
    """The Live page's line about the team updates (in the workspace's transaction)."""
    s = await _settings(q)
    return {"on": s["on_"], "people": len(s["recipients"])}
