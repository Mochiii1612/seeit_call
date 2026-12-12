"""Checks that what the assistant drafted comes from what the owner gave: plain code, no AI.

    unsupported_numbers("A 3 kW system costs ₹1.5 lakh", ["... 3 kW from ₹1,50,000 ..."])   # []
    unsupported_numbers("Open 9 am to 9 pm", ["We open at 9 am."])                             # ["9 pm"]
    quote_found("Systems from 1 kW start at ₹55,000", page_text)                              # True / False
    segments("Fees ₹500")              # [("Fees ₹", False), ("500", True)]: to mark them on the page

Hire flow v2 (dashboard/drafting.py) runs every drafted fact, the greeting, the job line, the
questions to ask callers and the "needs your answer" questions through these. A fact whose
quote is not in its source is dropped; a fact with a number its quote does not have becomes a
question for the owner. Nothing the assistant writes reaches a caller unchecked.

What counts as a number, and when two are the same:
  - digits in any script (Telugu ౫, Devanagari ५ are 5); "55,000", "55000" and "1,50,000"
    by value; "1.5 lakh" is 1,50,000, "2 crore" 2,00,00,000, "55k" 55,000;
  - times: "9 am", "9:00", "9.00 AM" are 9:00; "6 pm" is 18:00. A bare "9" is the same as a
    time of 9:00 (and "6" as 18:00), so "open 9 to 6" matches "9 AM - 6 PM": 1 to 12 only, so
    "20% off" is not "8 pm";
  - phone numbers (10 digits or more, or 8 or more written with + or 0 in front or with spaces
    or dashes between the groups) by their last 10 digits;
  - English number words from two to twenty, and the tens (thirty, forty, ... ninety): "five
    days" needs a 5 or a "five" in the source. "one" is left out: it is mostly not a number;
    so is "two" in "two-wheeler".
Anything else is compared as written. A percentage is its number ("40%" is 40).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable

MULTIPLIERS = {"lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000, "crore": 10_000_000,
               "crores": 10_000_000, "cr": 10_000_000, "k": 1_000, "thousand": 1_000, "million": 1_000_000}
WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
         "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
         "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
PHONE_DIGITS = 10  # a run of this many digits is a phone number, compared by its last 10 ...
SHORT_PHONE_DIGITS = 8  # ... and of this many if it is written as one: +, 0 in front, or in groups
MIN_QUOTE_WORDS = 3

_AMPM = r"(?:a\.?\s?m\.?|p\.?\s?m\.?)(?![a-z])"
# In order: a phone number (digit groups joined by single spaces or dashes, + in front), a time
# with am/pm or a colon, a number (Indian or Western commas, a decimal part) with a multiplier,
# a number word.
_TOKEN = re.compile(
    r"(?P<phone>\+?\d(?:[\d]|[ \-](?=\d)){7,16}\d)"
    r"|(?P<time>(?<![\d.,])\d{1,2}(?:[:.]\d{2})?\s?" + _AMPM + r"|(?<![\d.,:])\d{1,2}:\d{2}(?![\d:]))"
    r"|(?P<num>(?<![\d.,])\d+(?:,\d{2,3})*(?:\.\d+)?(?:\s?(?:" + "|".join(sorted(MULTIPLIERS, key=len, reverse=True))
    + r")(?![a-z]))?)"
    r"|(?P<word>\b(?:" + "|".join(WORDS) + r")\b(?![\s-]?wheelers?\b))",
    re.I)


@dataclass(frozen=True)
class Number:
    text: str            # as written
    start: int
    end: int
    key: tuple           # ("n", Decimal) | ("t", hour, minute) | ("p", last 10 digits)


def ascii_digits(text: str) -> str:
    """Every decimal digit, in any script, as 0-9; the rest as it was, NFKC-normalised."""
    text = unicodedata.normalize("NFKC", text or "")
    return "".join(str(unicodedata.digit(ch)) if ch.isdigit() and unicodedata.category(ch) == "Nd" else ch
                   for ch in text)


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(",", "")).normalize()
    except InvalidOperation:
        return None


def _is_phone(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    written_as_one = raw.startswith(("+", "0")) or not raw.isdigit()
    return len(digits) >= PHONE_DIGITS or (written_as_one and len(digits) >= SHORT_PHONE_DIGITS)


def _key(kind: str, raw: str) -> tuple | None:
    if kind == "phone":
        return ("p", re.sub(r"\D", "", raw)[-10:])
    if kind == "time":
        m = re.match(r"(\d{1,2})(?:[:.](\d{2}))?\s?(a|p)?", raw, re.I)
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if half == "p" and hour < 12:
            hour += 12
        elif half == "a" and hour == 12:
            hour = 0
        if hour > 24 or minute > 59:
            return None
        return ("t", hour, minute)
    if kind == "word":
        return ("n", Decimal(WORDS[raw.lower()]))
    m = re.match(r"([\d,]+(?:\.\d+)?)\s?([a-z]*)", raw, re.I)
    value = _decimal(m.group(1))
    if value is None:
        return None
    if m.group(2):
        value = (value * MULTIPLIERS[m.group(2).lower()]).normalize()
    return ("n", value)


def numbers_in(text: str) -> list[Number]:
    """The numbers in `text`, in order, with where they are (in `text` as given)."""
    text = text or ""
    plain = ascii_digits(text)
    if len(plain) != len(text):  # NFKC changed the length: positions are of the normalised text
        text = plain
    found = []
    for m in _TOKEN.finditer(plain):
        kind = m.lastgroup
        raw = m.group(kind)
        if kind == "phone" and not _is_phone(raw):
            # Not a phone number after all ("1 2 3", "12345678"): its parts are numbers of their own.
            for part in re.finditer(r"\d+", raw):
                found.append(Number(text[m.start() + part.start():m.start() + part.end()], m.start() + part.start(),
                                    m.start() + part.end(), ("n", Decimal(part.group()))))
            continue
        key = _key(kind, raw)
        if key is not None:
            found.append(Number(text[m.start():m.end()], m.start(), m.end(), key))
    return found


def _same(key: tuple, have: set[tuple]) -> bool:
    if key in have:
        return True
    if key[0] == "n" and key[1] == key[1].to_integral_value() and 1 <= key[1] <= 12:
        hour = int(key[1])
        return ("t", hour, 0) in have or ("t", hour + 12, 0) in have
    if key[0] == "t" and key[2] == 0:
        hour = key[1] - 12 if key[1] > 12 else key[1]
        return 1 <= hour <= 12 and ("n", Decimal(hour)) in have
    return False


def unsupported_numbers(text: str, sources: Iterable[str]) -> list[str]:
    """The numbers in `text` (as written) that none of `sources` has; [] when every one is there."""
    have = {n.key for source in sources for n in numbers_in(source)}
    return [n.text for n in numbers_in(text) if not _same(n.key, have)]


def _plain(text: str) -> str:
    """For finding a quote: digits as 0-9, lower case, no punctuation, single spaces."""
    text = ascii_digits(text).casefold()
    text = re.sub(r"[‘’“”\"'`]", "", text)
    text = re.sub(r"[^\w₹%]+", " ", text)
    return " ".join(text.split())


def quote_found(quote: str, source: str) -> bool:
    """Whether `quote` is word for word in `source`, ignoring case, spacing and punctuation, and
    at least MIN_QUOTE_WORDS words long. A quote cut short with "..." is found when each part is,
    in order."""
    parts = [_plain(p) for p in re.split(r"\.\.\.|…", quote or "")]
    parts = [p for p in parts if p]
    if not parts or sum(len(p.split()) for p in parts) < MIN_QUOTE_WORDS:
        return False
    haystack, at = _plain(source), 0
    for part in parts:
        at = haystack.find(part, at)
        if at < 0:
            return False
        at += len(part)
    return True


def segments(text: str) -> list[tuple[str, bool]]:
    """`text` cut into (piece, is_a_number) pieces, to mark its numbers on the page."""
    text = text or ""
    shown = text if len(ascii_digits(text)) == len(text) else ascii_digits(text)
    out, at = [], 0
    for n in numbers_in(text):
        if n.start > at:
            out.append((shown[at:n.start], False))
        out.append((shown[n.start:n.end], True))
        at = n.end
    if at < len(shown):
        out.append((shown[at:], False))
    return out
