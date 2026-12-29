"""Call outcomes (29 Dec 2026, the Live Campaign Monitor's phase 2; migration 0072).

Every Pipeline call gets one outcome row: each try the AI makes, answered or not, and each call a person makes to
us. What happened on the line (status) and the one word the team reads (outcome), with what else the call had
(tags), the details the AI wrote (intent, interest level, concerns), the to-dos it opened and what is next.

  talked    the person spoke: interested, not interested, needs counselling, a fee question, wants the brochure,
            asked to be called back, or a wrong number (pipeline.decide already sorted them; this names it)
  short     picked up, but under 30 seconds or nobody spoke
  no_answer / busy / invalid   Vobiz's hang-up cause on a try nobody picked up (hangup_status); a number that
            doesn't exist isn't tried again
  failed    the call couldn't be placed

Written where the call is settled: pipeline.sort_call (answered calls), the hang-up callback (dashboard/web.py) and
dialer.dial_once (not placed). The team corrects an outcome on the person's page; the first one Callvilo decided
stays as auto_outcome. Rows are keyed by the call or by (outbound call, try): written twice, nothing doubles.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dashboard import activity, pipeline
from dashboard.auth import Session
from dashboard.db import Database

Refused = pipeline.Refused

# key -> (label, tone): the order the page lists them in
OUTCOMES = {
    "interested": ("Interested", "ok"),
    "needs_counselling": ("Needs counselling", "info"),
    "callback_requested": ("Call back asked", "info"),
    "fee_enquiry": ("Fee question", "warn"),
    "brochure_requested": ("Wants the brochure", "info"),
    "not_interested": ("Not interested", "no"),
    "wrong_number": ("Wrong number", "no"),
    "short_call": ("Hung up early", "quiet"),
    "no_answer": ("No answer", "quiet"),
    "busy": ("Busy", "quiet"),
    "invalid_number": ("Invalid number", "no"),
    "failed": ("Call failed", "no"),
}
TALKED = ("interested", "needs_counselling", "callback_requested", "fee_enquiry", "brochure_requested",
          "not_interested", "wrong_number")
CORRECTABLE = tuple(OUTCOMES)
STATUS_OF = {"no_answer": "no_answer", "busy": "busy", "invalid_number": "invalid", "failed": "failed",
             "short_call": "short"}
BROCHURE_TASKS = ("send_brochure", "send_college_brochure", "send_course", "send_course_list", "send_timings")
DECIDING = ("decision_pending", "follow_up_later", "meeting_proposed")
SHORT_LISTS = ("contact_attempted", "college_contacted")


def label(outcome: str) -> str:
    return OUTCOMES.get(outcome, (outcome.replace("_", " ").capitalize(),))[0]


# ------------------------------------------------------------------ what a call was


def hangup_status(form: dict) -> tuple[str, str]:
    """(no_answer / busy / invalid_number / failed, the cause as Vobiz said it) from the hang-up callback of a try
    nobody picked up. Vobiz is Plivo-like (HangupCause, HangupCauseName, HangupCauseCode); any field named like
    that counts. A cause not recognised is a no answer, as before 29 Dec 2026."""
    said = " ".join(str(v) for k, v in form.items() if "hangupcause" in k.lower().replace("_", ""))[:120].strip()
    text = said.lower().replace("_", " ")
    if any(w in text for w in ("busy", "rejected", "declined", "user busy")):
        return "busy", said
    if any(w in text for w in ("unallocated", "invalid", "unknown destination", "not exist", "does not exist",
                               "number changed", "no route", "not reachable number")):
        return "invalid_number", said
    if any(w in text for w in ("no answer", "no user response", "timeout", "ring timeout", "scheduled hangup",
                               "not answered", "originator cancel", "normal clearing")) or not text:
        return "no_answer", said
    if any(w in text for w in ("failure", "failed", "congestion", "network", "unavailable", "temporar")):
        return "failed", said
    return "no_answer", said


def talked_outcome(facts: pipeline.CallFacts, d: pipeline.Decision) -> tuple[str, str, list[str]]:
    """(status, outcome, tags) of an answered call, from what pipeline.decide made of it."""
    kinds = {t.kind for t in d.tasks}
    if d.segment in SHORT_LISTS:
        return "short", "short_call", []
    found = []
    if facts.opted_out or d.segment in ("not_interested", "college_not_interested"):
        found.append("not_interested")
    if d.segment == "wrong_number":
        found.append("wrong_number")
    if d.segment in ("interested", "resume_pending", "resume_received", "qualified", "enrolled", "college_interested",
                     "requirement_identified", "meeting_booked", "meeting_completed", "proposal",
                     "partnership_confirmed"):
        found.append("interested")
    if facts.outcome == "call_back" or "agreed_callback" in kinds:
        found.append("callback_requested")
    if "price_callback" in kinds:
        found.append("fee_enquiry")
    if d.segment in DECIDING:
        found.append("needs_counselling")
    if kinds & set(BROCHURE_TASKS):
        found.append("brochure_requested")
    if not found:
        found.append("needs_counselling")
    order = ("not_interested", "wrong_number", "interested", "callback_requested", "fee_enquiry", "needs_counselling",
             "brochure_requested")
    found = sorted(dict.fromkeys(found), key=order.index)
    tags = [t for t in found[1:] if found[0] not in ("not_interested", "wrong_number")]
    return "talked", found[0], tags


def _text(value) -> str:
    return " ".join(str(value or "").split())


def call_notes(fields: dict, d: pipeline.Decision) -> dict:
    """intent, interest level, concerns, follow-up and next action from the call's details and its to-dos."""
    who = {"student": "Student", "hod": "HOD", "parent": "Parent", "placement_officer": "Placement officer",
           "principal": "Principal", "job_seeker": "Job seeker"}
    kind = _text(fields.get("caller_type"))
    intent = " · ".join(x for x in (who.get(kind.lower(), kind.capitalize()), _text(fields.get("goal")),
                                    _text(fields.get("interest"))) if x)
    questions = " · ".join(x for x in (_text(fields.get("objections")), _text(fields.get("requirements"))) if x)
    follow = "; ".join(t.title for t in d.tasks)
    nxt = _text(fields.get("next_step")) or (d.tasks[0].title if d.tasks else "")
    return {"intent": intent[:200], "interest_level": _text(fields.get("interest_level"))[:40],
            "questions": questions[:400], "follow_up": follow[:400], "next_action": nxt[:300]}


# ------------------------------------------------------------------ writing them


async def record_call(q, *, person_id, call_id, facts: pipeline.CallFacts, d: pipeline.Decision | None,
                      placed: dict | None) -> None:
    """An answered call (or a call to us), in the workspace's transaction (pipeline.sort_call). `d`: None when the
    AI's call was picked up but nobody spoke."""
    if d is None:
        status, outcome, tags, notes = "short", "short_call", [], {}
    else:
        status, outcome, tags = talked_outcome(facts, d)
        notes = call_notes(facts.fields or {}, d)
    task = await q.one("SELECT id, run_id FROM pipeline_tasks WHERE workspace_id = %(ws)s AND id = %(t)s",
                       t=placed["pipeline_task_id"]) if placed and placed.get("pipeline_task_id") else None
    attempt = (await q.one("SELECT attempts FROM outbound_calls WHERE workspace_id = %(ws)s AND id = %(o)s",
                           o=placed["id"]))["attempts"] if placed and placed.get("id") else 0
    ended = facts.started_at + timedelta(seconds=facts.duration_s or 0)
    await q.execute(
        "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, run_id, task_id, outbound_id, call_id, attempt,"
        " direction, step, started_at, ended_at, duration_s, status, outcome, auto_outcome, tags, summary, intent,"
        " interest_level, questions, follow_up, next_action) VALUES (%(ws)s, %(p)s, %(run)s, %(task)s, %(o)s, %(c)s,"
        " %(a)s, %(dir)s, %(step)s, %(at)s, %(end)s, %(dur)s, %(st)s, %(out)s, %(out)s, %(tags)s, %(sum)s, %(intent)s,"
        " %(level)s, %(qs)s, %(follow)s, %(next)s) ON CONFLICT (call_id) WHERE call_id IS NOT NULL DO NOTHING",
        p=person_id, run=task["run_id"] if task else None, task=task["id"] if task else None,
        o=placed.get("id") if placed else None, c=call_id, a=min(int(attempt or 0), 10),
        dir="outbound" if facts.direction == "outbound" else "inbound",
        step=(placed or {}).get("pipeline_step", "")[:40], at=facts.started_at, end=ended, dur=facts.duration_s,
        st=status, out=outcome, tags=tags, sum=(facts.summary or "")[:1000], intent=notes.get("intent", ""),
        level=notes.get("interest_level", ""), qs=notes.get("questions", ""), follow=notes.get("follow_up", ""),
        next=notes.get("next_action", ""))


async def record_try(db: Database, workspace_id, outbound_id: str, outcome: str, cause: str = "",
                     why: str = "") -> None:
    """A try nobody picked up, or one that couldn't be placed (only the Pipeline's calls)."""
    async with db.workspace(workspace_id, None) as q:
        row = await q.one(
            "SELECT o.id, o.attempts, o.last_try_at, o.pipeline_step, t.id AS task_id, t.run_id, t.person_id"
            " FROM outbound_calls o JOIN pipeline_tasks t ON t.id = o.pipeline_task_id AND t.workspace_id = o.workspace_id"
            " WHERE o.workspace_id = %(ws)s AND o.id = %(o)s AND o.purpose = 'pipeline'", o=outbound_id)
        if row is None:
            return
        now = datetime.now(timezone.utc)
        await q.execute(
            "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, run_id, task_id, outbound_id, attempt,"
            " direction, step, started_at, ended_at, status, outcome, auto_outcome, hangup_cause, summary)"
            " VALUES (%(ws)s, %(p)s, %(run)s, %(t)s, %(o)s, %(a)s, 'outbound', %(step)s, %(at)s, %(end)s, %(st)s,"
            " %(out)s, %(out)s, %(cause)s, %(why)s)"
            " ON CONFLICT (outbound_id, attempt) WHERE call_id IS NULL AND outbound_id IS NOT NULL DO NOTHING",
            p=row["person_id"], run=row["run_id"], t=row["task_id"], o=row["id"], a=min(int(row["attempts"] or 0), 10),
            step=row["pipeline_step"][:40], at=row["last_try_at"] or now, end=now, st=STATUS_OF[outcome],
            out=outcome, cause=cause[:120], why=why[:1000])


# ------------------------------------------------------------------ reading and correcting


async def person_outcomes(db: Database, session: Session, person_id) -> list[dict]:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return await for_person(q, person_id)


async def for_person(q, person_id) -> list[dict]:
    rows = await q.all("SELECT * FROM pipeline_call_outcomes WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                       " ORDER BY started_at DESC, created_at DESC LIMIT 30", p=person_id)
    for r in rows:
        r["label"], r["tone"] = OUTCOMES[r["outcome"]]
        r["auto_label"] = label(r["auto_outcome"])
        r["tag_labels"] = [label(t) for t in r["tags"] if t in OUTCOMES]
    return rows


def distribution(outcomes: list[str]) -> list[dict]:
    """[{key, label, tone, n, pct}] for the outcomes there are, in the page's order; pct of all of them."""
    total = len(outcomes)
    out = []
    for key, (name, tone) in OUTCOMES.items():
        n = outcomes.count(key)
        if n:
            out.append({"key": key, "label": name, "tone": tone, "n": n, "pct": round(100 * n / total, 1)})
    return out


async def correct(db: Database, session: Session, outcome_id: str, outcome: str, note: str,
                  ip: str | None) -> str:
    """The team's word on a call's outcome; returns the person's id. auto_outcome keeps Callvilo's."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can correct a call's outcome.")
    if outcome not in CORRECTABLE:
        raise Refused("Choose one of the outcomes.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        try:
            row = await q.one("SELECT id, person_id, outcome FROM pipeline_call_outcomes WHERE workspace_id = %(ws)s"
                              " AND id = %(id)s FOR UPDATE", id=outcome_id)
        except Exception:  # noqa: BLE001 - not a uuid
            row = None
        if row is None:
            raise Refused("That call isn't in this workspace.")
        who = (session.name or "the team")[:120]
        await q.execute("UPDATE pipeline_call_outcomes SET outcome = %(o)s, corrected_by_name = %(w)s,"
                        " corrected_at = now(), correction_note = %(n)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        o=outcome, w=who, n=_text(note)[:300], id=row["id"])
        if row["outcome"] != outcome:
            await pipeline._team_event(q, session, row["person_id"], f"Call outcome corrected by {who}:"
                                       f" {label(row['outcome'])} → {label(outcome)}"
                                       + (f" ({_text(note)[:200]})" if _text(note) else "") + ".")
        await activity.add(q, session, "pipeline.outcome_corrected", target="A call's outcome",
                           before=label(row["outcome"]), after=label(outcome), ip=ip)
    return str(row["person_id"])
