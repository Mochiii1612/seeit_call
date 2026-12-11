"""Booking during the call (voice_agent/booking.py): the booking hours as stored, which slots
are free around the owner's busy times and earlier bookings, and the line the model is given.
Offline: no database, no network.

    python test_booking.py
"""

import os
import re
import sys
from datetime import datetime, time, timedelta, timezone

from voice_agent.booking import Diary, Hours, booking_note, booking_on, day_ranges, free_slots
from voice_agent.clock import IST

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def at(day: int, hh: int, mm: int = 0) -> datetime:
    """10 Dec 2026 is a Thursday."""
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


def hours() -> None:
    print("booking hours, as stored")
    default = Hours.from_json({})
    check("nothing stored: Mon-Sat 10:00-18:00, 30 minutes, 7 days, an hour's notice, on",
          default == Hours() and default.on and default.days == (0, 1, 2, 3, 4, 5)
          and (default.start, default.end, default.slot, default.ahead, default.notice) == (time(10), time(18), 30, 7, 60))
    check("its summary", default.summary() == "Mon–Sat, 10:00 am–6:00 pm, 30-minute slots, up to 7 days ahead",
          default.summary())
    mine = Hours.from_json({"on": True, "days": [0, 2, 4], "start": "09:30", "end": "13:00", "slot": 60, "ahead": 3,
                            "notice": 120})
    check("the owner's own hours are kept", (mine.days, mine.start, mine.end, mine.slot, mine.ahead, mine.notice)
          == ((0, 2, 4), time(9, 30), time(13), 60, 3, 120), mine)
    check("and round-trip", Hours.from_json(mine.to_json()) == mine)
    odd = Hours.from_json({"days": [9, -1, "x", 2], "start": "18:00", "end": "09:00", "slot": 7, "ahead": 99,
                           "notice": 5})
    check("unusable values fall back to the defaults, one by one",
          (odd.days, odd.start, odd.end, odd.slot, odd.ahead, odd.notice) == ((2,), time(10), time(18), 30, 7, 60), odd)
    check("off is off", not Hours.from_json({"on": False}).on)
    check("not a dict: the defaults", Hours.from_json("nonsense") == Hours() and Hours.from_json(None) == Hours())
    check("day ranges read naturally", (day_ranges((0, 1, 2, 3, 4, 5)), day_ranges((0, 2, 4)), day_ranges((5, 6)),
                                        day_ranges(())) == ("Mon–Sat", "Mon, Wed, Fri", "Sat, Sun", "no days"))


def slots() -> None:
    print("\nwhich slots are free")
    h = Hours(days=(0, 1, 2, 3, 4, 5), start=time(10), end=time(13), slot=30, ahead=3, notice=60)
    now = at(10, 10, 20)  # Thursday 10:20
    free = free_slots(h, [], [], now)
    check("today: from an hour after now, on the slot marks (11:30 first, not 11:20)",
          [f"{s:%d %H:%M}" for s in free if s.day == 10] == ["10 11:30", "10 12:00", "10 12:30"], free[:4])
    check("Sunday the 13th is not a booking day, and 3 days means Thu-Sat",
          sorted({s.day for s in free}) == [10, 11, 12], sorted({s.day for s in free}))
    busy = [(at(11, 10, 15), at(11, 11, 0))]  # a meeting on Friday 10:15-11:00
    booked = [at(11, 12, 0)]  # a visit agreed on an earlier call
    friday = [f"{s:%H:%M}" for s in free_slots(h, busy, booked, now) if s.day == 11]
    check("a busy time takes every slot it touches; a booking takes its own slot",
          friday == ["11:00", "11:30", "12:30"], friday)
    utc_busy = [(datetime(2026, 12, 11, 5, 30, tzinfo=timezone.utc), datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))]
    friday = [f"{s:%H:%M}" for s in free_slots(h, utc_busy, [], now) if s.day == 11]
    check("busy times in UTC (as Google gives them) are compared as times: 05:30Z is 11:00 IST",
          "11:00" not in friday and "10:30" in friday and "11:30" in friday, friday)
    check("the last slot ends at closing, never after", all(s + timedelta(minutes=30) <= s.replace(hour=13, minute=0)
                                                             for s in free))
    check("off: nothing to offer", free_slots(Hours(on=False), [], [], now) == [])
    whole_day = [(at(10, 0), at(14, 0))]
    check("a day busy from end to end offers nothing that day",
          not [s for s in free_slots(h, whole_day, [], now) if s.day == 10])


def note() -> None:
    print("\nthe line the model gets")
    h = Hours(start=time(10), end=time(18), slot=30, ahead=7)
    now = at(10, 15, 0)
    busy = [(at(11, 13, 0), at(11, 14, 30))]
    text = booking_note(free_slots(h, busy, [], now), h, now)
    check("today's free time, as a window", "- Today (Thu 10 Dec): 4:00 pm to 6:00 pm" in text, text)
    check("tomorrow split around the meeting",
          "- Tomorrow (Fri 11 Dec): 10:00 am to 1:00 pm, 2:30 pm to 6:00 pm" in text, text)
    check("then dates, with Sunday left out", "- Sat 12 Dec:" in text and "Sun 13 Dec" not in text, text)
    days = [line for line in text.splitlines() if re.match(r"- (Today|Tomorrow|\w{3} \d+ \w{3})", line)]
    check("at most four days listed", len(days) == 4, days)
    check("the working hours, so a time outside them gets them", "The team works Mon–Sat, 10:00 am to 6:00 pm." in text)
    check("the rules: two choices at most, ranges by part of the day, never a list",
          "offer at most two" in text and "by part of the day" in text and "Never read out a list" in text, text)
    check("a full slot is 'already booked', with the two nearest; outside the hours, the hours",
          "already booked" in text and "two nearest free times" in text and "say when the team works" in text)
    check("and never a time that is not free", "Never agree a time that is not inside these" in text)
    check("BOOK_ON_CALL: it books on this call, over the template's can't-book rule",
          "You CAN book a visit or a call back on this call" in text and "never say you cannot book" in text
          and "ask which day and time suits them" in text and "say it is booked" in text, text)
    os.environ["BOOK_ON_CALL"] = "off"
    try:
        check("BOOK_ON_CALL=off: the note as before",
              "You CAN book" not in booking_note(free_slots(h, busy, [], now), h, now))
    finally:
        del os.environ["BOOK_ON_CALL"]
    full = booking_note([], h, now)
    check("no free time: nothing about booking on this call", "You CAN book" not in full, full)
    check("no free time: say the team will call to fix one", "do not agree a time" in full and "team will call" in full,
          full)
    check("off: no line at all", booking_note([], Hours(on=False), now) == "")
    diary = Diary(h, tuple(busy), (at(10, 16, 0),))
    check("a diary works the slots out at the moment asked", "4:30 pm to 6:00 pm" in diary.note(now)
          and "Today" not in diary.note(at(10, 17, 45)), diary.note(now))


def per_slot() -> None:
    print("\nseveral callers a slot (five survey teams take five callers at 10:00)")
    h = Hours(start=time(10), end=time(13), slot=30, ahead=2, notice=0, per_slot=3)
    now = at(10, 9, 0)
    booked = [at(10, 10, 0)] * 3 + [at(10, 11, 0)] * 2
    today = [f"{s:%H:%M}" for s in free_slots(h, [], booked, now) if s.day == 10]
    check("a slot with 3 of 3 is full; one with 2 of 3 still takes a caller",
          "10:00" not in today and "11:00" in today and "10:30" in today, today)
    check("a busy time on the owner's calendar still blocks the slot whatever the number",
          "12:00" not in [f"{s:%H:%M}" for s in free_slots(h, [(at(10, 12, 0), at(10, 12, 30))], [], now)
                          if s.day == 10])
    check("one a slot (the default): one booking fills it",
          "11:00" not in [f"{s:%H:%M}" for s in free_slots(Hours(start=time(10), end=time(13), notice=0),
                                                            [], [at(10, 11, 0)], now) if s.day == 10])
    check("stored and read back", Hours.from_json(h.to_json()).per_slot == 3)
    check("nonsense is one a slot", all(Hours.from_json({"per_slot": v}).per_slot == 1 for v in (0, 11, "5", None, -2)))
    check("the summary says so", "3 callers a slot" in h.summary() and "callers" not in Hours().summary(), h.summary())


def flag() -> None:
    print("\nBOOKING")
    old = os.environ.pop("BOOKING", None)
    try:
        check("off unless set", not booking_on())
        for value, on in (("1", True), ("on", True), ("0", False), ("off", False), ("", False)):
            os.environ["BOOKING"] = value
            check(f"BOOKING={value!r} -> {'on' if on else 'off'}", booking_on() == on)
    finally:
        os.environ.pop("BOOKING", None)
        if old is not None:
            os.environ["BOOKING"] = old


if __name__ == "__main__":
    hours()
    slots()
    note()
    per_slot()
    flag()
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)
