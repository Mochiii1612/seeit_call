"""Booking during the call (BOOKING=1): the agent offers callers only the times the owner is free.

    hours = Hours.from_json(employee_row["booking"])        # the employee's booking hours
    free = free_slots(hours, busy, booked, now)             # what can still be booked
    note = booking_note(free, hours, now)                   # the per-turn line for the model

The owner's busy times come from Google Calendar, read every few minutes by the dashboard into
calendar_busy (dashboard/gcal.py); the agent never talks to Google. Times already agreed on
earlier calls (leads.callback_at) count as taken too, once the call that agreed them is written.
A slot is free when it is inside the hours, at least `notice` minutes ahead, overlaps nothing
busy, and has fewer than `per_slot` bookings: a business with five survey teams takes five
callers at 10:00. The busy times are the owner's main calendar only: the Callvilo calendar holds
the bookings themselves, which are counted from leads instead (one busy block there would fill
a slot that takes five).

What the model is told (booking_note) is the free times as a few windows a day, the working
hours, and how to talk about them: at most two choices, ranges by part of the day when the
caller asks what is free, never a list of slots; a full slot is "already booked", a time outside
the hours gets the hours.

The time the caller agrees is worked out after the call, as before (voice_agent/details.py
CALLBACK), and becomes a Google Calendar event from there (dashboard/gcal.py).

Off (the default), or with no calendar connected or one not read for STALE_MINUTES: no note,
and the agent asks for a time as it always has.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SLOT_MINUTES = (15, 30, 45, 60, 90, 120)
MAX_AHEAD_DAYS = 14
NOTICE_MINUTES = (0, 30, 60, 120, 240, 1440)
PER_SLOT_MAX = 10  # callers one slot can take
STALE_MINUTES = 30  # a calendar not read for this long is not trusted: no times offered
NOTE_DAYS = 4  # the days with free times the note lists; more is a longer prompt for little use


def booking_on() -> bool:
    """BOOKING: offer callers only free times from the owner's Google Calendar. Off unless BOOKING=1."""
    return (os.getenv("BOOKING") or "").strip().lower() in ("1", "on", "yes", "true")


def book_on_call_on() -> bool:
    """BOOK_ON_CALL: with free times listed, the note tells the model it books on this call, over the
    template's "I can't book it on this call" rule. On unless BOOK_ON_CALL=off; off, as before 11 Dec 2026."""
    return (os.getenv("BOOK_ON_CALL") or "on").strip().lower() not in ("off", "0", "no", "false")


# On 11 Dec 2026 a caller asked for a call back "by tomorrow morning" with 80 free slots listed, and
# the agent said the template's exact line "I can't book it on this call; our team will call you back
# to schedule it." Every template's prompt (frozen into each published version) has that rule; the
# note came after it but never said it no longer held, so the model kept to the rule.
BOOK_ON_CALL = (
    "You CAN book a visit or a call back on this call, from these times. This replaces the instruction to "
    "say you can't book: while these times are listed, never say you cannot book. When the caller asks to "
    "book, or the call back time comes up, ask which day and time suits them, then agree one of these. "
    "Once agreed, say it is booked, with the day and time, and that the team will call them then.")


def _clock(text: object, default: time) -> time:
    try:
        hh, mm = str(text).split(":")
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Hours:
    """When an employee may book: Mon-Sat 10:00-18:00, 30-minute slots, up to 7 days ahead, not
    within the next hour, unless the owner set otherwise."""

    on: bool = True
    days: tuple[int, ...] = (0, 1, 2, 3, 4, 5)  # Monday is 0
    start: time = time(10, 0)
    end: time = time(18, 0)
    slot: int = 30  # minutes
    ahead: int = 7  # days, today included
    notice: int = 60  # minutes
    per_slot: int = 1  # callers a slot takes: one per survey team

    @classmethod
    def from_json(cls, data: object) -> "Hours":
        """The hours as stored (employees.booking); anything missing or unusable is the default."""
        d = data if isinstance(data, dict) else {}
        base = cls()
        days = d.get("days", base.days)
        days = tuple(sorted({int(x) for x in days if isinstance(x, int) and 0 <= x <= 6})) \
            if isinstance(days, (list, tuple)) else base.days
        start, end = _clock(d.get("start"), base.start), _clock(d.get("end"), base.end)
        if end <= start:
            start, end = base.start, base.end
        slot = d.get("slot") if d.get("slot") in SLOT_MINUTES else base.slot
        ahead = d.get("ahead") if isinstance(d.get("ahead"), int) and 1 <= d["ahead"] <= MAX_AHEAD_DAYS else base.ahead
        notice = d.get("notice") if d.get("notice") in NOTICE_MINUTES else base.notice
        per_slot = d.get("per_slot")
        per_slot = per_slot if isinstance(per_slot, int) and 1 <= per_slot <= PER_SLOT_MAX else base.per_slot
        return cls(on=d.get("on", True) is not False, days=days, start=start, end=end, slot=slot,
                   ahead=ahead, notice=notice, per_slot=per_slot)

    def to_json(self) -> dict:
        return {"on": self.on, "days": list(self.days), "start": f"{self.start:%H:%M}", "end": f"{self.end:%H:%M}",
                "slot": self.slot, "ahead": self.ahead, "notice": self.notice, "per_slot": self.per_slot}

    def summary(self) -> str:
        """"Mon–Sat, 10:00 am–6:00 pm, 30-minute slots, 5 callers a slot, up to 7 days ahead"."""
        return (f"{day_ranges(self.days)}, {clock(self.start)}–{clock(self.end)}, {self.slot}-minute slots, "
                + (f"{self.per_slot} callers a slot, " if self.per_slot > 1 else "")
                + f"up to {self.ahead} day{'' if self.ahead == 1 else 's'} ahead")


def clock(t: time | datetime) -> str:
    """"10:00 am", "6:30 pm"."""
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


def day_ranges(days: tuple[int, ...]) -> str:
    """(0, 1, 2, 3, 4, 5) -> "Mon–Sat"; (0, 2, 4) -> "Mon, Wed, Fri"."""
    if not days:
        return "no days"
    runs: list[list[int]] = []
    for d in days:
        if runs and d == runs[-1][-1] + 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    return ", ".join(DAY_NAMES[r[0]] if len(r) == 1 else f"{DAY_NAMES[r[0]]}–{DAY_NAMES[r[-1]]}" if len(r) > 2
                     else f"{DAY_NAMES[r[0]]}, {DAY_NAMES[r[1]]}" for r in runs)


def free_slots(hours: Hours, busy: list[tuple[datetime, datetime]], booked: list[datetime],
               now: datetime) -> list[datetime]:
    """The start of every slot that is still free, in `now`'s time zone, earliest first: not busy,
    and with fewer than `hours.per_slot` of the `booked` times in it."""
    if not hours.on or not hours.days:
        return []
    length = timedelta(minutes=hours.slot)
    taken = [(a.astimezone(now.tzinfo), b.astimezone(now.tzinfo)) for a, b in busy]
    agreed = [(b.astimezone(now.tzinfo), b.astimezone(now.tzinfo) + length) for b in booked]
    earliest = now + timedelta(minutes=hours.notice)
    out = []
    for n in range(hours.ahead):
        day = (now + timedelta(days=n)).date()
        if day.weekday() not in hours.days:
            continue
        at = datetime.combine(day, hours.start, now.tzinfo)
        close = datetime.combine(day, hours.end, now.tzinfo)
        while at + length <= close:
            if (at >= earliest and not any(a < at + length and at < b for a, b in taken)
                    and sum(a < at + length and at < b for a, b in agreed) < hours.per_slot):
                out.append(at)
            at += length
    return out


def _windows(starts: list[datetime], length: timedelta) -> list[tuple[datetime, datetime]]:
    """Back-to-back free slots joined into windows: (first start, last end)."""
    out: list[tuple[datetime, datetime]] = []
    for at in starts:
        if out and out[-1][1] == at:
            out[-1] = (out[-1][0], at + length)
        else:
            out.append((at, at + length))
    return out


def _day_label(day, today) -> str:
    gap = (day - today).days
    name = f"{day:%a} {day.day} {day:%b}"
    return {0: f"Today ({name})", 1: f"Tomorrow ({name})"}.get(gap, name)


def booking_note(free: list[datetime], hours: Hours, now: datetime) -> str:
    """The line the model gets each turn: the free times, a day per line, as windows."""
    if not hours.on:
        return ""
    length = timedelta(minutes=hours.slot)
    by_day: dict = {}
    for at in free:
        by_day.setdefault(at.date(), []).append(at)
    lines = []
    for day in sorted(by_day)[:NOTE_DAYS]:
        windows = ", ".join(f"{clock(a)} to {clock(b)}" for a, b in _windows(by_day[day], length))
        lines.append(f"- {_day_label(day, now.date())}: {windows}")
    works = f"The team works {day_ranges(hours.days)}, {clock(hours.start)} to {clock(hours.end)}."
    if not lines:
        return (f"BOOKING: the team's calendar has no free time in the next {hours.ahead} days. {works} If the "
                "caller wants a visit or a call back, do not agree a time: say the team will call them to fix one.")
    return ("BOOKING: the team's free times for a visit or a call back (India time), from their calendar. Each "
            f"takes {hours.slot} minutes and can start at any {hours.slot}-minute mark inside these, the last one "
            f"{hours.slot} minutes before a window ends:\n"
            + "\n".join(lines) + f"\n{works}\n"
            + (BOOK_ON_CALL + "\n" if book_on_call_on() else "")
            + "How to talk about times:\n"
            "- When it is time to agree a time, offer at most two: the earliest free ones, or the ones nearest "
            "what the caller wants.\n"
            "- If the caller asks when you are free, give one or two short ranges by part of the day (\"tomorrow "
            "morning, 10 to 1, or Saturday after 4\"). Never read out a list of times.\n"
            "- A time the caller asks for that is inside these: agree it. Inside the working hours but not in "
            "these: that slot is already booked; say so and offer the two nearest free times. Outside the working "
            "hours: say when the team works, and offer the nearest free time.\n"
            "- Never agree a time that is not inside these. Say the agreed day and time back once, clearly, in the "
            "caller's language, keeping the time words in English as people do on the phone.")


# The team's calling hours when there are no free times to offer (28 Dec 2026): the calendar is not
# connected, or booking is off. The dialler calls only inside them (callout_settings), so a call back agreed
# outside them ("tomorrow at 9 o'clock" on the owner's MayInKrish test call) is a promise the team breaks.
CALL_HOURS_DEFAULT = ((0, 1, 2, 3, 4, 5), time(10, 0), time(19, 0))  # callout_settings' defaults


def call_hours_note(days: tuple[int, ...], start: time, end: time) -> str:
    """The note for agreeing a call back with no calendar: `days` 0 = Monday."""
    return (f"CALL BACK TIMES: the team makes calls {day_ranges(days)}, {clock(start)} to {clock(end)}, India time. "
            "If the caller wants a call back, agree only a day and time inside these. If they ask for one outside "
            "them (too early, too late, or a day off), say kindly when the team calls and offer the nearest time "
            "inside them. Never agree a time outside them. If they say any time is fine (\"any time\", "
            "\"ఎప్పుడైనా okay\", \"you decide\"), the team calls them, never they you: offer one time inside the "
            "hours yourself (the next calling day, late morning) and ask once if it suits them. A vague or "
            "tentative time (\"maybe 11\", \"evening\") is only a proposal: say the exact day and time back once "
            "and agree it only after they say yes. Say you have noted it for the team, never that it is booked.")


async def read_call_hours(conn, workspace_id) -> str:
    """call_hours_note for the workspace's callout_settings (their defaults when it has none), read inside
    routing's workspace transaction, in a savepoint: a failure costs the note, never the call."""
    async with conn.transaction():
        row = await (await conn.execute(
            "SELECT from_time, to_time, days FROM callout_settings WHERE workspace_id = %s",
            (workspace_id,))).fetchone()
    if row is None:
        return call_hours_note(*CALL_HOURS_DEFAULT)
    days = tuple(sorted(d - 1 for d in row["days"] if 1 <= d <= 7)) or CALL_HOURS_DEFAULT[0]
    return call_hours_note(days, row["from_time"], row["to_time"])


@dataclass(frozen=True)
class Diary:
    """What routing found for a call's workspace and employee (voice_agent/routing.py): its
    hours, the owner's busy times and the times already booked. The free times are worked out
    from it on every turn, so a call that runs past a slot stops offering it."""

    hours: Hours
    busy: tuple[tuple[datetime, datetime], ...] = ()
    booked: tuple[datetime, ...] = ()

    def free(self, now: datetime) -> list[datetime]:
        return free_slots(self.hours, list(self.busy), list(self.booked), now)

    def note(self, now: datetime) -> str:
        return booking_note(self.free(now), self.hours, now)


async def read_diary(conn, workspace_id, employee_id, now: datetime) -> tuple[Diary | None, str]:
    """The diary for a call, read inside routing's workspace transaction, or None and why not.
    Run in a savepoint: a failure here (the tables not there yet) costs the call its free times,
    never its employee."""
    async with conn.transaction():
        connection = await (await conn.execute(
            "SELECT status, synced_at FROM calendar_connections WHERE workspace_id = %s", (workspace_id,))).fetchone()
        if connection is None:
            return None, "no calendar connected"
        if connection["status"] != "connected":
            return None, "calendar disconnected"
        if connection["synced_at"] is None or connection["synced_at"] < now - timedelta(minutes=STALE_MINUTES):
            return None, "calendar not read recently"
        row = await (await conn.execute("SELECT booking FROM employees WHERE id = %s", (employee_id,))).fetchone()
        hours = Hours.from_json(row["booking"] if row else {})
        if not hours.on:
            return None, "booking off for this employee"
        until = now + timedelta(days=hours.ahead + 1)
        busy = await (await conn.execute(
            "SELECT starts_at, ends_at FROM calendar_busy WHERE workspace_id = %s AND ends_at > %s AND starts_at < %s"
            " ORDER BY starts_at", (workspace_id, now, until))).fetchall()
        booked = await (await conn.execute(
            "SELECT callback_at FROM leads WHERE workspace_id = %s AND NOT done AND callback_at >= %s"
            " AND callback_at < %s", (workspace_id, now - timedelta(hours=2), until))).fetchall()
    return Diary(hours, tuple((b["starts_at"], b["ends_at"]) for b in busy),
                 tuple(b["callback_at"] for b in booked)), "calendar"
