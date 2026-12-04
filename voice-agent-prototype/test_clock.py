"""Checks for the date and time the agent is told on every turn (voice_agent/clock.py). No network.

    python test_clock.py
"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM, agent_call, caller_says
from voice_agent import clock
from voice_agent.clock import (IST, india_now, ordinal_words, spoken_date, spoken_time, time_note, written,
                               year_words)

failures = 0
UTC = timezone.utc


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def at(hour: int, minute: int, day: int = 4, month: int = 12, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST)


def strings() -> None:
    print("the time as it is said on the phone")
    for (hour, minute), want in [
        ((23, 35), "eleven thirty-five at night"),
        ((9, 5), "nine oh five in the morning"),
        ((12, 0), "twelve noon"),
        ((0, 0), "twelve midnight"),
        ((0, 30), "twelve thirty at night"),
        ((12, 45), "twelve forty-five in the afternoon"),
        ((17, 0), "five o'clock in the evening"),
        ((20, 59), "eight fifty-nine in the evening"),
        ((21, 0), "nine o'clock at night"),
        ((4, 59), "four fifty-nine at night"),
        ((5, 0), "five o'clock in the morning"),
        ((10, 10), "ten ten in the morning"),
        ((11, 15), "eleven fifteen in the morning"),
    ]:
        got = spoken_time(at(hour, minute))
        check(f"{hour:02d}:{minute:02d} -> {want}", got == want, got)

    print("\nthe date")
    check("4 Dec 2026", spoken_date(at(10, 0)) == "Friday, the fourth of December, twenty twenty-six",
          spoken_date(at(10, 0)))
    check("1 Jan 2027", spoken_date(at(10, 0, 1, 1, 2027)) == "Friday, the first of January, twenty twenty-seven",
          spoken_date(at(10, 0, 1, 1, 2027)))
    ordinals = {2: "second", 3: "third", 12: "twelfth", 21: "twenty-first", 22: "twenty-second",
                23: "twenty-third", 30: "thirtieth", 31: "thirty-first"}
    check("ordinals", all(ordinal_words(n) == w for n, w in ordinals.items()),
          {n: ordinal_words(n) for n in ordinals})
    years = {2000: "two thousand", 2005: "two thousand and five", 2010: "twenty ten", 2026: "twenty twenty-six",
             2030: "twenty thirty"}
    check("years", all(year_words(y) == w for y, w in years.items()), {y: year_words(y) for y in years})
    check("written, whatever the machine's locale", written(at(23, 35)) == "Friday, 4 December 2026, 11:35 PM",
          written(at(23, 35)))
    check("just after midnight is 12:05 AM", written(at(0, 5)).endswith("12:05 AM"), written(at(0, 5)))
    check("noon is 12:00 PM", written(at(12, 0)).endswith("12:00 PM"), written(at(12, 0)))


def time_zone() -> None:
    print("\nIndian time, from any clock")
    check("18:05 UTC is 11:35 PM in India, the same day",
          written(india_now(datetime(2026, 12, 4, 18, 5, tzinfo=UTC))) == "Friday, 4 December 2026, 11:35 PM")
    late = india_now(datetime(2026, 12, 4, 20, 0, tzinfo=UTC))
    check("20:00 UTC is already the next day in India", (late.day, late.hour, late.minute) == (5, 1, 30), late)
    check("a clock without a zone is read as UTC",
          india_now(datetime(2026, 12, 4, 18, 5)) == india_now(datetime(2026, 12, 4, 18, 5, tzinfo=UTC)))
    check("always UTC+5:30", india_now().utcoffset() == timedelta(hours=5, minutes=30), india_now().utcoffset())
    fixed = timezone(timedelta(hours=5, minutes=30))
    sample = [datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=7 * i) for i in range(1300)]  # a year and more
    check("the fallback for a machine with no zone database gives the same answer all year",
          all(d.astimezone(IST).replace(tzinfo=None) == d.astimezone(fixed).replace(tzinfo=None) for d in sample))
    note = time_note(datetime(2026, 12, 4, 18, 5, tzinfo=UTC))
    check("the note has the written and the spoken forms",
          note.startswith("RIGHT NOW in India (IST): Friday, 4 December 2026, 11:35 PM.")
          and "\"eleven thirty-five at night\"" in note
          and "\"Friday, the fourth of December, twenty twenty-six\"" in note, note)
    check("and asks for it only when asked, in the caller's language",
          "only when the caller asks the time, day or date" in note and "in their language" in note)


async def every_turn() -> None:
    print("\nevery request carries the time, and only that request")
    moments = iter([datetime(2026, 12, 4, 18, 5, tzinfo=UTC), datetime(2026, 12, 4, 18, 6, tzinfo=UTC)])
    real = clock.time_note
    import exotel_app
    exotel_app.time_note = lambda: real(next(moments))
    try:
        llm = FakeLLM("Hello! How can I help?", "It's eleven thirty-six at night.")
        call = agent_call(llm)
        await caller_says(call, "Hi there")
        await caller_says(call, "What time is it?")
    finally:
        exotel_app.time_note = real
    for n, request in enumerate(llm.requests, 1):
        notes = [m["content"] for m in request["messages"] if "RIGHT NOW in India" in (m.get("content") or "")]
        check(f"request {n}: one time note", len(notes) == 1, len(notes))
        last_user = max(i for i, m in enumerate(request["messages"]) if m["role"] == "user")
        where = next(i for i, m in enumerate(request["messages"]) if "RIGHT NOW in India" in (m.get("content") or ""))
        check(f"request {n}: after the caller's words, not in the system prompt",
              where > last_user and "RIGHT NOW" not in request["messages"][0]["content"])
    second = "\n".join(m["content"] or "" for m in llm.requests[1]["messages"])
    check("the second request has the new minute, not the old one",
          "11:36 PM" in second and "11:35 PM" not in second)


def main() -> None:
    strings()
    time_zone()
    asyncio.run(every_turn())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
