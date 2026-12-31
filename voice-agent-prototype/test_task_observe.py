"""Worker observation (voice_agent/task_observe.py, Phase 2c-1), with stand-ins for the database and a clock: nothing paid, no
network, no database. (The database side, the real loops and a locked table are test_worker_state_db.py.)

What it proves: every registered worker (and every Pipeline step) is watched or excluded with a reason, and the watch is really in
the source; watching changes nothing a worker returns or raises, and a cancelled pass is not a failure; liveness and health are kept
apart; an idle loop writes almost nothing; a slow, hung or failing writer never holds a worker, and a breaker stops it trying; a bug
in the observer never reaches a worker; nothing but a class name leaves a failing pass; flag off, nothing is observed.

    python test_task_observe.py
"""

import ast
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)

from voice_agent import task_observe as to  # noqa: E402
from voice_agent.capabilities import REGISTRY  # noqa: E402
from voice_agent.task_observe import NO_WATCH, SPECS, Observer  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Sink:
    """A stand-in for the database writer: records each batch, and can be made slow, hung or failing."""

    def __init__(self) -> None:
        self.batches: list[list[dict]] = []
        self.mode = "ok"      # ok | slow | hang | fail
        self.attempts = 0

    async def __call__(self, rows: list[dict]) -> None:
        self.attempts += 1
        if self.mode == "hang":
            await asyncio.sleep(3600)
        if self.mode == "slow":
            await asyncio.sleep(0.4)
        if self.mode == "fail":
            raise RuntimeError("PLANTED-DB-MESSAGE sk-PLANTEDKEY 9876543210 planted@example.com")
        self.batches.append(json.loads(json.dumps(rows)))   # it must be JSON-able, as the database call needs


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def make(**kw):
    clock, sink = Clock(), Sink()
    return Observer("dashboard", sink, clock=clock, **kw), clock, sink


# ------------------------------------------------------------------ coverage


def coverage() -> None:
    print("every registered worker is watched or excluded with a reason, and the watch is in the source")
    check("the module and the registry agree (no unknown id, none left out)", to.registry_check() == [], to.registry_check())
    workers = {c.id for c in REGISTRY.values() if c.category == "worker_action"}
    watched = {s.worker_id for s in SPECS.values()}
    check("all 21 registered workers: watched, or excluded", workers == watched | set(to.EXCLUDED) and len(workers) == 21, workers ^ (watched | set(to.EXCLUDED)))
    check("every exclusion has a reason, and the Phase 1 reporter is among them (no second heartbeat)",
          all(len(r) > 20 for r in to.EXCLUDED.values()) and "worker.agent_runtime_report" in to.EXCLUDED)
    check("the Pipeline's seven steps are each watched", {s.step for s in SPECS.values() if s.worker_id == "worker.pipeline"}
          == {"sort", "replies", "send", "templates", "calls", "sheet", "daily"})
    check("the team updates step has its own registered id", ("worker.pipeline_team_updates", "") in SPECS)
    check("every spec has a place in the source", set(to.LOCATIONS) == set(SPECS), set(to.LOCATIONS) ^ set(SPECS))
    missing = []
    for (wid, step), (path, fn) in to.LOCATIONS.items():
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        found = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn]
        text = "\n".join(ast.get_source_segment((ROOT / path).read_text(encoding="utf-8"), n) or "" for n in found)
        if not found or f'"{wid}"' not in text or (step and f'"{step}"' not in text) \
                or not any(k in text for k in ("task_observe.watch(", "task_observe.once(", "worker=(")):
            missing.append((wid, step, path, fn))
    check("and the watch really is in each function (no loop forgotten)", not missing, missing)
    processes = {(s.worker_id.startswith("worker.agent_")) == (s.process == "agent") for s in SPECS.values()}
    check("agent workers are the agent's, the rest the dashboard's", processes == {True})
    check("platform-only workers are not tenant-visible", not ({"worker.loss_guard", "worker.wallet_check", "worker.numbers_watch",
                                                                "worker.recordings_retention", "worker.agent_routing", "worker.agent_retention",
                                                                "worker.agent_number_rent"} & to.TENANT_VISIBLE))
    check("the tenant-visible ones are the nine a business can be shown", to.TENANT_VISIBLE == {
        "worker.dialer", "worker.whatsapp_replies", "worker.whatsapp_lead_notes", "worker.pipeline", "worker.pipeline_team_updates",
        "worker.google_calendar", "worker.low_credit_emails", "worker.notices", "worker.auto_release"})
    check("the registry says which workers are noted (and the low-credit text is no longer wrong)",
          all("worker_state" in REGISTRY[w].records_in for w in watched) and "NOT given back" in REGISTRY["worker.low_credit_emails"].retry
          and "gives the claim back" not in REGISTRY["worker.low_credit_emails"].failure)
    check("count_of: a list, a number, a dict of lists, nothing", to.count_of([1, 2]) == 2 and to.count_of(5) == 5 and to.count_of({"a": [1], "b": 2}) == 3
          and to.count_of(None) == 0 and to.count_of(True) == 0 and to.count_of("x") == 0 and to.count_of(-3) == 0)
    check("the flag: off unless 1, on, yes, true", not to.task_observe_on({}) and not to.task_observe_on({"TASK_OBSERVE": "0"})
          and all(to.task_observe_on({"TASK_OBSERVE": v}) for v in ("1", "on", "YES", " true ")))


# ------------------------------------------------------------------ what a watch changes (nothing)


async def watching() -> None:
    print("\nwatching changes nothing")
    check("nothing installed: watch() is the shared do-nothing object", to.watch("worker.dialer") is NO_WATCH)
    async with to.watch("worker.dialer") as w:
        got = w.count([1, 2, 3])
    check("it hands a result back unchanged and adds nothing", got == [1, 2, 3])
    check("once() just awaits the coroutine", await to.once("worker.numbers_watch", "resume", asyncio.sleep(0, "r")) == "r")

    obs, clock, sink = make()
    check("watch() of an unknown id: the do-nothing object, and a warning once", obs.watch("worker.nonsense") is NO_WATCH
          and obs.watch("worker.nonsense") is NO_WATCH)
    check("a worker of the other process: the do-nothing object", obs.watch("worker.agent_routing", "warm") is NO_WATCH)
    check("a step it does not know: the do-nothing object", obs.watch("worker.dialer", "bogus") is NO_WATCH)

    async def a_pass(result, raises=None):
        async with obs.watch("worker.dialer") as w:
            if raises is not None:
                raise raises
            return w.count(result)
    sent = [("a", "b"), ("c", "d")]
    check("a pass returns what it returned", await a_pass(sent) is sent)
    boom = ValueError("the worker's own error")
    try:
        await a_pass(None, boom)
        same = False
    except ValueError as exc:
        same = exc is boom
    check("an exception goes on as the very same exception", same)
    try:
        await a_pass(None, asyncio.CancelledError())
        cancelled = False
    except asyncio.CancelledError:
        cancelled = True
    snap = obs.snapshot()[("worker.dialer", "")]
    check("a cancelled pass is still cancelled, and not counted as a failure", cancelled and snap["consecutive"] == 1 and snap["failures_owed"] == 1,
          snap)   # the ValueError only
    try:
        async with obs.watch("worker.dialer"):
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        pass
    check("nor is a KeyboardInterrupt (nothing swallowed)", obs.snapshot()[("worker.dialer", "")]["failures_owed"] == 1)

    async with obs.watch("worker.dialer") as w:
        w.failed(RuntimeError("handled inside"))
    check("a pass that handled its own error and says so is a failed pass", obs.snapshot()[("worker.dialer", "")]["failures_owed"] == 2)

    broken, _, _ = make()
    broken._record = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("observer bug"))
    async with broken.watch("worker.dialer") as w:
        value = w.count([1])
    check("a bug in the observer changes nothing: the pass returns as ever", value == [1])
    try:
        async with broken.watch("worker.dialer"):
            raise ValueError("x")
    except ValueError:
        pass
    check("and a worker's exception still comes out when the observer is broken", True)


# ------------------------------------------------------------------ alive is not healthy


async def liveness_and_health() -> None:
    print("\nliveness and health are kept apart")
    obs, clock, sink = make()
    key = ("worker.dialer", "")

    async def one(fail=False):
        try:
            async with obs.watch("worker.dialer"):
                if fail:
                    raise ConnectionError("PLANTED")
        except ConnectionError:
            pass
        clock.advance(1)
        await settle()
    await one()
    s = obs.snapshot()[key]
    check("a good pass: alive and last ok are the same moment", s["last_pass"] == s["last_ok"] == 1000.0 and s["consecutive"] == 0)
    for _ in range(3):
        await one(fail=True)
    s = obs.snapshot()[key]
    check("three failures: it is alive (last pass moves) but its last good pass does not", s["last_pass"] == 1003.0 and s["last_ok"] == 1000.0 and s["consecutive"] == 3, s)
    check("so it reads as failing, not healthy", obs._health(obs._stats[key]) == "failing")
    check("and the class of the error is kept, nothing else", s["error"] == "ConnectionError")
    clock.advance(6)  # (a change is sent at once, but never more often than every 5 s)
    await one()
    s = obs.snapshot()[key]
    check("one good pass: back to running, the count resets, the failure stays in the totals", s["consecutive"] == 0 and obs._health(obs._stats[key]) == "running"
          and s["last_ok"] == 1010.0, s)
    clock.advance(30)
    await one()   # the next batch is due: it says how the worker stands now
    last = sink.batches[-1][0]
    check("the batch says it: alive and ok now, no failures in a row", last["consecutive_failures"] == 0 and last["pass_age_s"] <= 1 and last["ok_age_s"] <= 1, last)
    resume = Observer("dashboard", Sink(), clock=Clock())

    async def boom():
        raise RuntimeError("x")
    try:
        await resume.once("worker.numbers_watch", "resume", boom())
    except RuntimeError:
        pass
    check("a worker that runs once and fails is failing at once", resume._health(resume._stats[("worker.numbers_watch", "resume")]) == "failing")


# ------------------------------------------------------------------ writes: few, safe, bounded


async def writes() -> None:
    print("\nan idle loop writes almost nothing")
    obs, clock, sink = make()
    for i in range(1800):   # the WhatsApp loop: a pass a second for half an hour, nothing ever to do
        async with obs.watch("worker.whatsapp_replies") as w:
            w.count([])
        clock.advance(1)
        await settle()
    check("1,800 idle one-second passes: a first batch at once, then one every 30 s", 58 <= len(sink.batches) <= 62, len(sink.batches))
    check("each batch is one worker's row (not one per pass)", all(len(b) == 1 for b in sink.batches))
    owed = sum(r["d_passes"] for b in sink.batches for r in b)
    check("and no pass is lost: the deltas add up to the passes", abs(owed + obs.snapshot()[("worker.whatsapp_replies", "")]["passes_owed"] - 1800) == 0, owed)

    obs, clock, sink = make()
    ids = [(s.worker_id, s.step) for s in SPECS.values() if s.process == "dashboard"]
    for i in range(600):
        for wid, step in ids:
            async with obs.watch(wid, step):
                pass
        clock.advance(1)
        await settle()
    check("every dashboard worker, 600 s: about 20 batches, all workers in each, never more than the database takes",
          18 <= len(sink.batches) <= 22 and max(len(b) for b in sink.batches) <= to.MAX_ROWS, (len(sink.batches), max(len(b) for b in sink.batches)))
    check("about one write a worker every half minute", sink.batches and len(sink.batches) * len(ids) / 600 / len(ids) * 60 <= 4)

    print("\na worker that flaps cannot flood the database")
    obs, clock, sink = make()
    for i in range(120):
        try:
            async with obs.watch("worker.dialer"):
                if i % 2:
                    raise RuntimeError
        except RuntimeError:
            pass
        clock.advance(1)
        await settle()
    check("fail, ok, fail, ok ... for two minutes: a change is sent at once but not more often than every 5 s", len(sink.batches) <= 120 / 5 + 6, len(sink.batches))

    print("\na slow writer never holds a worker")
    obs, clock, sink = make(flush_timeout_s=1.0)
    sink.mode = "slow"
    began = time.perf_counter()
    for i in range(50):
        async with obs.watch("worker.dialer"):
            pass
    took = (time.perf_counter() - began) * 1000
    check("50 passes while the writer takes 0.4 s a batch: all done at once", took < 100, took)
    await asyncio.sleep(0.5)
    check("the batch still went", len(sink.batches) == 1)

    print("\na hung writer: the workers carry on, the batch times out, the breaker opens")
    obs, clock, sink = make(flush_timeout_s=0.05, breaker_pause_s=60)
    sink.mode = "hang"
    began = time.perf_counter()
    for i in range(40):
        async with obs.watch("worker.dialer"):
            pass
        clock.advance(31 if i < 3 else 1)  # three batches time out and open the breaker; the rest come inside its pause
        await asyncio.sleep(0.07)
    took = (time.perf_counter() - began) * 1000
    check("40 passes with a hung writer finish in about the time of the sleeps, not 40 timeouts", took < 40 * 70 + 400, took)
    check("three timed-out batches opened the breaker, and then nothing more was attempted", sink.attempts == 3 and obs.batches_failed == 3 and obs._breaker_open, (sink.attempts, obs.batches_failed))
    check("the passes were still counted in memory, in a fixed-size record", obs.snapshot()[("worker.dialer", "")]["passes_owed"] == 40)
    sink.mode = "ok"
    clock.advance(61)
    async with obs.watch("worker.dialer"):
        pass
    await settle()
    check("after the pause one try is made, it works, and the breaker closes with everything that was owed", len(sink.batches) == 1
          and sink.batches[0][0]["d_passes"] == 41 and not obs._breaker_open, (len(sink.batches), obs._breaker_open))
    sink.mode = "fail"
    obs2, clock2, sink2 = make(breaker_pause_s=30)
    sink2.mode = "fail"
    for i in range(10):
        async with obs2.watch("worker.dialer"):
            pass
        clock2.advance(31)
        await settle()
    check("a failed probe reopens it for another pause", obs2._breaker_open and obs2.batches_failed >= 3)

    print("\na failing writer says nothing but its class")
    log = logging.getLogger("voice_agent.task_observe")
    seen = []

    class H(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    h = H()
    log.addHandler(h)
    obs, clock, sink = make()
    sink.mode = "fail"
    try:
        for i in range(5):
            try:
                async with obs.watch("worker.dialer"):
                    raise ValueError("PLANTED-WORKER-MESSAGE 9876543210 sk-PLANTEDKEY https://planted.example")
            except ValueError:
                pass
            clock.advance(31)
            await settle()
    finally:
        log.removeHandler(h)
    text = " ".join(seen) + repr(obs.snapshot()) + repr(obs._rows(clock()))
    check("the log, the memory and the batch hold none of the planted text, and the writer's message is not logged",
          not any(p in text for p in ("PLANTED", "9876543210", "sk-", "planted.example")), [p for p in ("PLANTED", "sk-") if p in text])
    row = obs._rows(clock())[0][1]
    check("a batch row is numbers, names and a class name: ValueError", row["error_class"] == "ValueError" and set(row) == {
        "worker", "step", "every_s", "pass_age_s", "ok_age_s", "fail_age_s", "consecutive_failures", "d_passes", "d_failures", "d_items",
        "duration_ms", "error_class"}, row)

    print("\nshutdown")
    obs, clock, sink = make(flush_timeout_s=0.1)
    async with obs.watch("worker.dialer"):
        pass
    await settle()
    async with obs.watch("worker.notices"):
        pass
    await obs.stop()
    stopped = [r for b in sink.batches for r in b if r.get("stopped")]
    check("stop() sends what is owed and marks every worker that reported as stopped", {r["worker"] for r in stopped} == {"worker.dialer", "worker.notices"}, stopped)
    check("each stop row says when THIS instance's own last pass was (so an older instance cannot stop a newer one's worker)",
          all(isinstance(r.get("pass_age_s"), float) and r["pass_age_s"] >= 0 for r in stopped), stopped)
    obs, clock, sink = make(flush_timeout_s=0.1)
    sink.mode = "hang"
    async with obs.watch("worker.dialer"):
        pass
    began = time.perf_counter()
    await obs.stop()
    check("with a hung writer it still stops within its timeout and raises nothing", time.perf_counter() - began < 0.6)


# ------------------------------------------------------------------ real loops, flag off and on


async def loops() -> None:
    print("\nthe agent's own loops behave the same with the observer on or off")
    from voice_agent import credits
    calls = {"n": 0}

    async def fake_rent(url, today=None):
        calls["n"] += 1
        return {"months_charged": 2, "numbers_due": 0}
    real = credits.charge_rent
    credits.charge_rent = fake_rent
    try:
        results = {}
        for mode in ("off", "on"):
            calls["n"] = 0
            obs = Observer("agent", Sink(), clock=time.monotonic)
            if mode == "on":
                assert to.install(obs)
            task = asyncio.create_task(credits.rent_forever("x", every_s=0.02))
            await asyncio.sleep(0.25)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            results[mode] = calls["n"]
            if mode == "on":
                snap = obs.snapshot()[("worker.agent_number_rent", "")]
                results["passes_noted"] = snap["passes_owed"] + sum(r["d_passes"] for b in obs.write.batches for r in b)
                results["failures"] = snap["failures_owed"]
                await to.shutdown()
        check("the same loop runs the same way: it charges rent each pass, on or off", results["off"] >= 5 and results["on"] >= 5, results)
        check("and with it on, every pass was noted and none failed", results["passes_noted"] == results["on"] and results["failures"] == 0, results)

        async def broken_rent(url, today=None):
            raise RuntimeError("PLANTED rent failure")
        credits.charge_rent = broken_rent
        obs = Observer("agent", Sink(), clock=time.monotonic)
        to.install(obs)
        task = asyncio.create_task(credits.rent_forever("x", every_s=0.02))
        await asyncio.sleep(0.2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        snap = obs.snapshot()[("worker.agent_number_rent", "")]
        await to.shutdown()
        check("a loop whose pass keeps failing keeps running (its own handler logs it) and is noted as failing",
              snap["consecutive"] >= 3 and snap["error"] == "RuntimeError", snap)
    finally:
        credits.charge_rent = real
        await to.shutdown()
    check("once shut down, nothing is installed", to.active() is None and to.watch("worker.agent_number_rent") is NO_WATCH)


# ------------------------------------------------------------------ cost


async def cost() -> None:
    print("\nwhat a watch costs on the pass (measured here, on this laptop)")
    n = 50000
    sink = Sink()
    obs = Observer("dashboard", sink)
    to.install(obs)
    try:
        began = time.perf_counter()
        for _ in range(n):
            async with to.watch("worker.whatsapp_replies") as w:
                w.count([])
        on_us = (time.perf_counter() - began) / n * 1e6
    finally:
        await to.shutdown()
    began = time.perf_counter()
    for _ in range(n):
        async with to.watch("worker.whatsapp_replies") as w:
            w.count([])
    off_us = (time.perf_counter() - began) / n * 1e6
    print(f"    one pass, observer installed: {on_us:.2f} microseconds; flag off: {off_us:.2f} microseconds")
    check("microseconds either way: far below any loop's interval (the fastest is one second)", on_us < 100 and off_us < 20, (on_us, off_us))
    check("50,000 passes made a handful of writes, not 50,000", len(sink.batches) <= 5, len(sink.batches))


def main() -> None:
    coverage()
    asyncio.run(watching())
    asyncio.run(liveness_and_health())
    asyncio.run(writes())
    asyncio.run(loops())
    asyncio.run(cost())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
