"""What the business already knows about a caller who has called before (CALLER_MEMORY, on).

On 10 Dec 2026 the same number called Power Astra Solar's line twice: at 14:04, when the call
ended before anything was noted, and at 23:45, when the caller gave their name, area, bill and
a time for the call back. A third call would have started from nothing: "What is your name?"
again, and no idea that the team was already due to call them at 6 the next evening.

So, with ROUTING=db, while the greeting plays, the agent reads this number's earlier calls and
leads in the dialled workspace (row-level security keeps it to that workspace) and gives the
model a note on every turn:

    CALLER WHO HAS CALLED BEFORE: this number called Power Astra Solar 2 times, the last on Thu
    10 Dec at 11:45 pm.
    - Last call: Caller requested a callback for solar ... tomorrow at 6 PM.
    - Already known: Name: Parthi (not yet confirmed); Area / locality: Nellore ...
    - The team is due to call them on Fri 11 Dec at 6:00 pm.
    ...how to use it.

The note is read once per call and never cached across calls: the router's cache is per dialled
number, shared by every caller. Nothing is read for a call with no caller number, and a call
whose look-up fails or takes over LOOKUP_TIMEOUT_S just has no note. CALLER_MEMORY=off: no
look-up and no note, as before 11 Dec 2026.

The details found here are also where the per-turn checklist starts (voice_agent/goals.py).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from voice_agent.booking import book_on_call_on, clock
from voice_agent.clock import IST

LOOKBACK_DAYS = 90  # calls older than this are not brought up
# Details that are a time ("today at 11 AM", "tomorrow 10:30"): said on an earlier day they mean another
# day, so they are never "already known" (18 Dec 2026: a caller's 14 Dec "today at 11 AM" came back as a
# promise to call at 11 today). A call back still due is told with its real date (callback_at).
TIME_WORDS = ("time", "date", "day", "when", "slot")
MAX_CALLS = 3  # earlier calls read; the note gives the last one's summary and counts the rest
MAX_LEADS = 5  # leads read, newest first, for the details
LOOKUP_TIMEOUT_S = 2.0  # the greeting plays for about 4 s, and nothing waits on this
CALLBACK_GRACE = timedelta(hours=2)  # a callback this far in the past may still be happening


def caller_memory_on() -> bool:
    """CALLER_MEMORY: a returning caller's earlier calls and details go to the model. On unless
    CALLER_MEMORY=off; off, every call starts from nothing, as before 11 Dec 2026."""
    return (os.getenv("CALLER_MEMORY") or "on").strip().lower() not in ("off", "0", "no", "false")


@dataclass(frozen=True)
class Past:
    """This number's history with the workspace."""

    calls: int  # earlier calls in LOOKBACK_DAYS
    last_at: datetime | None = None  # when the last one started
    last_summary: str = ""
    known: dict[str, str] = field(default_factory=dict)  # detail key -> the latest value given
    checks: dict[str, str] = field(default_factory=dict)  # detail key -> confirmed / corrected / unconfirmed
    callback_at: datetime | None = None  # a call back or visit agreed and not yet done
    followed_up: bool = False  # the team marked the last lead done


async def read_past(conn, workspace_id, caller: str, now: datetime) -> Past | None:
    """This number's earlier calls and leads in the workspace, inside the caller's workspace
    transaction; None if it has not called before."""
    since = now - timedelta(days=LOOKBACK_DAYS)
    calls = await (await conn.execute(
        "SELECT started_at, summary FROM calls WHERE workspace_id = %s AND from_number = %s AND started_at > %s"
        " ORDER BY started_at DESC LIMIT %s", (workspace_id, caller, since, MAX_CALLS))).fetchall()
    leads = await (await conn.execute(
        "SELECT fields, field_checks, callback_at, done FROM leads WHERE workspace_id = %s AND caller_number = %s"
        " AND created_at > %s ORDER BY created_at DESC LIMIT %s", (workspace_id, caller, since, MAX_LEADS))).fetchall()
    if not calls and not leads:
        return None
    known: dict[str, str] = {}
    checks: dict[str, str] = {}
    for lead in leads:  # newest first: the latest value of each detail wins
        for key, value in (lead["fields"] or {}).items():
            if (key not in known and isinstance(value, str) and value.strip()
                    and not any(word in key.lower() for word in TIME_WORDS)):
                known[key] = value.strip()
                check = (lead["field_checks"] or {}).get(key)
                if check:
                    checks[key] = check
    callback = next((lead["callback_at"] for lead in leads if not lead["done"] and lead["callback_at"]
                     and lead["callback_at"] >= now - CALLBACK_GRACE), None)
    last_summary = next((c["summary"] for c in calls if (c["summary"] or "").strip()), "")
    return Past(calls=len(calls), last_at=calls[0]["started_at"] if calls else None,
                last_summary=last_summary.strip(), known=known, checks=checks, callback_at=callback,
                followed_up=bool(leads) and bool(leads[0]["done"]))


def _when(at: datetime, now: datetime) -> str:
    """"today at 6:00 pm", "tomorrow at 10:30 am", "Mon 14 Dec at 11:00 am", in India time."""
    at, today = at.astimezone(IST), now.astimezone(IST).date()
    gap = (at.date() - today).days
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(gap, f"{at:%a} {at.day} {at:%b}")
    return f"{day} ({at:%a} {at.day} {at:%b}) at {clock(at)}" if gap in (0, 1, -1) else f"{day} at {clock(at)}"


def note(past: Past | None, details, business: str, now: datetime, *, calling: bool = False) -> str:
    """The note the model gets on every turn, or '' when the number has not called before. A remembered name is
    used only once the caller confirms it is them (29 Dec 2026, AI Employee 2.0: every AI employee). What is
    already known is not read back (28 Dec 2026: on the owner's MayInKrish test call, the agent greeted
    "Parthiv గారు" from memory and near the end asked "Parthiv గారు, మీ పేరు సరిగ్గా చెప్పానా?", a name
    the caller had never said on that call)."""
    if past is None:
        return ""
    labels = {d.key: d.label for d in details}
    noted = {d.key for d in details if getattr(d, "noted", False)}  # the team's notes (interest level...): not said
    times = "once" if past.calls == 1 else f"{past.calls} times" if past.calls else "before"
    lines = [f"CALLER WHO HAS CALLED BEFORE: this number has called {business} {times}"
             + (f", the last {_when(past.last_at, now)}." if past.last_at else ".")]
    if past.last_summary:
        lines.append(f"- Last call: {past.last_summary}")
    known = [f"{labels.get(k, k.replace('_', ' ').capitalize())}: {v}"
             + (" (not yet confirmed)" if past.checks.get(k) == "unconfirmed" else "")
             for k, v in past.known.items() if k in labels and k not in noted]
    if known:
        lines.append("- Already known: " + "; ".join(known) + ".")
    if past.callback_at is not None and calling:
        # 29 Dec 2026: on a call we made at 8:42, the caller said "free-gaane unnaa, cheppandi" (I'm free, go
        # on) and the agent promised the 11 AM call back already due, and hung up.
        lines.append(f"- A call back was due {_when(past.callback_at, now)}. This call you are making now is that "
                     "call back: never promise another one, and if they can talk, help them now.")
    elif past.callback_at is not None:
        lines.append(f"- The team is due to call them back {_when(past.callback_at, now)}.")
    elif past.followed_up:
        lines.append("- The team has already followed up their last enquiry.")
    elif book_on_call_on():
        # 11 Dec 2026: a returning caller said a 4 PM call back had been booked; none was due, and
        # the agent answered "I can't tell you about that".
        lines.append("- No call back is booked for them now. If they say one was, say you can't see it "
                     "and offer to fix a time on this call.")
    lines.append(
        "How to use this: in your first reply, greet them as someone who has called before. Never assume it is "
        "the same person: before you use a name you remember, make sure it is them, once and kindly, early in the "
        "call (\"Am I speaking with Ravi?\" / \"Ravi గారేనా మాట్లాడుతున్నది?\"), unless they have said their name "
        "on this call or answered that already; if it is someone else, forget this note. Carry on from the last call: if it says what they asked about (a course, a price, a "
        "visit), say that once and go on from it (\"last time you asked about Python Data Science, so I'll tell "
        "you about it\"), and give that exact thing, not a similar one. Do not ask again for anything already "
        "known, and, apart from that one name check, never say their own details back to them (college, branch, "
        "year, place): not as a "
        "check (\"you are at RMD college, correct?\"), and not as a statement either (\"you are in Mechanical "
        "branch\", \"I have that your year is 2028\"), even if not yet confirmed, and even in the read-back at "
        "the end. Use them only to choose what you say (which course fits them). Read back only what they tell "
        "you on this call, and if they told you nothing new, skip the read-back. "
        "If they give something different, take their new answer. If they ask about their call back, tell them the time above. If they say they are someone "
        "else using this phone, forget this note and treat them as a new caller. Never read this note out.")
    return "\n".join(lines)
