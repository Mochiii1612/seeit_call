"""Clock times are said in English words, whatever the language of the sentence (SPOKEN_TIMES).

On 13 Dec 2026 a Telugu reply offered "రేపు 10:00 am లేదా 10:30 am లో ఏది మీకు సరైనది?", and the
voice read the digits in Telugu and the "am" in English: "పది am", "పది ముప్పై am", half one
language and half the other. The booking slots (voice_agent/booking.py) and the call's memory
(caller_memory.py) write times this way, and the model copies them. So a time with am or pm is
rewritten in English words on its way to the voice, in every language: "10:00 am" -> "ten AM",
"10:30 am" -> "ten thirty AM", "6 PM" -> "six PM", "10-11 am" -> "ten to eleven AM".

Only times marked am or pm are changed: "10:00" alone, a price or a count is left as written,
and "PM Surya Ghar" is a scheme's name, not a time.
"""

from __future__ import annotations

import re

_ONES = ("", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
         "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty"}

_CLOCK = r"(1[0-2]|0?[1-9])(?:[:.]([0-5]\d))?"
_TIME = re.compile(
    r"(?<![\d:.,₹/])"                                  # not the end of a longer number, price or date
    r"(?:" + _CLOCK + r"\s*(?:-|–|—|to)\s*)?"          # the start of a range: "10-", "10:30 to "
    + _CLOCK
    + r"\s*([ap])(\.?)\s?m(\.?)"                       # am, a.m., a. m., PM, P.M.
    r"(?![A-Za-z])(?!\s*Surya)",                       # "PM Surya Ghar" is the scheme
    re.IGNORECASE)


def _minutes(m: int) -> str:
    if m == 0:
        return ""
    if m < 10:
        return f" oh {_ONES[m]}"
    if m < 20:
        return f" {_ONES[m]}"
    tens, ones = divmod(m, 10)
    return f" {_TENS[tens]}" + (f"-{_ONES[ones]}" if ones else "")


def _words(hour: str, minute: str | None) -> str:
    return _ONES[int(hour)] + _minutes(int(minute or 0))


def _say(match: re.Match) -> str:
    start_h, start_m, hour, minute, half, inner, dot = match.groups()
    said = (f"{_words(start_h, start_m)} to " if start_h else "") + _words(hour, minute) + f" {half.upper()}M"
    # The dot after "PM." is the sentence's full stop, and stays: on 18 Dec "a call at 6 PM. Did I get
    # that right?" was spoken as one sentence, "six PM Did I get that right?". The last dot of
    # "p.m." is the sentence's too at the end of the text, or before a new sentence ("6 p.m. Did").
    rest = match.string[match.end():]
    ends = not inner or not rest.strip() or re.match(r"\s+[A-Z]", rest)
    return said + ("." if dot and ends else "")


def english_times(text: str) -> str:
    """`text` with every am/pm time in English words, for the voice."""
    return _TIME.sub(_say, text)
