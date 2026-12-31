"""Live calling (29 Dec 2026, the Live Campaign Monitor's phase 1): the runs Start calling makes, and their page.

A run is one press of Start calling on the Students or the Colleges list (migration 0071 pipeline_runs): the first
calls it opened (pipeline_tasks.run_id), who started it, and its state. Pressing Start calling again while the list
has a running run adds the new people to it: never two runs of one list at once.

  running    its calls are queued as they fall due and dialled one at a time, in calling hours, while our Vobiz wallet
             allows (dashboard/pipeline_calls.py queue_for, dashboard/dialer.py)
  paused     nothing more is queued; calls already queued wait (their due time moved PAUSED_AHEAD on); a call in
             progress finishes. Resume puts them back: due now, or after the retry gap of their last try
  stopped    the calls not made are cancelled and those people wait for Start calling again
  completed  every first call of the run came to an end (settled when its page is read)

Every figure on the page is counted from the records: the run's to-dos, their outbound calls and the calls they
made, the people's lists and their timeline. Nothing is estimated or made up.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dashboard import (activity, calls_out, pipeline, pipeline_bookings, pipeline_calls, pipeline_outcomes,
                       pipeline_train, pipeline_wa_auto)
from dashboard.auth import Session
from dashboard.db import Database

Refused = pipeline.Refused
STATES = {"running": "Running", "paused": "Paused", "stopped": "Stopped", "completed": "Completed"}
SHEET_TITLES = {"students": "Students", "colleges": "Colleges"}
PAUSED_AHEAD = timedelta(days=36500)  # a paused run's queued calls: due this far ahead (never claimed)
PAUSED_IF_AFTER = timedelta(days=3650)  # a queued call due further ahead than this is a paused one
QUEUE_SHOWN = 5
RESULTS_SHOWN = 8
ACTIVITY_SHOWN = 14
# The lists a talked-to person can be on, grouped as the page counts them
INTERESTED = ("interested", "resume_pending", "resume_received", "qualified", "enrolled", "college_interested",
              "requirement_identified", "meeting_proposed", "meeting_booked", "meeting_completed", "proposal",
              "partnership_confirmed")
DECIDING = ("decision_pending", "follow_up_later")
NOT_INTERESTED = ("not_interested", "college_not_interested")


# ------------------------------------------------------------------ making runs (from Start calling)


async def run_for(q, session: Session, sheet: str, people: int) -> str:
    """The id of the list's running run, with `people` more; a new run if the list has none. Refused while the
    list's run is paused (Resume or Stop it first). In the caller's workspace transaction."""
    live = await q.one("SELECT id, state FROM pipeline_runs WHERE workspace_id = %(ws)s AND sheet = %(s)s"
                       " AND state IN ('running', 'paused') FOR UPDATE", s=sheet)
    if live and live["state"] == "paused":
        raise Refused(f"The {SHEET_TITLES[sheet]} list's calls are paused. Resume them on Live calling, or stop"
                      " them, before starting more.")
    if live:
        await q.execute("UPDATE pipeline_runs SET people = people + %(n)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        n=people, id=live["id"])
        return str(live["id"])
    employee = await q.one("SELECT id FROM employees WHERE workspace_id = %(ws)s AND job_type = %(j)s"
                           " ORDER BY (status = 'live') DESC, created_at LIMIT 1", j=pipeline_train.PLACEMENT_JOB)
    row = await q.one("INSERT INTO pipeline_runs (workspace_id, sheet, employee_id, people, started_by, started_by_name)"
                      " VALUES (%(ws)s, %(s)s, %(e)s, %(n)s, %(u)s, %(name)s) RETURNING id", s=sheet,
                      e=employee["id"] if employee else None, n=people, u=session.user_id,
                      name=(session.name or "the team")[:120])
    return str(row["id"])


# ------------------------------------------------------------------ Pause, Resume, Stop


async def _the_run(q, run_id: str) -> dict:
    try:
        row = await q.one("SELECT * FROM pipeline_runs WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE",
                          id=run_id)
    except Exception:  # noqa: BLE001 - not a uuid
        row = None
    if row is None:
        raise Refused("That calling run isn't in this workspace.")
    return row


def _can(session: Session) -> None:
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can pause, resume or stop the calls.")


async def pause(db: Database, session: Session, run_id: str, ip: str | None) -> None:
    _can(session)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline.control_lock(q)
        run = await _the_run(q, run_id)
        if run["state"] != "running":
            raise Refused(f"These calls are {STATES[run['state']].lower()}, so they can't be paused.")
        await q.execute("UPDATE pipeline_runs SET state = 'paused', paused_at = now() WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", id=run["id"])
        held = await q.all(
            "UPDATE outbound_calls o SET due_at = now() + %(ahead)s FROM pipeline_tasks t"
            " WHERE o.workspace_id = %(ws)s AND t.workspace_id = %(ws)s AND o.pipeline_task_id = t.id"
            " AND t.run_id = %(id)s AND o.status = 'queued' RETURNING o.id", id=run["id"], ahead=PAUSED_AHEAD)
        await activity.add(q, session, "pipeline.run_paused", target=f"Live calling: the {SHEET_TITLES[run['sheet']]}"
                           " list", after=f"{len(held)} queued calls held", ip=ip)


async def resume(db: Database, session: Session, run_id: str, ip: str | None) -> None:
    _can(session)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline.control_lock(q)
        run = await _the_run(q, run_id)
        if run["state"] != "paused":
            raise Refused(f"These calls are {STATES[run['state']].lower()}, not paused.")
        await q.execute("UPDATE pipeline_runs SET state = 'running', paused_at = NULL WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", id=run["id"])
        gap = await q.one("SELECT retry_gap_min FROM callout_settings WHERE workspace_id = %(ws)s")
        back = await q.all(
            "UPDATE outbound_calls o SET due_at = greatest(now(), coalesce(o.last_try_at + make_interval(mins => %(gap)s),"
            " now())) FROM pipeline_tasks t WHERE o.workspace_id = %(ws)s AND t.workspace_id = %(ws)s"
            " AND o.pipeline_task_id = t.id AND t.run_id = %(id)s AND o.status = 'queued'"
            " AND o.due_at > now() + %(after)s RETURNING o.id", id=run["id"], after=PAUSED_IF_AFTER,
            gap=int(gap["retry_gap_min"]) if gap else 120)
        await activity.add(q, session, "pipeline.run_resumed", target=f"Live calling: the {SHEET_TITLES[run['sheet']]}"
                           " list", after=f"{len(back)} queued calls back", ip=ip)


async def stop(db: Database, session: Session, run_id: str, ip: str | None) -> int:
    """Cancels the run's calls not yet made (a call in progress finishes); those people wait for Start calling
    again. How many were cancelled."""
    _can(session)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline.control_lock(q)
        run = await _the_run(q, run_id)
        if run["state"] not in ("running", "paused"):
            raise Refused(f"These calls are already {STATES[run['state']].lower()}.")
        who = (session.name or "the team")[:120]
        cancelled = await q.all(
            "UPDATE pipeline_tasks t SET status = 'cancelled', done_at = now(), result = %(r)s"
            " WHERE t.workspace_id = %(ws)s AND t.run_id = %(id)s AND t.status = 'open'"
            " AND NOT EXISTS (SELECT 1 FROM outbound_calls o WHERE o.workspace_id = %(ws)s AND o.pipeline_task_id = t.id"
            " AND o.status = 'calling') RETURNING t.id, t.person_id", id=run["id"],
            r=f"Stopped by {who} on Live calling: not called")
        ids = [c["id"] for c in cancelled]
        if ids:
            await q.execute("UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), result = 'Stopped'"
                            " WHERE workspace_id = %(ws)s AND pipeline_task_id = ANY(%(ids)s) AND status = 'queued'",
                            ids=ids)
            people = list({c["person_id"] for c in cancelled})
            await q.execute("UPDATE pipeline_people SET ready_to_call = true, updated_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = ANY(%(p)s) AND NOT no_contact", p=people)
            for p in people:
                await pipeline._team_event(q, session, p, f"Calls stopped by {who}: not called, waits for Start"
                                                          " calling again.")
        # The WhatsApps the run's calls led to, not sent yet (those sent stay as they are)
        messages = await q.all(
            "UPDATE pipeline_tasks SET status = 'cancelled', done_at = now(), result = %(r)s"
            " WHERE workspace_id = %(ws)s AND from_run_id = %(id)s AND status = 'open' AND owner = 'ai'"
            " RETURNING person_id", id=run["id"], r=f"Stopped by {who} on Live calling: not sent")
        for p in {m["person_id"] for m in messages}:
            await pipeline.refresh_summary(q, p)
        await q.execute("UPDATE pipeline_runs SET state = 'stopped', paused_at = NULL, ended_at = now(),"
                        " ended_by_name = %(who)s WHERE workspace_id = %(ws)s AND id = %(id)s", who=who, id=run["id"])
        await activity.add(q, session, "pipeline.run_stopped", target=f"Live calling: the {SHEET_TITLES[run['sheet']]}"
                           " list", after=f"{len(ids)} calls not made", ip=ip)
    return len(ids)


# ------------------------------------------------------------------ the page


async def latest(db: Database, session: Session) -> str | None:
    """The run Live calling opens on: the newest running or paused one, else the newest."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT id FROM pipeline_runs WHERE workspace_id = %(ws)s"
                          " ORDER BY (state IN ('running', 'paused')) DESC, started_at DESC LIMIT 1")
    return str(row["id"]) if row else None


async def _settle(q, run: dict) -> dict:
    """A running or paused run with no open first call left is completed."""
    if run["state"] not in ("running", "paused"):
        return run
    left = await q.one("SELECT count(*) AS n FROM pipeline_tasks WHERE workspace_id = %(ws)s AND run_id = %(id)s"
                       " AND status = 'open'", id=run["id"])
    if left["n"] or not run["people"]:
        return run
    if run["state"] == "paused" and await q.one(
            "SELECT 1 AS yes FROM pipeline_tasks WHERE workspace_id = %(ws)s AND from_run_id = %(id)s"
            " AND status = 'open' AND owner = 'ai' LIMIT 1", id=run["id"]):
        return run  # WhatsApps still held: completing it would send them
    return await q.one("UPDATE pipeline_runs SET state = 'completed', paused_at = NULL, ended_at = now()"
                       " WHERE workspace_id = %(ws)s AND id = %(id)s RETURNING *", id=run["id"])


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _span(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes:02d}m"
    return f"{hours // 24}d {hours % 24}h"


async def view(db: Database, session: Session, run_id: str | None, now: datetime, held: bool) -> dict:
    """The Live calling page: the run's state and why, its figures, the call in progress, the queue, the latest
    results and the activity. `held`: our Vobiz wallet holds every call back (dialer.WalletGuard)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        runs = await q.all("SELECT id, sheet, state, people, started_at FROM pipeline_runs WHERE workspace_id = %(ws)s"
                           " ORDER BY started_at DESC LIMIT 12")
        if run_id is None:
            return {"run": None, "runs": runs, "tz": tz}
        run = await _settle(q, await _the_run(q, run_id))
        employee = await q.one("SELECT name, status FROM employees WHERE workspace_id = %(ws)s AND id = %(e)s",
                               e=run["employee_id"]) if run["employee_id"] else None
        await q.execute("INSERT INTO callout_settings (workspace_id) VALUES (%(ws)s) ON CONFLICT DO NOTHING")
        hours = await q.one("SELECT from_time, to_time, days FROM callout_settings WHERE workspace_id = %(ws)s")
        rows = await q.all(
            "SELECT t.id, t.status, t.result, t.due_at, t.done_at, t.person_id, p.name, p.phone, p.segment,"
            " o.status AS call_status, o.due_at AS call_due, o.attempts, o.last_try_at, o.answered_at, o.closed_at,"
            " o.result AS call_result, o.result_call_id, c.duration_s"
            " FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = t.workspace_id"
            " LEFT JOIN LATERAL (SELECT * FROM outbound_calls o WHERE o.workspace_id = t.workspace_id"
            "   AND o.pipeline_task_id = t.id ORDER BY o.created_at DESC LIMIT 1) o ON true"
            " LEFT JOIN calls c ON c.id = o.result_call_id AND c.workspace_id = t.workspace_id"
            " WHERE t.workspace_id = %(ws)s AND t.run_id = %(id)s ORDER BY coalesce(o.due_at, t.due_at), t.created_at",
            id=run["id"])
        latest_outcome = {r["task_id"]: r["outcome"] for r in await q.all(
            "SELECT DISTINCT ON (task_id) task_id, outcome FROM pipeline_call_outcomes WHERE workspace_id = %(ws)s"
            " AND run_id = %(id)s AND task_id IS NOT NULL ORDER BY task_id, started_at DESC, created_at DESC",
            id=run["id"])}
        person_ids = list({r["person_id"] for r in rows})
        callbacks = (await q.one(
            "SELECT count(DISTINCT person_id) AS n FROM pipeline_tasks WHERE workspace_id = %(ws)s"
            " AND person_id = ANY(%(p)s) AND status = 'open' AND kind IN ('agreed_callback', 'short_callback')",
            p=person_ids))["n"]
        events = await q.all(
            "SELECT e.kind, e.summary, e.at, e.person_id, p.name, p.phone FROM pipeline_events e"
            " JOIN pipeline_people p ON p.id = e.person_id AND p.workspace_id = e.workspace_id"
            " WHERE e.workspace_id = %(ws)s AND e.person_id = ANY(%(p)s) AND e.at >= %(since)s"
            " ORDER BY e.at DESC LIMIT %(n)s", p=person_ids, since=run["started_at"], n=ACTIVITY_SHOWN)
        wa = await pipeline_wa_auto.run_messages(q, run, person_ids, tz)  # phase 3: the run's WhatsApps
        booked = await pipeline_bookings.run_counts(q, run, person_ids)  # phase 4: what the team booked
        team = await q.one("SELECT on_, cardinality(recipients) AS people FROM pipeline_team_settings"
                           " WHERE workspace_id = %(ws)s")  # phase 5: the team's WhatsApp updates
        wa_rules = pipeline_wa_auto.rules_view((await q.one("SELECT pipeline_rules FROM workspaces"
                                                            " WHERE id = %(ws)s"))["pipeline_rules"])

    total = len(rows)
    calling = [r for r in rows if r["call_status"] == "calling"]
    open_rows = [r for r in rows if r["status"] == "open"]
    waiting = [r for r in open_rows if r["call_status"] != "calling"]
    talked = [r for r in rows if r["status"] != "open" and r["answered_at"] is not None]
    not_reached = [r for r in rows if r["status"] != "open" and r["answered_at"] is None
                   and r["call_status"] in ("gave_up", "done")]
    cancelled = [r for r in rows if r["status"] == "cancelled" and r not in not_reached]
    done = total - len(open_rows)
    segs = [r["segment"] for r in talked]
    durations = [r["duration_s"] for r in talked if r["duration_s"]]
    end = run["ended_at"] or now
    elapsed_h = max((end - run["started_at"]).total_seconds() / 3600, 1 / 60)
    tried = len(talked) + len(not_reached)

    figures = {
        "total": total, "done": done, "remaining": len(waiting), "calling": len(calling), "talked": len(talked),
        "not_reached": len(not_reached), "cancelled": len(cancelled),
        "interested": sum(s in INTERESTED for s in segs), "deciding": sum(s in DECIDING for s in segs),
        "not_interested": sum(s in NOT_INTERESTED for s in segs), "wrong": segs.count("wrong_number"),
        "callbacks": callbacks, "percent": round(100 * done / total) if total else 0,
        "avg": _clock(sum(durations) / len(durations)) if durations else "—",
        "running": _span(end - run["started_at"]), "per_hour": round(tried / elapsed_h, 1) if tried else 0,
        "reach_rate": round(100 * len(talked) / tried) if tried else None,
        "interest_rate": round(100 * sum(s in INTERESTED for s in segs) / len(talked)) if talked else None,
    }

    # why it is or isn't calling now, in one line
    state, reason = run["state"], ""
    window = None
    if hours:
        window = calls_out.window_start(now, {"from_time": hours["from_time"], "to_time": hours["to_time"],
                                              "days": hours["days"]}, tz)
    if state == "running":
        if calling:
            reason = "Calling now"
        elif not waiting:
            reason = "Finishing: the last calls are being wrapped up"
        elif held:
            reason = "Waiting: Callvilo's calling balance is low, so no call goes out yet. Calls start by themselves" \
                     " within 5 minutes of a top-up."
        elif window is None:
            reason = "Waiting: no calling days are set (Calls page, calling hours)"
        elif window > now + timedelta(minutes=1):
            reason = f"Waiting for the calling hours: the next call goes out {pipeline_calls._when(window, tz)}"
        else:
            reason = "Running: the next call goes out within a minute"
    elif state == "paused":
        reason = f"Paused since {run['paused_at'].astimezone(tz).strftime('%-d %b, %-I:%M %p')}: nothing new is dialled"
    elif state == "stopped":
        reason = f"Stopped by {run['ended_by_name'] or 'the team'}, {run['ended_at'].astimezone(tz).strftime('%-d %b, %-I:%M %p')}"
    else:
        reason = f"Completed {run['ended_at'].astimezone(tz).strftime('%-d %b, %-I:%M %p')}: every first call came to an end"

    current = [{"who": r["name"] or pipeline_calls.mask(r["phone"]), "phone": pipeline_calls.mask(r["phone"]),
                "person_id": r["person_id"], "connected": r["answered_at"] is not None,
                "since": (r["answered_at"] or r["last_try_at"] or now).astimezone(timezone.utc).isoformat()}
               for r in calling]
    queue = []
    for n, r in enumerate(waiting[:QUEUE_SHOWN]):
        if r["call_status"] == "queued" and r["call_due"] and r["call_due"] > now + PAUSED_IF_AFTER:
            label = "Paused"
        elif r["call_status"] == "queued" and r["call_due"] and r["call_due"] > now + timedelta(minutes=1):
            label = f"Try {r['attempts'] + 1} {pipeline_calls._when(r['call_due'], tz)}" if r["attempts"] \
                else pipeline_calls._when(r["call_due"], tz)
        else:
            label = "Next" if n == 0 and state == "running" and not held else "In queue"
        queue.append({"who": r["name"] or pipeline_calls.mask(r["phone"]),
                      "phone": pipeline_calls.mask(r["phone"]) if r["name"] else "",
                      "person_id": r["person_id"], "label": label, "next": label == "Next"})
    results = []
    for r in sorted((r for r in rows if r["status"] != "open"), key=lambda r: r["done_at"] or r["closed_at"] or now,
                    reverse=True)[:RESULTS_SHOWN]:
        said = latest_outcome.get(r["id"])
        if said and r["answered_at"] is not None:
            what, tone = "Talked" + (f" {_clock(r['duration_s'])}" if r["duration_s"] else "") \
                + f" · {pipeline_outcomes.label(said)}", "ok"
        elif said and r in not_reached:
            name = pipeline_outcomes.label(said)
            what = r["call_result"] if (r["call_result"] or "").startswith(name) else \
                name + (f" ({r['call_result']})" if r["call_result"] else "")
            tone = "warn"
        elif r["answered_at"] is not None:
            what, tone = "Talked" + (f" {_clock(r['duration_s'])}" if r["duration_s"] else "") + (
                f" · {pipeline._label(r['segment'])}" if r["segment"] else ""), "ok"
        elif r in not_reached:
            what, tone = "Not reached" + (f": {r['call_result']}" if r["call_result"] else ""), "warn"
        else:
            what, tone = (r["result"] or "Cancelled")[:90], "quiet"
        results.append({"who": r["name"] or pipeline_calls.mask(r["phone"]), "person_id": r["person_id"],
                        "what": what, "tone": tone, "at": r["done_at"] or r["closed_at"]})
    feed = [{"kind": e["kind"], "summary": e["summary"], "at": e["at"], "person_id": e["person_id"],
             "who": e["name"] or pipeline_calls.mask(e["phone"])} for e in events]
    unreached = [latest_outcome.get(r["id"]) for r in not_reached]
    figures["not_reached_why"] = " · ".join(f"{pipeline_outcomes.label(k)} {unreached.count(k)}"
                                            for k in ("no_answer", "busy", "invalid_number", "failed") if k in unreached)
    dist = pipeline_outcomes.distribution([latest_outcome[r["id"]] for r in rows if r["id"] in latest_outcome])
    return {"booked": booked, "team": {"on": bool(team and team["on_"]), "people": team["people"] if team else 0},
            "wa": wa, "wa_rules": [r for r in wa_rules if r["switchable"]],
            "dist": dist, "dist_total": sum(d["n"] for d in dist), "run": run, "runs": runs, "tz": tz, "state": state, "state_label": STATES[state], "reason": reason,
            "sheet_title": SHEET_TITLES[run["sheet"]], "employee": employee, "figures": figures, "current": current,
            "queue": queue, "queue_more": max(0, len(waiting) - QUEUE_SHOWN), "results": results, "feed": feed,
            "live": state in ("running", "paused"), "held": held}
