"""A call nobody answers (voice_agent/routing.py picked.closed): the number's employee is paused, or
it has no live employee, or who answers cannot be found. The caller hears the closed line ("Sorry,
we can't take your call right now. Please call again later.") and the call ends; never another
business's employee (17 Dec 2026: a paused number was answered by the server's own solar employee).
No network and no API calls: the line is call_fakes.FakeWire, and nothing paid is started.

    python test_closed_call.py
"""

import asyncio
import sys

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeLLM, end_call, phone_call, tone
from voice_agent import call_records, finance
from voice_agent.ops import bus
from voice_agent.routing import Picked
from voice_agent.style import BUSY, CLOSED

problems = 0
CLOSED_S = 1.2  # the stand-in closed clip


def check(label: str, ok: bool, detail: object = "") -> None:
    global problems
    problems += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


async def until(condition, timeout: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def checkpoints(wire) -> list[str]:
    return [what.split(" ", 1)[1] for _, what in wire.events if what.startswith("checkpoint")]


def lines_with(text: str, since: int) -> list[str]:
    return [line for line in LOG.lines[since:] if text in line]


class Records:
    def __init__(self) -> None:
        self.submitted: list[call_records.CallRecord] = []

    def submit(self, record) -> bool:
        self.submitted.append(record)
        return True


class ClosedRouter:
    """Stands in for routing.Router: every number is closed, in the employee's own voice."""

    credits = False
    booking = False

    def __init__(self, employee) -> None:
        self.fallback = employee
        self.picks = 0

    async def pick(self, dialled: str) -> Picked:
        self.picks += 1
        return Picked(self.fallback, b"", None, "closed: employee paused", closed=True)


async def closed_line_then_hang_up() -> None:
    print("the number's employee is paused: the closed line, then the call ends")
    since = len(LOG.lines)
    llm = FakeLLM("This should never be said.")
    call, wire = phone_call(llm)
    call.records, call.router = Records(), ClosedRouter(call.employee)
    await call.pick_employee("+918000000000")
    check("the router's closed answer is taken: nothing routed, no greeting of anyone's",
          call.closed and not call.routed, (call.closed, call.routed))
    bus.call_started(call.call_id, source="vobiz (agent)", caller="+919000000001", callee="+918000000000")
    call.answer_closed()
    ended = await until(lambda: wire.closed)
    check("the closed line plays to the end, and the call ends after it",
          ended and checkpoints(wire) == ["closed"] and abs(wire.played_s - CLOSED_S) < 0.1,
          (checkpoints(wire), wire.played_s))
    check("no barge-in on it", call.barge_in is False)
    check("the log says why, in one line", len(lines_with("CLOSED:", since)) == 1, lines_with("CLOSED:", since))
    call.on_stt_event(type("Final", (), {"kind": "final", "text": "Hello? Solar?", "language": "en-IN"})())
    await asyncio.sleep(0.1)
    check("nothing the caller says is answered: the LLM is never asked", not llm.requests, llm.requests)
    await end_call(call)
    record = call.records.submitted[-1] if call.records.submitted else None
    check("the call's record: outcome \"closed\", not charged, not a lead",
          record is not None and record.closed and record.outcome == call_records.CLOSED
          and call_records.charge_of(record).paise == 0 and not call_records.is_lead(record),
          record and (record.closed, record.outcome))
    check("  with a summary saying why, for the Conversations page",
          record is not None and record.summary == call_records.CLOSED_SUMMARY, record and record.summary)


async def no_closed_clip_yet() -> None:
    print("\nno closed clip recorded for this voice yet: the call ends at once (never the busy line's call-back promise)")
    exotel_app.closed_at = lambda language, rate, voice: None
    try:
        call, wire = phone_call(FakeLLM())
        call.closed = True
        bus.call_started(call.call_id, source="vobiz (agent)", caller="+919000000001", callee="+918000000000")
        call.answer_closed()
        check("no clip: the call ends at once, with nothing played",
              await until(lambda: wire.closed) and wire.played_s == 0 and checkpoints(wire) == [],
              (wire.played_s, checkpoints(wire)))
        await end_call(call)
    finally:
        exotel_app.closed_at = stand_in


def lines_and_money() -> None:
    print("\nthe closed line itself, and its money")
    check("one closed line in every language the busy line has", set(CLOSED) == set(BUSY), sorted(CLOSED))
    check("it promises no call back (the employee is paused: nobody will call)",
          not any("call back" in text.lower() or "call you back" in text.lower() for text in CLOSED.values()),
          CLOSED)
    check("call_finance knows why a closed call earned nothing", "closed" in finance.NOT_CHARGED)


stand_in = lambda language, rate, voice: tone(CLOSED_S, rate=rate)  # noqa: E731


async def main() -> None:
    exotel_app.closed_at = stand_in
    await closed_line_then_hang_up()
    await no_closed_clip_yet()
    lines_and_money()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all checks passed' if not problems else f'{problems} FAILED'}")
    sys.exit(1 if problems else 0)
