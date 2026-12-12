"""MAX_CALL_MINUTES (finance step 4): a call that reaches its limit is wrapped up politely. On a
fake Vobiz line with a scripted LLM (call_fakes.py), with the limit shrunk to seconds. Nothing
paid, nothing on the network.

    python test_max_call.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace

from call_fakes import FakeLLM, end_call, phone_call  # noqa: F401,E402  (sets fake keys first)

import exotel_app  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def setting() -> None:
    print("the setting (MAX_CALL_MINUTES)")
    saved = os.environ.pop("MAX_CALL_MINUTES", None)
    try:
        check("unset: 10 minutes", exotel_app.max_call_s() == 600)
        for raw, want in (("15", 900), ("0", None), ("off", None), ("500", 7200), ("x", 600)):
            os.environ["MAX_CALL_MINUTES"] = raw
            check(f"{raw!r}: {want}", exotel_app.max_call_s() == want, exotel_app.max_call_s())
    finally:
        os.environ.pop("MAX_CALL_MINUTES", None)
        if saved is not None:
            os.environ["MAX_CALL_MINUTES"] = saved


async def wait_until(test, seconds: float) -> bool:
    for _ in range(int(seconds / 0.05)):
        if test():
            return True
        await asyncio.sleep(0.05)
    return test()


def shrink(limit_s: float, before_s: float, grace_s: float) -> None:
    exotel_app.WRAP_UP_BEFORE_S, exotel_app.WRAP_UP_GRACE_S = before_s, grace_s


async def wrap_up_reply() -> None:
    print("\nthe caller talks near the limit: the reply wraps up, and the call ends after it")
    shrink(3.0, 2.5, 5.0)
    llm = FakeLLM("We will call you back soon. Thank you, goodbye!")
    call, wire = phone_call(llm)
    exotel_app.load_goodbyes(call.employee)
    call.spawn(call.watch_length(3.0), "call length")
    await wait_until(lambda: call._wrap_up, 2.0)
    check("half a second in, the wrap-up is on", call._wrap_up)
    call.on_stt_event(SimpleNamespace(kind="final", text="Tell me about subsidies.", language="en-IN"))
    closed = await wait_until(lambda: wire.closed, 6.0)
    sent = llm.requests[0]["messages"] if llm.requests else []
    check("the request carried the wrap-up note", any(exotel_app.WRAP_UP_NOTE in str(m.get("content")) for m in sent))
    check("its reply played, then the call ended on its checkpoint (no goodbye clip on top)",
          closed and call._hang_up_after == "reply-1" and "checkpoint reply-1" in [w for _, w in wire.events]
          and not any("goodbye" in w for _, w in wire.events), [w for _, w in wire.events][-6:])
    await end_call(call)


async def quiet_at_limit() -> None:
    print("\nthe line is quiet at the limit: the goodbye clip, then the end")
    shrink(1.0, 0.5, 5.0)
    call, wire = phone_call(FakeLLM())
    exotel_app.load_goodbyes(call.employee)
    call.spawn(call.watch_length(1.0), "call length")
    closed = await wait_until(lambda: wire.closed, 8.0)
    check("the goodbye clip played and the call ended after it", closed and call._hang_up_after == "goodbye"
          and "checkpoint goodbye" in [w for _, w in wire.events], [w for _, w in wire.events][-5:])
    await end_call(call)


async def stuck() -> None:
    print("\nstill busy long after the limit: ended anyway")
    shrink(0.6, 0.3, 0.6)
    call, wire = phone_call(FakeLLM())
    call._speech_started = 0.1  # the caller never stops talking
    call.spawn(call.watch_length(0.6), "call length")
    closed = await wait_until(lambda: wire.closed, 4.0)
    check("closed after the grace, without a goodbye over the caller", closed and call._hang_up_after is None)
    await end_call(call)


async def ending_already() -> None:
    print("\na call already ending (the caller said bye) is left alone")
    shrink(0.6, 0.3, 30.0)
    call, wire = phone_call(FakeLLM())
    call._hang_up_after = "goodbye"
    task = call.spawn(call.watch_length(0.6), "call length")
    await asyncio.sleep(0.5)
    check("no wrap-up note once the call is ending", task.done() and not call._wrap_up)
    await end_call(call)


def main() -> None:
    setting()
    saved = exotel_app.WRAP_UP_BEFORE_S, exotel_app.WRAP_UP_GRACE_S
    try:
        asyncio.run(wrap_up_reply())
        asyncio.run(quiet_at_limit())
        asyncio.run(stuck())
        asyncio.run(ending_already())
    finally:
        exotel_app.WRAP_UP_BEFORE_S, exotel_app.WRAP_UP_GRACE_S = saved
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
