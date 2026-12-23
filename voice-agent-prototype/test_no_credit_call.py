"""A call to a business with no credit left (CREDITS=1, voice_agent/routing.py picked.no_credit):
the employee answers with the busy line in its own voice and the call ends. No network and
no API calls: the line is call_fakes.FakeWire, and nothing paid is started (no speech
recognition, no LLM, no TTS).

    python test_no_credit_call.py
"""

import asyncio
import sys

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeLLM, end_call, phone_call, tone
from voice_agent import call_records
from voice_agent.ops import bus

problems = 0
BUSY_S = 1.5  # the stand-in busy clip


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
    """CallWriter's submit(), keeping what it was given."""

    def __init__(self) -> None:
        self.submitted: list[call_records.CallRecord] = []

    def submit(self, record) -> bool:
        self.submitted.append(record)
        return True


class Router:
    credits = True


def no_credit_call(llm: FakeLLM):
    call, wire = phone_call(llm)
    call.records, call.router, call.credits_on = Records(), Router(), True
    call.no_credit, call.routed = True, True
    bus.call_started(call.call_id, source="vobiz (agent)", caller="+919000000001", callee="+918000000000")
    return call, wire


async def busy_line_then_hang_up() -> None:
    print("no credit: the busy line, in the employee's voice, then the call ends")
    since = len(LOG.lines)
    llm = FakeLLM("This should never be said.")
    call, wire = no_credit_call(llm)
    call.answer_busy()
    ended = await until(lambda: wire.closed)
    check("the busy line plays to the end, and the call ends after it",
          ended and checkpoints(wire) == ["busy"] and abs(wire.played_s - BUSY_S) < 0.1, (checkpoints(wire), wire.played_s))
    check("no barge-in on it: a caller saying hello does not pause it", call.barge_in is False)
    check("the log says why, in one line", len(lines_with("NO CREDIT", since)) == 1, lines_with("NO CREDIT", since))
    call.on_stt_event(type("Final", (), {"kind": "final", "text": "Hello? Hello?", "language": "en-IN"})())
    await asyncio.sleep(0.1)
    check("nothing the caller says is answered: the LLM is never asked", not llm.requests, llm.requests)
    await end_call(call)
    record = call.records.submitted[-1] if call.records.submitted else None
    check("the call's record goes to Postgres, marked no credit and not to be charged",
          record is not None and record.no_credit and record.outcome == call_records.NO_CREDIT
          and paid(record) == (0, ""), record and (record.no_credit, record.outcome))
    check("it is a lead even though the caller said nothing (\"Missed - no credit\")",
          record is not None and call_records.is_lead(record))


def paid(record) -> tuple[int, str]:
    """call_records.charge_of(record) as (paise, what for)."""
    charge = call_records.charge_of(record)
    return charge.paise, charge.what


async def no_busy_clip_yet() -> None:
    print("\nno busy clip recorded for this voice yet: the call-back line, else the goodbye, else hang up")
    since = len(LOG.lines)
    exotel_app.busy_at = lambda language, rate, voice: None
    try:
        call, wire = no_credit_call(FakeLLM())
        call.answer_busy()
        ended = await until(lambda: wire.closed)
        said = lines_with("NO CREDIT", since)
        check("the call-back line plays, and the log says to record the busy clips", ended
              and checkpoints(wire) == ["busy"] and wire.played_s > 0.5
              and "this voice has no busy clip yet: generate_goodbyes.py --missing" in said[0], (checkpoints(wire), said))
        await end_call(call)
        exotel_app.call_back_at = exotel_app.goodbye_at = lambda language, rate, voice: None
        call, wire = no_credit_call(FakeLLM())
        call.answer_busy()
        check("no clip at all: the call ends at once, rather than leave the caller in silence",
              await until(lambda: wire.closed) and wire.played_s == 0)
        await end_call(call)
    finally:
        exotel_app.busy_at, exotel_app.call_back_at, exotel_app.goodbye_at = stand_in, call_back_at, goodbye_at


def charges() -> None:
    print("\nwhat a call is charged (voice_agent/pricing.py, pricing.json)")
    from voice_agent.pricing import call_charge, load_pricing

    real = load_pricing(call_fakes.REAL_PRICING)
    check("the real pricing.json: ₹5 a minute for every voice (the owner's choice, 18 Dec 2026; what customers see; "
          "the 30% margin is internal), billing per minute", real.per_minute == {"standard": 500, "premium": 500}
          and real.one_rate == 500 and real.billing == "per_minute" and call_charge(real, 95, "cartesia") == 792,
          real.per_minute)
    prices = load_pricing()
    check("the tests' prices: ₹5 a minute in a standard voice, ₹7 in a premium (Cartesia) one",
          prices.per_minute == {"standard": 500, "premium": 700} and prices.tier_of("cartesia") == "premium"
          and prices.tier_of("sarvam") == "standard")
    check("billed per second, rounded up to a paisa: 95 s standard = 792 paise, 61 s premium = 712",
          call_charge(prices, 95, "sarvam") == 792 and call_charge(prices, 61, "cartesia") == 712,
          (call_charge(prices, 95, "sarvam"), call_charge(prices, 61, "cartesia")))
    check("a part second is a whole second; nothing for a call that never connected",
          call_charge(prices, 0.2, "sarvam") == 9 and call_charge(prices, 0, "sarvam") == 0)
    check("rent ₹749 a month, no trial credit, warnings at ₹100 and ₹25",
          prices.number_rent == 74900 and prices.trial_credit == 0 and prices.low_credit == (10000, 2500))
    base = dict(provider="vobiz", provider_call_id="c1", direction="inbound", from_number="+919000000001",
                to_number="+918000000000", started_at=1000.0, ended_at=1095.0, language="en", languages=("en",),
                end_reason="", recording_path="", summary="", outcome="", turns=())
    record = call_records.CallRecord(**base, charge=True, version_used=True, voice_backend="sarvam")
    check("a call its own employee answered: charged, with what for",
          paid(record) == (792, "1 min 35 s, Starter voice at ₹5 a minute"), paid(record))
    for label, changes in (("credits off", {"charge": False}), ("EMPLOYEE answered, not the workspace's own",
                                                                {"version_used": False}),
                           ("the busy line (no credit)", {"no_credit": True})):
        check(f"not charged: {label}", paid(
            call_records.CallRecord(**{**base, "charge": True, "version_used": True, **changes})) == (0, ""))


stand_in = lambda language, rate, voice: tone(BUSY_S, rate=rate)  # noqa: E731
call_back_at, goodbye_at = exotel_app.call_back_at, exotel_app.goodbye_at


async def main() -> None:
    exotel_app.busy_at = stand_in
    await busy_line_then_hang_up()
    await no_busy_clip_yet()
    charges()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all checks passed' if not problems else f'{problems} FAILED'}")
    sys.exit(1 if problems else 0)
