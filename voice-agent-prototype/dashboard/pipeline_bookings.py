"""Bookings and admissions (29 Dec 2026, the Live Campaign Monitor's phase 4; migration 0073).

Three tracks the team keeps: counselling (a student or a parent), meetings (a college HOD) and admissions (a
student). Only the team makes or moves one: an interested student is not a booking, and a booking is not an
admission. The Bookings page suggests people who look ready (undecided after a call, a meeting proposed, a resume
in) but counts none of them.

Tied to what was there: a meeting booked with a time is Set meeting (pipeline.set_meeting: meeting_at, Meeting
booked, the reminder call the day before), and Set meeting writes the booked meeting; an admission confirmed with a
batch is Mark enrolled (pipeline.enrol: the batch reminder and the feedback call), and Mark enrolled writes the
confirmed admission. Every change goes on the person's timeline and in the activity log.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dashboard import activity, pipeline
from dashboard.auth import Session
from dashboard.db import Database

Refused = pipeline.Refused

TRACKS = {"counselling": "Counselling", "meeting": "Meetings", "admission": "Admissions"}
ONE = {"counselling": "Counselling", "meeting": "Meeting", "admission": "Admission"}
# track -> status -> (label, tone)
STATUSES = {
    "counselling": {"requested": ("Requested", "info"), "pending": ("Pending confirmation", "warn"),
                    "confirmed": ("Confirmed", "ok"), "rescheduled": ("Rescheduled", "warn"),
                    "completed": ("Completed", "ok"), "no_show": ("No-show", "no"), "cancelled": ("Cancelled", "quiet")},
    "meeting": {"requested": ("Meeting requested", "info"), "booked": ("Meeting booked", "ok"),
                "completed": ("Meeting completed", "ok"), "follow_up": ("Follow-up required", "warn"),
                "cancelled": ("Cancelled", "quiet")},
    "admission": {"interested": ("Interested", "info"), "application": ("Application started", "info"),
                  "documents": ("Documents pending", "warn"), "confirmed": ("Admission confirmed", "ok"),
                  "withdrawn": ("Withdrawn", "quiet")},
}
CLOSED = ("cancelled", "completed", "no_show", "withdrawn")
NEEDS_TIME = {("counselling", "confirmed"), ("counselling", "rescheduled"), ("meeting", "booked")}
UPCOMING = ("requested", "pending", "confirmed", "rescheduled", "booked")
MODES = {"": "", "in_person": "In person", "phone": "By phone", "online": "Online"}
FIRST = {"counselling": "requested", "meeting": "requested", "admission": "interested"}
# who looks ready for one (suggested, never counted): their lists
READY = {"counselling": ("decision_pending", "interested", "resume_pending", "resume_received"),
         "meeting": ("college_interested", "requirement_identified", "meeting_proposed"),
         "admission": ("qualified", "resume_received")}
SHOWN = 100


def label(track: str, status: str) -> str:
    return STATUSES.get(track, {}).get(status, (status.replace("_", " ").capitalize(),))[0]


def tone(track: str, status: str) -> str:
    return STATUSES.get(track, {}).get(status, ("", "info"))[1]


def fits(track: str, kind: str) -> bool:
    return track == "counselling" or (track == "meeting") == (kind == "hod")


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _when(at: datetime | None, tz: ZoneInfo) -> str:
    if at is None:
        return ""
    local = at.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b}, {local.hour % 12 or 12}:{local.minute:02d} " \
           f"{'am' if local.hour < 12 else 'pm'}"


async def _open(q, person_id, track: str) -> dict | None:
    """The person's open booking in a track (their admission, for admissions)."""
    if track == "admission":
        return await q.one("SELECT * FROM pipeline_bookings WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                           " AND track = 'admission' FOR UPDATE", p=person_id)
    return await q.one("SELECT * FROM pipeline_bookings WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                       " AND track = %(t)s AND status <> ALL(%(c)s) FOR UPDATE", p=person_id, t=track, c=list(CLOSED))


async def _run_of(q, person_id):
    row = await q.one("SELECT t.run_id FROM pipeline_tasks t JOIN pipeline_runs r ON r.id = t.run_id"
                      " WHERE t.workspace_id = %(ws)s AND t.person_id = %(p)s ORDER BY r.started_at DESC LIMIT 1",
                      p=person_id)
    return row["run_id"] if row else None


async def _write(q, session: Session, person: dict, track: str, status: str, *, row: dict | None = None,
                 at=None, mode: str = "", batch_id=None, note: str = "", assignee=None) -> dict:
    """Inserts the booking, or updates `row`; at, mode, batch and assignee given as None / "" keep what it had."""
    who = (session.name or "the team")[:120]
    if row is None:
        return await q.one(
            "INSERT INTO pipeline_bookings (workspace_id, person_id, track, status, at, mode, batch_id, assignee, note,"
            " run_id, created_by, created_by_name, updated_by_name) VALUES (%(ws)s, %(p)s, %(t)s, %(s)s, %(at)s,"
            " %(m)s, %(b)s, %(a)s, %(n)s, %(r)s, %(u)s, %(w)s, %(w)s) RETURNING *",
            p=person["id"], t=track, s=status, at=at, m=mode, b=batch_id, a=assignee, n=note[:500],
            r=await _run_of(q, person["id"]), u=session.user_id, w=who)
    return await q.one(
        "UPDATE pipeline_bookings SET status = %(s)s, at = coalesce(%(at)s, at),"
        " mode = CASE WHEN %(m)s <> '' THEN %(m)s ELSE mode END, batch_id = coalesce(%(b)s, batch_id),"
        " assignee = coalesce(%(a)s, assignee), note = CASE WHEN %(n)s <> '' THEN %(n)s ELSE note END,"
        " updated_by_name = %(w)s WHERE workspace_id = %(ws)s AND id = %(id)s RETURNING *",
        s=status, at=at, m=mode, b=batch_id, a=assignee, n=note[:500], w=who, id=row["id"])


async def mirror(q, session: Session, person: dict, track: str, status: str, *, at=None, batch_id=None) -> None:
    """Set meeting / Mark enrolled, as a booking: the person's open one moved, or a new one (no timeline entry of its
    own: the action wrote one)."""
    await _write(q, session, person, track, status, row=await _open(q, person["id"], track), at=at, batch_id=batch_id)


async def save(db: Database, session: Session, person_id: str, fields: dict, ip: str | None,
               booking_id: str = "") -> str:
    """A booking added (on a person's page or from a suggestion) or moved (`booking_id`); returns the person's id."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change bookings.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        row = None
        if booking_id:
            bid = pipeline._uuid(booking_id)
            row = await q.one("SELECT * FROM pipeline_bookings WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE",
                              id=bid) if bid else None
            if row is None:
                raise Refused("That booking isn't in this workspace.")
            person_id = str(row["person_id"])
        person = await pipeline._person(q, person_id)
        track = row["track"] if row else _text(fields.get("track"))
        if track not in TRACKS:
            raise Refused("Choose counselling, a meeting or an admission.")
        if not fits(track, person["kind"]):
            raise Refused("Meetings are for college HODs." if track == "meeting" else "Admissions are for students.")
        status = _text(fields.get("status")) or (row["status"] if row else FIRST[track])
        if status not in STATUSES[track]:
            raise Refused("Choose one of the statuses.")
        at = None
        raw = _text(fields.get("at"))
        if raw and track != "admission":
            try:
                at = datetime.fromisoformat(raw).replace(tzinfo=tz)
            except ValueError:
                raise Refused("Give the date and time.") from None
            if status in UPCOMING and at <= datetime.now(tz):
                raise Refused("That time has passed.")
        if (track, status) in NEEDS_TIME and at is None and not (row and row["at"]):
            raise Refused(f"{label(track, status)} needs a date and time.")
        mode = _text(fields.get("mode"))
        if mode not in MODES:
            raise Refused("Choose how it happens.")
        batch = None
        if track == "admission" and fields.get("batch"):
            batch = await q.one("SELECT id, course, starts_on FROM pipeline_batches WHERE workspace_id = %(ws)s"
                                " AND id = %(b)s", b=pipeline._uuid(fields.get("batch")))
            if batch is None:
                raise Refused("That batch isn't one of yours.")
        member = await pipeline._member(q, _text(fields.get("assignee")))
        note = _text(fields.get("note"))[:500]
        if row is None:
            row = await _open(q, person["id"], track)
            if row is not None and track != "admission":
                raise Refused(f"They have a {ONE[track].lower()} already ({label(track, row['status'])}): change"
                              " that one.")
        elif row["status"] in CLOSED and status not in CLOSED and track != "admission":
            other = await _open(q, person["id"], track)
            if other is not None and other["id"] != row["id"]:
                raise Refused(f"They have another open {ONE[track].lower()}: change that one.")
        was = row["status"] if row else ""
        if row is not None and was == status and (at is None or at == row["at"]) and mode in ("", row["mode"]) \
                and not batch and not note and not member:
            return str(person["id"])  # nothing changed (a second click on the same form): nothing written
        saved = await _write(q, session, person, track, status, row=row, at=at, mode=mode,
                             batch_id=batch["id"] if batch else None, note=note,
                             assignee=member["id"] if member else None)

        # what it means elsewhere: Set meeting / Mark enrolled, as the team asked
        if track == "meeting" and status == "booked" and (at or saved["at"]):
            await pipeline.set_meeting(q, session, person, saved["at"])
        elif track == "meeting" and status == "completed" and person["segment"] in ("meeting_booked",
                                                                                   "meeting_proposed"):
            await q.execute("UPDATE pipeline_people SET segment = 'meeting_completed', meeting_at = NULL,"
                            " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s", id=person["id"])
        elif track == "meeting" and status == "cancelled":
            await q.execute("UPDATE pipeline_people SET meeting_at = NULL, segment = CASE WHEN segment ="
                            " 'meeting_booked' THEN 'meeting_proposed' ELSE segment END, updated_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=person["id"])
            await pipeline._cancel(q, person["id"], "The meeting was cancelled",
                                   kinds=("meeting_reminder", "wa_meeting_reminder"))
        elif track == "admission" and status == "confirmed" and saved["batch_id"] \
                and (person["segment"] != "enrolled" or person["batch_id"] != saved["batch_id"]):
            await pipeline.enrol(q, session, person, str(saved["batch_id"]))

        line = f"{ONE[track]}: " + (f"{label(track, was)} → " if was and was != status else "") + label(track, status)
        if saved["at"] and track != "admission":
            line += f", {_when(saved['at'], tz)}"
        if saved["mode"]:
            line += f" ({MODES[saved['mode']].lower()})"
        if batch:
            line += f", {batch['course']} batch starting {batch['starts_on']:%-d %B %Y}"
        if member:
            line += f", with {member['name'] or pipeline.mask(member['phone'])}"
        await pipeline._team_event(q, session, person["id"], line + (f". {note}" if note else "") + ".")
        await q.execute("UPDATE pipeline_people SET segment_by = 'team', segment_at = now() WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s AND segment <> %(was)s", id=person["id"], was=person["segment"])
        await pipeline.refresh_summary(q, person["id"])
        await activity.add(q, session, "pipeline.booking", target=person["name"] or pipeline.mask(person["phone"]),
                           before=f"{ONE[track]}: {label(track, was)}" if was else "",
                           after=f"{ONE[track]}: {label(track, status)}", ip=ip)
    return str(person["id"])


def _shown(r: dict, tz: ZoneInfo, now: datetime) -> dict:
    r["label"], r["tone"] = label(r["track"], r["status"]), tone(r["track"], r["status"])
    r["track_name"], r["statuses"] = ONE[r["track"]], [(k, v[0]) for k, v in STATUSES[r["track"]].items()]
    r["when"] = _when(r["at"], tz)
    r["late"] = bool(r["at"] and r["at"] < now and r["status"] in UPCOMING)
    r["at_local"] = r["at"].astimezone(tz).strftime("%Y-%m-%dT%H:%M") if r["at"] else ""
    r["mode_label"] = MODES.get(r["mode"] or "", "")
    r["who"] = r.get("name") or pipeline.mask(r.get("phone") or "")
    return r


async def for_person(db: Database, session: Session, person_id) -> list[dict]:
    now = datetime.now(timezone.utc)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        place = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
        tz = ZoneInfo(place["timezone"] or "Asia/Kolkata")
        rows = await q.all(
            "SELECT k.*, b.course, b.starts_on, u.name AS assignee_name FROM pipeline_bookings k"
            " LEFT JOIN pipeline_batches b ON b.id = k.batch_id LEFT JOIN users u ON u.id = k.assignee"
            " WHERE k.workspace_id = %(ws)s AND k.person_id = %(p)s"
            " ORDER BY k.status = ANY(%(c)s), coalesce(k.at, k.updated_at) DESC", p=person_id, c=list(CLOSED))
    return [_shown(r, tz, now) for r in rows]


def choices(kind: str, bookings: list[dict] = ()) -> list[dict]:
    """The tracks this person can add one in, with their statuses: not one with an open booking (change that one),
    nor admissions once they have one."""
    taken = {b["track"] for b in bookings if b["track"] == "admission" or b["status"] not in CLOSED}
    return [{"track": t, "name": ONE[t], "statuses": [(k, v[0]) for k, v in STATUSES[t].items()]}
            for t in TRACKS if fits(t, kind) and t not in taken]


async def page(db: Database, session: Session, track: str, status: str, now: datetime | None = None) -> dict:
    """The Bookings page: the six figures, one track's bookings (a status picked or all), the people who look
    ready for one (not counted), the team and the batches for the forms."""
    now = now or datetime.now(timezone.utc)
    track = track if track in TRACKS else "counselling"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        counts = await q.all("SELECT track, status, count(*) AS n, count(*) FILTER (WHERE at >= %(now)s) AS ahead"
                             " FROM pipeline_bookings WHERE workspace_id = %(ws)s GROUP BY track, status", now=now)
        rows = await q.all(
            "SELECT k.*, p.name, p.phone, p.kind, p.college, b.course, b.starts_on, u.name AS assignee_name"
            " FROM pipeline_bookings k JOIN pipeline_people p ON p.id = k.person_id AND p.workspace_id = k.workspace_id"
            " LEFT JOIN pipeline_batches b ON b.id = k.batch_id LEFT JOIN users u ON u.id = k.assignee"
            " WHERE k.workspace_id = %(ws)s AND k.track = %(t)s AND (%(s)s = '' OR k.status = %(s)s)"
            " ORDER BY k.status = ANY(%(c)s), (k.at IS NULL OR k.at < %(now)s), k.at, k.updated_at DESC"
            " LIMIT %(n)s", t=track, s=status if status in STATUSES[track] else "", c=list(CLOSED), now=now, n=SHOWN)
        ready = await q.all(
            "SELECT p.id, p.name, p.phone, p.kind, p.segment, p.college, p.updated_at FROM pipeline_people p"
            " WHERE p.workspace_id = %(ws)s AND p.segment = ANY(%(r)s) AND NOT p.no_contact"
            " AND NOT EXISTS (SELECT 1 FROM pipeline_bookings k WHERE k.person_id = p.id AND k.track = %(t)s"
            "   AND (k.track = 'admission' OR k.status <> ALL(%(c)s)))"
            " ORDER BY p.updated_at DESC LIMIT 8", r=list(READY[track]), t=track, c=list(CLOSED))
        team = await pipeline.members(q)
        batches = await q.all("SELECT id, course, starts_on FROM pipeline_batches WHERE workspace_id = %(ws)s"
                              " ORDER BY starts_on, course") if track == "admission" else []
    n = {(r["track"], r["status"]): r["n"] for r in counts}
    ahead = {(r["track"], r["status"]): r["ahead"] for r in counts}
    figures = {
        "counselling": sum(v for (t, s), v in n.items() if t == "counselling" and s != "cancelled"),
        "upcoming": sum(v for (t, s), v in ahead.items() if t in ("counselling", "meeting")
                        and s in ("confirmed", "rescheduled", "booked", "pending")),
        "completed": n.get(("counselling", "completed"), 0),
        "cancelled": n.get(("counselling", "cancelled"), 0) + n.get(("meeting", "cancelled"), 0),
        "pending": n.get(("counselling", "requested"), 0) + n.get(("counselling", "pending"), 0)
        + n.get(("meeting", "requested"), 0),
        "admissions": n.get(("admission", "confirmed"), 0),
        "meetings": n.get(("meeting", "booked"), 0),
    }
    status_counts = [{"key": k, "label": v[0], "n": n.get((track, k), 0)} for k, v in STATUSES[track].items()]
    for r in ready:
        r["who"] = r["name"] or pipeline.mask(r["phone"])
        r["list"] = pipeline._label(r["segment"])
    return {"track": track, "tracks": TRACKS, "status": status if status in STATUSES[track] else "",
            "status_counts": status_counts, "track_total": sum(s["n"] for s in status_counts),
            "track_counts": {t: sum(v for (tt, _), v in n.items() if tt == t) for t in TRACKS},
            "rows": [_shown(r, tz, now) for r in rows], "ready": ready, "figures": figures, "team": team,
            "batches": batches, "statuses": [(k, v[0]) for k, v in STATUSES[track].items()], "booking_modes": MODES,
            "can_edit": pipeline.can_edit(session), "tz": tz, "one": ONE[track]}


async def run_counts(q, run: dict, person_ids: list) -> dict:
    """The bookings the team made for a run's people since the run began (in its workspace transaction)."""
    rows = await q.all("SELECT track, status, count(*) AS n FROM pipeline_bookings WHERE workspace_id = %(ws)s"
                       " AND person_id = ANY(%(p)s) AND created_at >= %(since)s GROUP BY track, status",
                       p=person_ids, since=run["started_at"])
    n = {(r["track"], r["status"]): r["n"] for r in rows}
    return {"counselling": sum(v for (t, s), v in n.items() if t == "counselling" and s not in ("cancelled",)),
            "counselling_done": n.get(("counselling", "completed"), 0),
            "meetings": sum(v for (t, s), v in n.items() if t == "meeting" and s in ("booked", "completed", "follow_up")),
            "admissions": n.get(("admission", "confirmed"), 0),
            "in_progress": sum(v for (t, s), v in n.items() if t == "admission" and s in ("application", "documents"))}
