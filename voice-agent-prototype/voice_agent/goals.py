"""The call's goal, turn by turn: what the team needs from this caller, what is known, what is
still needed (GOAL_CHECKLIST, on).

An employee that collects details (EmployeeConfig.details: name, area, bill, roof...) has them
in its prompt as a list to ask for. The model has to work out on every turn which it already
has, from the whole conversation, and on 10 Dec 2026 it asked the roof question the caller had
just said they did not know and drifted to the subsidy before the area was settled. So the
model is told, on every turn:

    GOAL: what the team needs from this caller.
    Known: Name: Parthi; Area / locality: Nellore; Monthly electricity bill: 2000.
    Still needed: Roof type (what kind of roof ...); Own or rented (...); Preferred callback time (...).
    Answer the caller's own question first ...

and decides the next step itself. What is known comes from the same request that notes the
details after the call (voice_agent/details.py extract), run during the call in the background,
after a turn of the caller's, at most once every REFRESH_EVERY_S, and only while something is
still needed: never in the way of a reply. A returning caller's details (voice_agent/
caller_memory.py) are known from the start.

What it costs: one request of about 1,500 tokens in and 150 out each time, about Rs 0.06 on
Sarvam's qwen, so about 8 a three-minute call and Rs 0.50. Sarvam allows 50 requests a minute;
a call makes about 6 for its replies and at most 3 more for this. GOAL_CHECKLIST=off: none of it,
as before 11 Dec 2026.
"""

from __future__ import annotations

import os

REFRESH_EVERY_S = 20.0  # the most often what is known is worked out again
MIN_CALLER_WORDS = 2  # a turn of one word ("okay") is not worth a request


def checklist_on() -> bool:
    """GOAL_CHECKLIST: the model is told on every turn what is known and still needed. On unless
    GOAL_CHECKLIST=off; off, as before 11 Dec 2026."""
    return (os.getenv("GOAL_CHECKLIST") or "on").strip().lower() not in ("off", "0", "no", "false")


class Checklist:
    """The details the employee collects, and the values found for them so far."""

    def __init__(self, details, known: dict[str, str] | None = None) -> None:
        self.details = tuple(details)
        keys = {d.key for d in self.details}
        self.known: dict[str, str] = {k: v for k, v in (known or {}).items() if k in keys and v}
        self.last_at: float | None = None  # when the last refresh started (the call's clock)
        self.running = False
        self.refreshes = 0

    def needed(self) -> list:
        """What is still to be asked: never a detail the AI only notes from the call (Detail.noted)."""
        return [d for d in self.details if d.key not in self.known and not d.noted]

    def due(self, now: float, caller_words: int) -> bool:
        """A refresh is worth starting now: something is still needed, none is running, the last
        one started REFRESH_EVERY_S ago or more, and the caller said more than a word."""
        return (bool(self.needed()) and not self.running and caller_words >= MIN_CALLER_WORDS
                and (self.last_at is None or now - self.last_at >= REFRESH_EVERY_S))

    def update(self, found: dict[str, str | None]) -> list[str]:
        """What the request found this time: a value replaces the one before (the caller may have
        corrected it); None keeps it. The keys newly known."""
        new = []
        for d in self.details:
            value = found.get(d.key)
            if value:
                if d.key not in self.known:
                    new.append(d.key)
                self.known[d.key] = value
        return new

    def note(self) -> str:
        """The per-turn note, or '' when the employee collects nothing."""
        if not self.details:
            return ""
        labels = {d.key: d.label for d in self.details}
        noted = {d.key for d in self.details if d.noted}
        known = "; ".join(f"{labels[k]}: {v}" for k, v in self.known.items() if k not in noted)
        needed = "; ".join(f"{d.label} ({d.ask})" for d in self.needed())
        lines = ["GOAL: what the team needs from this caller, so they can follow up."]
        lines.append(f"Known: {known}." if known else "Known: nothing yet.")
        if needed:
            lines.append(f"Still needed: {needed}.")
            lines.append(
                "Answer the caller's own question first. Then, if it fits, ask for one thing that is still needed, "
                "whichever comes most naturally next; never two questions at once, and never ask for anything known. "
                "If the caller does not know something or would rather not say, leave it and go on.")
        else:
            lines.append("Nothing more is needed: answer their questions, then agree the next step and say it back "
                         "once in one sentence.")
        return "\n".join(lines)
