"""Calls into Postgres for the customer dashboard (CALLS_TO_PG=1, voice_agent/agent_db.py).

    writer = CallWriter(url); writer.start()          # in the app's lifespan
    writer.submit(record_from(call, ...))             # when a call has ended: never waits
    await writer.stop()

One record per call, written once, after the caller has hung up and the post-call request
(voice_agent/details.py) is done: the call, its transcript turns, a lead with the details the
caller gave and the call's outcome, and the questions the employee had no fact for. The
record is built from the same dict the ops dashboard keeps (voice_agent/ops.py), so what the
customer sees is what /ops shows, with the caller's city blanked the same way.

submit() only puts the record on a queue. A worker task writes it, in one transaction, with a
connection of its own and a time limit; if Postgres is down, slow or refuses it, the record is
logged as dropped and the next one is tried. Nothing here can hold up a call: the audio loop
never waits on Postgres. The call is still in the ops history (SQLite) and its recordings are
on disk either way.

With the call go its usage_log rows (kind 'call_line', 'call_stt', 'call_tts', 'call_llm',
'call_details'): what it used, for its cost on the Conversation page (voice_agent/call_cost.py).

A caller who was only asking or not interested, and confirmed neither their name nor their area
when it was read back (details.READ_BACK_KEYS, details.CHECKS), is not a lead: the call and its
transcript are written, and show under Conversations, but nothing goes to Leads (9 Dec 2026:
such a call put a misheard name on the Leads page). Each lead carries which of its fields the
caller confirmed (leads.field_checks, migrations/0008).

The workspace is the one whose number was dialled (number_route() in migrations/0004), or the
route the call was answered by when ROUTING=db picked it. A call to a number Postgres does not
know is not written.

Credits (CREDITS=1, voice_agent/pricing.py): a call its workspace's own employee answered is
charged in the same transaction as its record: one call_charge row in credit_ledger, its billed
seconds at the voice's per-minute price (standard or premium), never twice for one call (the
call is written once, and credit_ledger_one_charge refuses a second row). A call the
workspace had no credit for (record.no_credit) is not charged: its caller heard the busy line,
and their number goes to Leads as "Missed – no credit" (outcome no_credit), whether or not they
spoke. A price file that cannot be read leaves the call uncharged and says so in the log; the
call is still written.

Billing at cost (pricing.json billing "at_cost"): the call_charge is what the call cost us, with
GST, rounded up to a paisa (finance.finance_row): the customer sees that total only. A part with no
rate, or rates.json unusable, is covered by the most a minute costs (at_cost.most_per_minute_paise),
so a call is never charged less than it cost. Callvilo's margin is the fee taken at top-up.

Action runs (ACTION_TRACKING=1, voice_agent/action_tracking.py, migrations/0082): what the call's actions actually did
(the web search, the checklist, the post-call notes, ...) travel on the record as `actions`. They are NOT written in the
record's transaction: after it has committed, the writer writes them in a second one, on its own connection under its own
short limit (write_action_runs). If that fails it is logged and counted and nothing else happens: the call, its lead and
its charge are already safe, and a repeat of the call's write finds the call there and writes no runs.

Retention (prune): every day, call data older than KEEP_DAYS goes from Postgres
(prune_call_data()) and recordings older than that from disk, as the ops history does.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from voice_agent import action_tracking, agent_db, task_observe
from voice_agent.details import CHECKS, READ_BACK_KEYS
from voice_agent.goodbye import GOODBYES
from voice_agent import finance
from voice_agent.pricing import TIER_NAMES, PricingError, call_charge, load_pricing, rupees
from voice_agent.prices import asked_price

log = logging.getLogger(__name__)
KEEP_DAYS = 90
QUEUE_MAX = 100  # records waiting to be written; beyond this they are dropped, and logged
WRITE_TIMEOUT_S = 15.0
TRACK_TIMEOUT_S = 2.0  # for a call's action runs, connection included, after its record has committed
# Tracking never holds up the call records (CallWriter.track): it steps aside while more than TRACK_SKIP_IF_WAITING
# records are waiting, and after TRACK_BREAKER_FAILS failures in a row it stops for TRACK_BREAKER_PAUSE_S, then makes
# one attempt: success closes the breaker, failure reopens it for another pause.
TRACK_SKIP_IF_WAITING = 5
TRACK_BREAKER_FAILS = 3
TRACK_BREAKER_PAUSE_S = 60.0
PRUNE_EVERY_S = 24 * 3600
NO_FACT_GUARD = "said it doesn't have that fact"  # exotel_app.LoopbackCall.guards
OUTCOMES = ("booked", "call_back", "just_asking", "not_interested", "wrong_number")
# What a callback we placed came to, on the dashboard's Calls out page (outbound_calls.result).
RESULTS = {"booked": "booked", "call_back": "wants another call back", "just_asking": "just asking",
           "not_interested": "not interested", "wrong_number": "wrong number", "": "no outcome noted"}
# What a reminder call came to (Phase 9d). Its record writes no lead: the booking is the lead.
REMINDER_RESULTS = {"booked": "Confirmed the visit", "call_back": "Wants another time: call them",
                    "not_interested": "Wants to cancel: call them", "wrong_number": "Wrong number",
                    "just_asking": "Talked; no change noted", "": "Talked; no change noted"}
NO_CREDIT = "no_credit"  # the workspace had no credit: the caller heard the busy line (migrations/0012)
CLOSED = "closed"  # nobody answered: the employee was paused (the closed line; migrations/0039). A call, not a lead
CLOSED_SUMMARY = "Your AI employee was paused, so the caller heard that the call can't be taken right now."
PHONE = re.compile(r"^\+[1-9][0-9]{7,14}$")  # a number the do-not-call list takes
CONFIRMED = ("confirmed", "corrected")  # the caller said yes to it
NO_LEAD_UNCONFIRMED = ("just_asking",)  # outcomes that need a confirmed name or area
NOT_LEADS = ("wrong_number", "not_interested")  # a call, never a lead (the owner, 17 Dec 2026)


def is_lead(record: "CallRecord") -> bool:
    """Whether the call goes on the Leads page: the caller spoke, it was not a wrong number or
    someone not interested (those are only in Conversations), and, if they were only asking,
    they confirmed their name or their area. A campaign call they spoke on always does (its
    answers, its outcome: the Leads page leaves the not-leads among them out)."""
    if record.closed:
        return False  # the employee was paused: the owner chose not to take calls (Conversations shows it)
    if record.no_credit:
        return True  # who called while there was no credit: the owner calls them back
    if not record.caller_spoke:
        return False
    if record.outbound_purpose == "campaign":
        return True  # someone on the owner's own list: what they said is the campaign's result
    if record.outcome in NOT_LEADS:
        return False
    return (record.outcome not in NO_LEAD_UNCONFIRMED
            or any(record.checks.get(key) in CONFIRMED for key in READ_BACK_KEYS))


@dataclass(frozen=True)
class Route:
    """Whose number was dialled, and which employee and version answer it."""

    workspace_id: object
    phone_number_id: object = None
    employee_id: object = None
    version_id: object = None


@dataclass(frozen=True)
class Turn:
    speaker: str  # caller or agent
    text: str
    language: str = ""
    at_ms: int = 0
    interrupted: bool = False
    guards: tuple[str, ...] = ()


@dataclass(frozen=True)
class CallRecord:
    provider: str
    provider_call_id: str
    direction: str
    from_number: str
    to_number: str
    started_at: float  # epoch seconds
    ended_at: float | None
    language: str
    languages: tuple[str, ...]
    end_reason: str
    recording_path: str  # under the recordings folder, without _in.wav / _out.wav
    summary: str
    outcome: str
    turns: tuple[Turn, ...]
    details: dict = field(default_factory=dict)  # key -> what the caller said; only what they gave
    checks: dict = field(default_factory=dict)  # key -> details.CHECKS, for the fields read back
    caller_spoke: bool = False
    # (turn n, question, language[, kind]): kind "price" for a price question to an employee that never says one
    questions: tuple[tuple, ...] = ()
    route: Route | None = None  # None: found from to_number when written
    version_used: bool = False  # True: the route's version answered (ROUTING=db), not EMPLOYEE
    usage: tuple = ()  # call_cost.Use: what the call used, written to usage_log with the call's id
    failure: str = ""  # e.g. "Sarvam credit exhausted": a paid service stopped serving it (voice_agent/failures.py)
    callback_at: float | None = None  # epoch seconds: when the team is to call back (the Calendar), if agreed
    voice_backend: str = ""  # who spoke for the employee ("sarvam", "cartesia"): its price tier
    charge: bool = False  # CREDITS=1: charge the call to the workspace's credits
    no_credit: bool = False  # the workspace had no credit: the busy line played, the call ended
    closed: bool = False  # nobody answered (the employee paused): the closed line played, the call ended
    do_not_call: bool = False  # the caller asked not to be called: their number goes on the list (0024)
    wrong_number: bool = False  # an outbound call reached a wrong number: on the list too, as one (0057)
    outbound_id: str = ""  # a callback we placed: its queue row, closed with this record (0025)
    outbound_purpose: str = ""  # its purpose: "callback", or "reminder" (0027: no lead written)
    outbound_lead: bool = True  # whether a call we placed may write a lead (a Pipeline reminder may not: 0052)
    actions: tuple = ()  # action_tracking.ActionRun: what its actions did (ACTION_TRACKING=1), written after the record
    tracked: bool = False  # ACTION_TRACKING was on for this call: its own write is noted as an action too


def record_from(call: dict, *, provider: str, greeting: str, language: str, end_reason: str,
                recording_path: str = "", summary: str = "", outcome: str = "", route: Route | None = None,
                version_used: bool = False, direction: str = "inbound", usage: tuple = (),
                failure: str = "", callback_at: float | None = None, voice_backend: str = "",
                charge: bool = False, no_credit: bool = False, do_not_call: bool = False, wrong_number: bool = False,
                outbound_id: str = "", outbound_purpose: str = "", closed: bool = False,
                outbound_lead: bool = True, price_team: bool = False, actions: tuple = (),
                tracked: bool = False) -> CallRecord:
    """The record of a finished call, from its ops dict (OpsBus.calls[call_id])."""
    started = float(call.get("started") or time.time())
    turns: list[Turn] = [Turn("agent", greeting, at_ms=0)] if greeting else []
    questions: list[tuple] = []
    price_noted = False  # one price question a call is enough for the team to call back
    for t in call.get("turns") or []:
        at_ms = max(0, int(((t.get("at") or started) - started) * 1000))
        said_in = t.get("language") or t.get("stt_language") or ""
        heard = (t.get("transcript") or "").strip()
        if heard:
            turns.append(Turn("caller", heard, said_in, at_ms))
            if any(NO_FACT_GUARD in g for g in t.get("guards") or []):
                questions.append((len(turns) - 1, heard, said_in))
            elif price_team and not price_noted and asked_price(heard):
                questions.append((len(turns) - 1, heard, said_in, "price"))
                price_noted = True
        reply = (t.get("reply") or "").strip()
        total = (t.get("timings") or {}).get("total_ms")
        reply_at = at_ms + int(total) if isinstance(total, (int, float)) else at_ms
        interrupted = bool(t.get("interrupted"))
        if reply == "(cached goodbye clip)":
            reply = GOODBYES.get(said_in.split("-")[0], GOODBYES["en"])
        elif reply.startswith("(interrupted"):
            reply = ""
        elif reply.startswith("("):
            continue  # a note for /ops, not something the caller heard
        if reply or interrupted:
            turns.append(Turn("agent", reply.removesuffix(" …").strip(), said_in, reply_at, interrupted,
                              tuple(t.get("guards") or ())))
    details = {d["key"]: d["value"] for d in call.get("details") or [] if d.get("value") is not None}
    checks = {d["key"]: d["check"] for d in call.get("details") or []
              if d.get("value") is not None and d.get("check") in CHECKS}
    languages = sorted({t.language.split("-")[0] for t in turns if t.language})
    return CallRecord(
        provider=provider, provider_call_id=str(call["id"]), direction=direction,
        from_number=agent_db.e164(call.get("caller", "")) or (call.get("caller") or "")[:20],
        to_number=agent_db.e164(call.get("callee", "")) or (call.get("callee") or "")[:20],
        started_at=started, ended_at=call.get("ended"), language=language.split("-")[0],
        languages=tuple(languages), end_reason=end_reason[:200], recording_path=recording_path,
        summary=CLOSED_SUMMARY if closed and not summary else summary,
        outcome=CLOSED if closed else NO_CREDIT if no_credit else outcome if outcome in OUTCOMES else "",
        turns=tuple(turns), details=details,
        checks=checks,
        caller_spoke=any(t.speaker == "caller" for t in turns), questions=tuple(questions), route=route,
        version_used=version_used, usage=tuple(usage), failure=failure[:80], callback_at=callback_at,
        voice_backend=voice_backend, charge=charge, no_credit=no_credit, do_not_call=do_not_call, wrong_number=wrong_number,
        outbound_id=outbound_id, outbound_purpose=outbound_purpose, closed=closed, outbound_lead=outbound_lead,
        actions=tuple(actions), tracked=tracked)


@dataclass(frozen=True)
class Charge:
    paise: int  # what the workspace pays for the call (0: not charged)
    what: str  # what for: the ledger's note and the log


def price_of(record: CallRecord) -> Charge:
    """What the call costs the workspace if it is charged: its billed seconds at the voice's price a
    minute, or at cost what it cost us with GST (at_cost_charge). Raises PricingError/OSError when
    pricing.json cannot be used."""
    seconds = max(0.0, record.ended_at - record.started_at) if record.ended_at else 0.0
    pricing = load_pricing()
    tier = pricing.tier_of(record.voice_backend)
    billed = math.ceil(seconds - 1e-9) if seconds > 0 else 0
    length = f"{billed // 60} min {billed % 60} s" + ("" if pricing.one_rate else f", {TIER_NAMES[tier]} voice")
    if pricing.at_cost:
        return at_cost_charge(record, pricing, seconds, length)
    return Charge(call_charge(pricing, seconds, record.voice_backend),
                  f"{length} at {rupees(pricing.per_minute[tier])} a minute")


def at_cost_charge(record: CallRecord, pricing, seconds: float, length: str) -> Charge:
    """At cost: the call's measured cost with GST, rounded up to a paisa. When a part has no rate, or
    rates.json can't be used, the call is charged at least the most a minute costs."""
    most = call_charge(pricing, seconds, record.voice_backend)
    try:
        row = finance.finance_row(seconds=seconds, uses=record.usage, revenue_paise=0, list_price_paise=0,
                                  tier=pricing.tier_of(record.voice_backend), not_charged="credits_off")
    except (ValueError, OSError, ArithmeticError) as exc:
        log.error("call record %s: its cost is not known (%s): charged the most a minute costs",
                  record.provider_call_id, exc)
        return Charge(most, f"{length}, at cost")
    paise = math.ceil(row.cost_paise)
    if not row.complete and most > paise:
        log.info("call record %s: a part had no price: charged the most a minute costs", record.provider_call_id)
        paise = most
    return Charge(paise, f"{length}, at cost")


def charge_of(record: CallRecord) -> Charge:
    """What to charge (price_of), or nothing when the call is not charged: CREDITS off, the busy
    line (no credit), EMPLOYEE answered rather than the workspace's own employee, or it never
    connected. Raises PricingError/OSError when pricing.json cannot be used."""
    if not record.charge or record.no_credit or record.closed or not record.version_used or not record.ended_at:
        return Charge(0, "")
    return price_of(record)


def finance_of(record: CallRecord, charge: int, pricing_failed: bool = False) -> finance.FinanceRow:
    """What the call earned (`charge`, paise) and cost us, for call_finance (admin only). Raises
    ValueError/OSError/PricingError when rates.json or pricing.json cannot be used."""
    seconds = max(0.0, record.ended_at - record.started_at) if record.ended_at else 0.0
    if charge > 0:
        why = ""
    elif pricing_failed:
        why = "pricing_error"
    elif record.no_credit:
        why = "no_credit"
    elif record.closed:
        why = "closed"
    elif not record.ended_at or seconds <= 0:
        why = "not_connected"
    elif not record.version_used:
        why = "fallback"
    else:
        why = "credits_off"
    pricing = load_pricing()
    return finance.finance_row(seconds=seconds, uses=record.usage, revenue_paise=charge,
                               list_price_paise=charge or price_of(record).paise,
                               tier=pricing.tier_of(record.voice_backend), not_charged=why)


def _ts(epoch: float | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, timezone.utc) if epoch else None


async def route_of(conn, dialled: str) -> Route | None:
    """Whose number this is, from number_route(); None if Postgres does not know it."""
    row = await (await conn.execute("SELECT * FROM number_route(%s)", (dialled,))).fetchone()
    await conn.commit()
    if row is None:
        return None
    return Route(row["workspace_id"], row["phone_number_id"], row["employee_id"], row["version_id"])


async def write(url: str, record: CallRecord) -> str:
    """Writes one record; returns what happened, for the log. Raises on a database error."""
    conn = await agent_db.connect(url)
    try:
        route = record.route or await route_of(conn, record.to_number)
        if route is None:
            return f"not written: no workspace has the dialled number {record.to_number or '(none)'}"
        outcome = CLOSED if record.closed else NO_CREDIT if record.no_credit else record.outcome
        pricing_failed = False
        try:
            billed = charge_of(record)
        except (PricingError, OSError, ValueError) as exc:  # the call is still written, uncharged
            billed, pricing_failed = Charge(0, ""), True
            log.error("call record %s: NOT CHARGED, pricing.json is unusable: %s", record.provider_call_id, exc)
        charge, charged_for = billed.paise, billed.what
        try:
            money = finance_of(record, charge, pricing_failed)
        except (PricingError, OSError, ValueError, ArithmeticError) as exc:  # written, without its finance row
            money = None
            log.error("call record %s: no finance row, rates.json or pricing.json is unusable: %s",
                      record.provider_call_id, exc)
        async with conn.transaction():
            await agent_db.enter_workspace(conn, route.workspace_id)
            duration = (max(0, round(record.ended_at - record.started_at)) if record.ended_at else None)
            row = await (await conn.execute(
                "INSERT INTO calls (workspace_id, employee_id, employee_version_id, phone_number_id, provider,"
                " provider_call_id, direction, from_number, to_number, started_at, ended_at, duration_s, language,"
                " languages, end_reason, recording_path, summary, outcome, failure)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (provider, provider_call_id) DO NOTHING RETURNING id",
                (route.workspace_id, route.employee_id, route.version_id if record.version_used else None,
                 route.phone_number_id, record.provider, record.provider_call_id, record.direction,
                 record.from_number, record.to_number, _ts(record.started_at), _ts(record.ended_at), duration,
                 record.language, list(record.languages), record.end_reason, record.recording_path,
                 record.summary, outcome, record.failure))).fetchone()
            if row is None:
                return "already written"
            call_id = row["id"]
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text, language, at_ms,"
                    " interrupted, guards) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [(route.workspace_id, call_id, n, t.speaker, t.text, t.language, t.at_ms, t.interrupted,
                      json.dumps(list(t.guards), ensure_ascii=False)) for n, t in enumerate(record.turns)])
                blocked = (record.do_not_call or record.wrong_number) and bool(PHONE.match(record.from_number))
                if blocked:  # before the lead, so its callback is never queued (migrations/0024)
                    await cur.execute(
                        "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s,%s,%s,%s)"
                        " ON CONFLICT DO NOTHING", (route.workspace_id, record.from_number,
                                                    "caller" if record.do_not_call else "wrong_number", call_id))
                closed = None
                if record.outbound_id:  # before the lead: "call me later" on it queues a new callback
                    await cur.execute("SELECT outbound_finished(%s, %s, %s, %s) AS s",
                                      (record.outbound_id, call_id, record.caller_spoke,
                                       REMINDER_RESULTS.get(outcome, REMINDER_RESULTS[""])
                                       if record.outbound_purpose == "reminder"
                                       else f"Talked: {RESULTS.get(outcome, 'no outcome noted')}"))
                    closed = (await cur.fetchone())["s"]
                # A reminder's answer is on its queue row; the booking it was about stays the lead.
                lead = is_lead(record) and record.outbound_purpose != "reminder" and record.outbound_lead
                if lead:
                    await cur.execute(
                        "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome,"
                        " field_checks, callback_at) VALUES (%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s))",
                        (route.workspace_id, call_id, route.employee_id, record.from_number,
                         json.dumps(record.details, ensure_ascii=False), outcome,
                         json.dumps(record.checks), record.callback_at))
                await cur.executemany(
                    "INSERT INTO unanswered_questions (workspace_id, employee_id, call_id, turn_n, question, language, kind)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    [(route.workspace_id, route.employee_id, call_id, n, q[:500], language, kind[0] if kind else "")
                     for n, q, language, *kind in record.questions])
                await cur.executemany(
                    "INSERT INTO usage_log (workspace_id, call_id, kind, model, input_tokens, cached_tokens,"
                    " output_tokens, characters, audio_seconds, billed_minutes, estimated, ok)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)",
                    [(route.workspace_id, call_id, f"call_{u.part}", u.model[:60], u.input_tokens, u.cached_tokens,
                      u.output_tokens, u.characters, u.audio_seconds, u.billed_minutes, u.estimated)
                     for u in record.usage])
                if charge > 0:
                    await cur.execute(
                        "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, note, actor)"
                        " VALUES (%s, 'call_charge', %s, %s, %s, 'agent')"
                        " ON CONFLICT (call_id) WHERE kind = 'call_charge' DO NOTHING",
                        (route.workspace_id, -charge, call_id, f"Call, {charged_for}"[:200]))
                if money is not None:
                    await cur.execute(finance.INSERT, finance.insert_params(
                        route.workspace_id, call_id, _ts(record.started_at), money))
        why = ("" if lead or not record.caller_spoke
               else " (a reminder: its answer is on the queue row)" if record.outbound_purpose == "reminder"
               else " (a Pipeline reminder or feedback call: on the person's timeline)" if not record.outbound_lead
               else f" ({record.outcome.replace('_', ' ')}: a call, not a lead)" if record.outcome in NOT_LEADS
               else f" ({record.outcome.replace('_', ' ')}, no name or area confirmed)")
        return (f"written: {len(record.turns)} turn(s), "
                f"{'no lead (closed: the employee is paused)' if record.closed else 'a lead (missed: no credit)' if record.no_credit else 'a lead' if lead else 'no lead' + why}, "
                f"{len(record.questions)} unanswered question(s), {len(record.usage)} usage row(s)"
                + ((", their number on the do-not-call list (they asked)" if record.do_not_call
                    else ", their number on the do-not-call list (a wrong number)") if blocked else "")
                + (f"; the callback is now {closed or 'unchanged (no longer being called)'}" if record.outbound_id else "")
                + (f", charged {rupees(charge)} ({charged_for})" if charge > 0 else "")
                + (f"; cost {finance.paise_text(money.cost_paise)} with GST, margin {finance.paise_text(money.margin_paise)}"
                   + (" (A LOSS: the dashboard's loss guard alerts it)" if money.margin_paise < 0 else "")
                   if money is not None and charge > 0 else ""))
    finally:
        await conn.close()


INSERT_RUN = (
    "INSERT INTO action_runs (workspace_id, employee_id, call_id, capability_id, correlation_id, status, error_category,"
    " turn_no, duration_ms, result_summary, error_detail, started_at, finished_at, dedupe_key)"
    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING")


def _uuid_or(value: str, fallback):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return fallback


async def write_action_runs(url: str, record: CallRecord, write_ms: float = 0.0) -> str:
    """After the call's record has committed: the call's action runs, in a transaction of their own. Raises on a
    database error (the caller logs it and goes on); never touches the call's own rows. The call is found by the
    carrier's id, as write() made it; a call that is not there writes nothing. A run already written is left alone
    (UNIQUE (workspace_id, capability_id, dedupe_key)), and one the table refuses does not stop the others."""
    runs = list(record.actions)
    if record.tracked:
        runs.append(action_tracking.ActionRun(
            action_tracking.CALL_RECORD, "succeeded", time.time() - write_ms / 1000, round(write_ms),
            result_summary=f"{len(record.turns)} turn(s) written", dedupe_key="call_record"))
    if not runs:
        return "no action runs"
    conn = await agent_db.connect(url)
    try:
        route = record.route or await route_of(conn, record.to_number)
        if route is None:
            return "action runs: not written, the call's workspace is not known"
        kept = refused = 0
        async with conn.transaction():
            await agent_db.enter_workspace(conn, route.workspace_id)
            await conn.execute("SET LOCAL statement_timeout = '1500ms'")
            row = await (await conn.execute("SELECT id FROM calls WHERE provider = %s AND provider_call_id = %s",
                                            (record.provider, record.provider_call_id))).fetchone()
            if row is None:
                return "action runs: not written, the call is not in Postgres"
            call_id = row["id"]
            correlation = _uuid_or(record.outbound_id, call_id) if record.outbound_id else call_id
            for run in runs:
                if not action_tracking.valid(run):
                    refused += 1
                    continue
                try:
                    async with conn.transaction():  # a savepoint: one refused run costs only itself
                        cur = await conn.execute(INSERT_RUN, (
                            route.workspace_id, route.employee_id, call_id, run.capability_id, correlation, run.status,
                            run.error_category or None, run.turn_no, run.duration_ms, run.result_summary or None,
                            run.error_detail or None, _ts(run.started_at), _ts(run.finished_at),
                            f"{call_id}:{run.dedupe_key}"))
                        kept += cur.rowcount
                except psycopg.errors.IntegrityError as exc:
                    refused += 1
                    log.warning("action run %s refused by the table (%s)", run.capability_id, type(exc).__name__)
        return f"action runs: {kept} written" + (f", {refused} refused" if refused else "")
    finally:
        await conn.close()


class CallWriter:
    """Writes call records to Postgres in the background. submit() never waits."""

    def __init__(self, url: str, *, queue_max: int = QUEUE_MAX, timeout_s: float = WRITE_TIMEOUT_S) -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.queue: asyncio.Queue[CallRecord] = asyncio.Queue(maxsize=queue_max)
        self.written = 0
        self.dropped = 0
        self.track_written = 0   # calls whose action runs were written (ACTION_TRACKING=1)
        self.track_dropped = 0   # tracking FAILURES: the write failed or timed out; logged, never retried
        self.track_skipped_queue = 0    # not attempted: more than TRACK_SKIP_IF_WAITING records were waiting
        self.track_skipped_breaker = 0  # not attempted: the circuit breaker is open
        self._track_fails = 0           # failures in a row
        self._breaker_until = 0.0       # monotonic time before which no attempt is made (0: closed)
        self._breaker_open = False      # tripped, and not yet recovered: the next attempt after the pause is the one try
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="call records")

    def submit(self, record: CallRecord) -> bool:
        if self._task is None or self._task.done():
            self.dropped += 1
            log.warning("call record %s dropped: the writer is not running", record.provider_call_id)
            return False
        try:
            self.queue.put_nowait(record)
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            log.warning("call record %s dropped: %d already waiting for Postgres", record.provider_call_id,
                        self.queue.qsize())
            return False

    async def _run(self) -> None:
        while True:
            record = await self.queue.get()
            try:
                began = time.monotonic()
                outcome = await asyncio.wait_for(write(self.url, record), self.timeout_s)
                written_ms = (time.monotonic() - began) * 1000
                self.written += outcome.startswith("written")
                log.info("call record %s: %s", record.provider_call_id, outcome)
                if outcome.startswith("written") and (record.actions or record.tracked):
                    await self.track(record, written_ms)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Postgres down or refusing: log, drop, carry on
                self.dropped += 1
                log.warning("call record %s dropped: %s: %s", record.provider_call_id, type(exc).__name__,
                            str(exc)[:200])
            finally:
                self.queue.task_done()

    async def track(self, record: CallRecord, written_ms: float) -> None:
        """The call's action runs, in a second transaction, once its record is safely committed. Optional: it never
        takes precedence over a call record. Whatever goes wrong here is logged and counted and nothing more: the
        record, its lead and its charge are already written, and nothing is retried. Never raises (except to be
        cancelled).

        Steps aside, counting it, (1) while more than TRACK_SKIP_IF_WAITING records are waiting, so a backlog is
        never made longer by this step, and (2) while the circuit breaker is open: TRACK_BREAKER_FAILS failures in a
        row stop tracking for TRACK_BREAKER_PAUSE_S; after the pause ONE attempt is made (the worker is a single task,
        so no other can run beside it), and its success closes the breaker, its failure reopens it for another pause.
        So a table that is locked or slow costs the call records at most TRACK_BREAKER_FAILS x TRACK_TIMEOUT_S now and
        one TRACK_TIMEOUT_S a minute after that, instead of TRACK_TIMEOUT_S for every record."""
        if self.queue.qsize() > TRACK_SKIP_IF_WAITING:
            self.track_skipped_queue += 1
            return
        if time.monotonic() < self._breaker_until:
            self.track_skipped_breaker += 1
            return
        recovering = self._breaker_open  # the pause is over: this is the one try
        try:
            said = await asyncio.wait_for(write_action_runs(self.url, record, written_ms), TRACK_TIMEOUT_S)
            self.track_written += said.startswith("action runs:") and "not written" not in said
            log.info("call record %s: %s", record.provider_call_id, said)
            if recovering:
                log.warning("action tracking: recovered, writing action runs again")
            self._track_fails, self._breaker_until, self._breaker_open = 0, 0.0, False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tracking is only a record of what happened
            self.track_dropped += 1
            self._track_fails += 1
            log.warning("call record %s: its action runs were not written (%s); the call itself is safe",
                        record.provider_call_id, type(exc).__name__)
            if recovering or self._track_fails >= TRACK_BREAKER_FAILS:
                self._breaker_open = True
                self._breaker_until = time.monotonic() + TRACK_BREAKER_PAUSE_S
                log.warning("action tracking: paused for %g s (%s); call records are unaffected",
                            TRACK_BREAKER_PAUSE_S, "the recovery attempt failed" if recovering
                            else f"{self._track_fails} failures in a row")

    def track_stats(self) -> dict:
        """What tracking has done, for tests and the log: written, failed, skipped for queue pressure, skipped by the breaker."""
        return {"written": self.track_written, "failed": self.track_dropped, "skipped_queue": self.track_skipped_queue,
                "skipped_breaker": self.track_skipped_breaker, "breaker_open": self._breaker_open}

    async def stop(self, wait_s: float = 5.0) -> None:
        """Writes what is waiting, for at most `wait_s`, then stops."""
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self.queue.join(), wait_s)
        except TimeoutError:
            log.warning("%d call record(s) not written before shutdown", self.queue.qsize())
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None


# ---------------------------------------------------------------------- retention


async def prune_database(url: str, days: int = KEEP_DAYS) -> dict:
    conn = await agent_db.connect(url)
    try:
        row = await (await conn.execute("SELECT * FROM prune_call_data(%s)", (days,))).fetchone()
        await conn.commit()
        return dict(row)
    finally:
        await conn.close()


async def prune_test_calls(url: str) -> int:
    conn = await agent_db.connect(url)
    try:
        row = await (await conn.execute("SELECT prune_test_calls() AS n")).fetchone()
        await conn.commit()
        return row["n"]
    finally:
        await conn.close()


def prune_recordings(root: Path, days: int = KEEP_DAYS, now: float | None = None) -> int:
    """Deletes the WAV files (and their timelines) under `root` older than `days`, by when they
    were written. Returns how many files went."""
    cutoff = (now or time.time()) - days * 86400
    gone = 0
    for path in root.glob("*/*"):
        if path.suffix in (".wav", ".json") and path.is_file():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    gone += 1
            except OSError as exc:
                log.warning("could not delete %s: %s", path.name, exc)
    return gone


async def prune_forever(url: str, recordings: Path, days: int = KEEP_DAYS, every_s: float = PRUNE_EVERY_S) -> None:
    """Prunes now, then once every `every_s`. Failures are logged and retried next time."""
    while True:
        async with task_observe.watch("worker.agent_retention", "prune") as w:  # TASK_OBSERVE: notes the pass, changes nothing
            try:
                counts = await asyncio.wait_for(prune_database(url, days), 60)
                log.info("retention: deleted from Postgres %s, older than %d days", counts, days)
            except Exception as exc:  # noqa: BLE001
                w.failed(exc)
                log.warning("retention: Postgres prune failed: %s: %s", type(exc).__name__, str(exc)[:200])
            try:  # browser test calls (migrations/0021): their own 7 days, whatever KEEP_DAYS is
                gone = await asyncio.wait_for(prune_test_calls(url), 60)
                log.info("retention: deleted %d test call(s) older than 7 days", gone)
            except Exception as exc:  # noqa: BLE001
                w.failed(exc)
                log.warning("retention: test calls prune failed: %s: %s", type(exc).__name__, str(exc)[:200])
            try:
                files = await asyncio.to_thread(prune_recordings, recordings, days)
                log.info("retention: deleted %d recording file(s) older than %d days", files, days)
            except Exception as exc:  # noqa: BLE001
                w.failed(exc)
                log.warning("retention: recordings prune failed: %s", exc)
        await asyncio.sleep(every_s)
