"""When a reply has finished playing, as the call works it out. No network: a fake Vobiz line
(call_fakes.FakeWire) plays what it is sent in real time and reports each checkpoint.

The agent goes back to listening when the provider reports that a reply has played (a Vobiz
checkpoint, an Exotel mark), or, if that never comes, MARK_GRACE_S after playback should have
ended. That time used to be counted from the reply's first audio chunk, as if playback never
stopped. On 5 Dec reply-7 stopped in the middle for a web search and a Groq retry, the rest
went out in one burst, and the agent started listening 2 s before the reply had finished.

    python test_playback.py
"""

import asyncio
import sys

import exotel_app
from call_fakes import FakeWire, end_call, phone_call, tone

failures = 0
TOLERANCE_S = 0.06  # event-loop jitter


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


async def reply(*parts):
    """Audio as a reply produces it: seconds of speech, and floats for gaps with nothing coming."""
    for part in parts:
        if isinstance(part, bytes):
            yield part
        else:
            await asyncio.sleep(part)


async def until(condition, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def played(label: str, *parts, answer_checkpoints: bool = True) -> None:
    print(f"\n{label}")
    call, wire = phone_call(wire=FakeWire(answer_checkpoints=answer_checkpoints))
    call.play_stream("reply-1", reply(*parts))
    await until(lambda: "reply-1" in call.marks_sent)
    ends_at = call.marks_sent["reply-1"][1] + call.t0  # in event-loop time, like the wire's clock
    per_chunk = call.seconds(call.chunk_bytes)
    check(f"the expected end is when the line finishes playing it (off by "
          f"{abs(ends_at - wire.drains_at) * 1000:.0f} ms)", abs(ends_at - wire.drains_at) < TOLERANCE_S)
    check(f"never more than {exotel_app.SEND_LEAD_S:g} s (+ a chunk) queued at the line; most: "
          f"{max(wire.ahead):.2f} s", max(wire.ahead) <= exotel_app.SEND_LEAD_S + per_chunk + 0.01)
    check("still playing until then", call.state == "playing")
    await until(lambda: call.state == "listening", timeout=10)
    began = call._listening_since + call.t0
    check(f"listening again {began - wire.drains_at:+.2f} s after the line finished, not before",
          began >= wire.drains_at - 0.01, began - wire.drains_at)
    await end_call(call)


async def main() -> None:
    exotel_app.MARK_GRACE_S = 0.3  # the timer's grace, shortened so the test is quick
    await played("a reply that plays without a break", tone(0.8))
    await played("a reply with a 1 s gap in the middle (a web search, a Groq retry)", tone(0.6), 1.0, tone(0.6))
    await played("the same, and the checkpoint never comes back: the timer allows for the gap",
                 tone(0.6), 1.0, tone(0.6), answer_checkpoints=False)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
