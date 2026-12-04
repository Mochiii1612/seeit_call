"""The current date and time in India, put in front of the model on every turn.

The model has no clock: asked the time, it can only guess. So every request carries the time
in India (Asia/Kolkata), both written and as it is said aloud. The spoken form is worked out
here, so the model never does clock arithmetic, and it is in English words because callers
say times that way on the phone and the model got Indian-language number words wrong (see
PHONE_STYLE in voice_agent/employee.py).

    time_note()   # 'RIGHT NOW in India (IST): Friday, 4 December 2026, 11:35 PM. Said aloud: ...'
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # no time-zone database: India has no daylight saving, so a fixed offset is exact
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

_UNITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
          "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
          "nineteen")
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty",
         9: "ninety"}
_ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh",
             8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth",
             14: "fourteenth", 15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
             19: "nineteenth", 20: "twentieth", 30: "thirtieth"}
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December")


def india_now(now: datetime | None = None) -> datetime:
    """`now` (default: this moment) in Indian time. A naive `now` is taken to be UTC."""
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(IST)


def number_words(n: int) -> str:
    """0-99 in English words: 35 -> "thirty-five"."""
    if n < 20:
        return _UNITS[n]
    tens, unit = divmod(n, 10)
    return _TENS[tens] + (f"-{_UNITS[unit]}" if unit else "")


def ordinal_words(n: int) -> str:
    """1-31 as an ordinal: 4 -> "fourth", 21 -> "twenty-first"."""
    if n in _ORDINALS:
        return _ORDINALS[n]
    tens, unit = divmod(n, 10)
    return f"{_TENS[tens]}-{_ORDINALS[unit]}"


def year_words(year: int) -> str:
    """2026 -> "twenty twenty-six", 2005 -> "two thousand and five"."""
    if 2000 <= year <= 2009:
        return "two thousand" + (f" and {_UNITS[year - 2000]}" if year > 2000 else "")
    if 2010 <= year <= 2099:
        return f"twenty {number_words(year - 2000)}"
    return str(year)


def spoken_time(dt: datetime) -> str:
    """The clock time as said on the phone: "eleven thirty-five at night", "nine oh five in the
    morning", "twelve noon"."""
    hour, minute = dt.hour, dt.minute
    if (hour, minute) == (0, 0):
        return "twelve midnight"
    if (hour, minute) == (12, 0):
        return "twelve noon"
    minutes = "o'clock" if minute == 0 else f"oh {_UNITS[minute]}" if minute < 10 else number_words(minute)
    if 5 <= hour < 12:
        part = "in the morning"
    elif 12 <= hour < 17:
        part = "in the afternoon"
    elif 17 <= hour < 21:
        part = "in the evening"
    else:
        part = "at night"
    return f"{number_words(hour % 12 or 12)} {minutes} {part}"


def spoken_date(dt: datetime) -> str:
    """"Friday, the fourth of December, twenty twenty-six"."""
    return (f"{_WEEKDAYS[dt.weekday()]}, the {ordinal_words(dt.day)} of {_MONTHS[dt.month - 1]}, "
            f"{year_words(dt.year)}")


def written(dt: datetime) -> str:
    """"Friday, 4 December 2026, 11:35 PM", independent of the machine's locale."""
    return (f"{_WEEKDAYS[dt.weekday()]}, {dt.day} {_MONTHS[dt.month - 1]} {dt.year}, "
            f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}")


def time_note(now: datetime | None = None) -> str:
    """The per-turn line that tells the model the date and time in India."""
    dt = india_now(now)
    return (f"RIGHT NOW in India (IST): {written(dt)}. Said aloud: \"{spoken_time(dt)}\", "
            f"\"{spoken_date(dt)}\". Use it only when the caller asks the time, day or date, and "
            f"then say it naturally in their language, keeping the time and date words in English "
            f"as people do on the phone.")
