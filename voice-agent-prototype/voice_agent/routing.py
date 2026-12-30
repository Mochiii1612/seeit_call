"""Who answers a call, by the number that was dialled (ROUTING=db, voice_agent/agent_db.py).

    router = Router(url, fallback=employee, fallback_prompt=pcm, settings=settings, clip=load_clip,
                    rates=(8000,), warm=load_goodbyes)
    picked = await router.pick("+918000000000")    # at the call's start
    picked.employee, picked.prompt, picked.nudge, picked.nudges, picked.route, picked.how

The dialled number's workspace and live employee version come from Postgres (number_route(),
then the version and its facts, as callvilo_agent under row-level security), and are made into
an EmployeeConfig (voice_agent/employee_db.py) with its recorded greeting, in its own voice, and
the nudges of that voice's clip set. All of that, and converting the clips to the line's rate
(`rates`; `warm` does the same for its goodbyes), happens in a worker thread when the version is
first looked up: nothing of it runs on the event loop, which every live call shares.

Whatever goes wrong, the call is CLOSED (picked.closed): the caller hears the closed line
(style.CLOSED: "Sorry, we can't take your call right now. Please call again later."), from a
recorded clip, and the call ends. Nobody else's employee ever answers a business's number
(17 Dec 2026: a paused number was answered by EMPLOYEE, the server's own solar employee):
  * the number's employee is paused (not live): its own voice says the closed line;
  * the number is not in Postgres, or has no live employee;
  * the version cannot be built, or its greeting has not been recorded (a call never waits
    for, or pays for, speech synthesis);
  * Postgres takes longer than TIMEOUT_S, is down, or refuses, and there is no last answer for
    the number (below).
Where the business's own voice cannot be had, EMPLOYEE's voice says the line (picked.employee is
then EMPLOYEE, used for nothing but its clips). EMPLOYEE answers calls only with routing off.
With credits on (CREDITS=1, `credits=True`), the same look-up sums the workspace's credit_ledger
(its balance is never stored): at or under zero, the employee still answers, in its own voice,
but only with the busy line (picked.no_credit; exotel_app.py), and the call ends. That answer
is cached for FAILED_CACHE_S only, so a top-up is heard within seconds; a workspace with credit
is cached for CACHE_S like any other, so a call that starts in that minute may take the balance
a little under zero. Postgres down: the last answer, or the closed line, and nothing is charged.
A number whose rent was unpaid at 6 PM on its rent date (phone_numbers.rent_stopped_at, set by the
dashboard: dashboard/rent_notices.py) gets the same busy line, and the same short cache.

Each answer is cached for CACHE_S, so a busy line asks Postgres about once a minute; a failure
is cached for FAILED_CACHE_S, so while Postgres is down calls do not each wait TIMEOUT_S.

Kept warm (keep_warm, started with the app): every active number (routed_numbers(), migrations/0026)
is looked up at start-up and every WARM_EVERY_S, with WARM_TIMEOUT_S to finish, so a call finds its
answer cached and never waits on a cold look-up. If a call's own look-up still fails, the last answer
Postgres gave for that number (up to LAST_GOOD_S old) is used before the call is closed. On 14 Dec 2026
the first call after a restart took longer than TIMEOUT_S to build its employee, and EMPLOYEE answered in
its own voice instead of the business's.

Told at once (listen, started with keep_warm): Postgres sends NOTIFY callvilo_routing with a number
whenever who answers it changes (migrations/0040: the number moved, added or removed, its employee
paused, resumed or published), and that number is looked up again there and then, so the very next
call hears the change. On 17 Dec 2026 a call 20 s after a number was moved still reached the old
employee. keep_warm's refresh stays, for a notice missed while the listening connection was down.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from voice_agent import agent_db, runtime_report, task_observe
from voice_agent.booking import Diary, read_call_hours, read_diary
from voice_agent.caller_memory import LOOKUP_TIMEOUT_S, Past, read_past
from voice_agent.call_records import Route, route_of
from voice_agent.employee import EmployeeConfig
from voice_agent.employee_db import fact_from_row, from_version
from voice_agent.resample import warm_at_rate

log = logging.getLogger(__name__)
TIMEOUT_S = 1.5
CACHE_S = 60.0
FAILED_CACHE_S = 15.0
WARM_EVERY_S = 45.0  # under CACHE_S: a warmed answer is refreshed before it runs out
WARM_TIMEOUT_S = 20.0  # a background look-up may take its time; no caller is waiting on it
SERVING_TRIES = 4  # a serving note refused because this process has not reported yet (RUNTIME_REPORT): tries
SERVING_RETRY_S = 2.0  # ...and how long between them
LAST_GOOD_S = 24 * 3600.0  # how old a last answer from Postgres may be, to stand in when it is slow
CLIP_RATE = 24000  # recorded clips (exotel_app.PROMPT_RATE)
CHANNEL = "callvilo_routing"  # migrations/0040: a number whose answer changed
LISTEN_CHECK_S = 60.0  # how often a quiet listening connection is checked, so a dead one is noticed
LISTEN_RETRY_S = 5.0  # after the listening connection fails, before connecting again


@dataclass(frozen=True)
class Picked:
    employee: EmployeeConfig  # closed: only its clips are used (the closed line, in its voice)
    prompt: bytes  # the greeting at 24 kHz, as the app's state["prompt"]; b"" when closed
    route: Route | None  # the dialled number's workspace, even when the call is closed
    how: str  # for the log: "database", or "closed: <why>"
    nudge: bytes = b""  # its English nudge at 24 kHz, in its voice's clip set; b"": the call keeps its own
    nudges: dict = field(default_factory=dict)  # language -> its nudge in that language, 24 kHz
    no_credit: bool = False  # CREDITS=1 and the workspace's balance is at or under zero: the busy line only
    rent_stopped: bool = False  # CREDITS=1 and the number's rent is unpaid (rent_stopped_at): the busy line too
    balance_paise: int | None = None  # what the look-up found, for the log; None with credits off
    diary: Diary | None = None  # BOOKING=1: the free times to offer (voice_agent/booking.py); None: ask as before
    diary_why: str = ""  # for the log: why there is no diary, with BOOKING=1
    call_hours: str = ""  # the team's calling hours, for a call back agreed with no diary (booking.call_hours_note)
    closed: bool = False  # nobody answers: the closed line, then the call ends (the module's note)

    @property
    def from_database(self) -> bool:
        return self.how == "database"


class Router:
    def __init__(self, url: str, *, fallback: EmployeeConfig, fallback_prompt: bytes, settings,
                 clip: Callable[[Path], bytes | None], timeout_s: float = TIMEOUT_S, cache_s: float = CACHE_S,
                 failed_cache_s: float = FAILED_CACHE_S, rates: tuple[int, ...] = (),
                 warm: Callable[[EmployeeConfig], None] | None = None, credits: bool = False,
                 booking: bool = False, serving: bool = False) -> None:
        self.url = url
        self.fallback = fallback  # EMPLOYEE: only its voice, for the closed line when the business's can't be had
        self.fallback_prompt = fallback_prompt  # kept for callers; no call is greeted by EMPLOYEE any more
        self.settings = settings
        self.clip = clip  # the greeting clip at a path, or None if it is not there; never synthesizes
        self.booking = booking  # BOOKING=1: read the workspace's calendar too (voice_agent/booking.py)
        self.timeout_s = timeout_s
        self.cache_s = cache_s
        self.failed_cache_s = failed_cache_s
        self.rates = rates  # the line rates its clips are converted to in advance
        self.warm = warm  # loads (and converts) an employee's goodbyes, in the same thread
        self.credits = credits  # CREDITS=1: look up the workspace's balance with its employee
        self._cache: dict[str, tuple[float, Picked]] = {}
        self._last_good: dict[str, tuple[float, Picked]] = {}  # number -> (when, its last answer from Postgres)
        self.lookups = 0  # trips to Postgres, for the tests
        # RUNTIME_REPORT=1: note which version of which employee this process serves (agent_serving, migrations/0080),
        # for the dashboard's Runtime tab. Fire and forget: no look-up and no call waits on it.
        self.serving = serving
        self._serving_noted: dict[tuple, float] = {}  # (employee, version) -> when it was last written
        self._serving_tasks: set[asyncio.Task] = set()
        self._serving_failing = False

    def _closed(self, why: str, route: Route | None = None, employee: EmployeeConfig | None = None) -> Picked:
        """The call is closed: the closed line in `employee`'s voice (EMPLOYEE's without one), then it ends."""
        return Picked(employee or self.fallback, b"", route, f"closed: {why}", closed=True)

    async def pick(self, dialled: str, *, refresh: bool = False, timeout_s: float | None = None,
                   quiet: bool = False) -> Picked:
        """Who answers `dialled`. `refresh`: ask Postgres even if cached (keep_warm); `quiet`: log only a
        change of answer."""
        number = agent_db.e164(dialled)
        now = time.monotonic()
        cached = self._cache.get(number)
        if cached and cached[0] > now and not refresh:
            return cached[1]
        try:
            picked = await asyncio.wait_for(self._look_up(number), timeout_s or self.timeout_s)
            # No credit or closed: kept briefly, so a top-up or a resumed employee is heard within seconds.
            keep = self.failed_cache_s if picked.no_credit or picked.closed else self.cache_s
        except Exception as exc:  # noqa: BLE001 - timeout, Postgres down: the last answer, else closed
            why = "timed out" if isinstance(exc, TimeoutError) else f"{type(exc).__name__}"
            last = self._last_good.get(number)
            if last and now - last[0] <= LAST_GOOD_S:
                log.warning("routing: %s: Postgres %s; its last answer (%.0f s old) is used: %s",
                            number, why, now - last[0], last[1].employee.id)
                self._cache[number] = (now + self.failed_cache_s, last[1])
                return last[1]
            picked, keep = self._closed(f"Postgres {why}"), self.failed_cache_s
        if picked.from_database:
            self._last_good[number] = (now, picked)
        before = cached[1] if cached else None
        if quiet and before is not None and (before.employee.id, before.how, before.no_credit) == (
                picked.employee.id, picked.how, picked.no_credit):
            pass  # a background refresh that changed nothing: not logged
        elif picked.closed:
            log.warning("routing: %s -> CLOSED (%s): the closed line in %s's voice, then the call ends",
                        number or "(no number)", picked.how.removeprefix("closed: "), picked.employee.id)
        elif not picked.from_database:
            log.warning("routing: %s -> %s answers (%s)", number or "(no number)", picked.employee.id, picked.how)
        elif picked.rent_stopped:
            log.warning("routing: %s -> %s, RENT UNPAID (the number is stopped): the busy line, then the call ends",
                        number, picked.employee.id)
        elif picked.no_credit:
            log.warning("routing: %s -> %s, NO CREDIT (balance %s paise): the busy line, then the call ends",
                        number, picked.employee.id, picked.balance_paise)
        else:
            log.info("routing: %s -> %s", number, picked.employee.id)
        self._cache[number] = (now + keep, picked)
        return picked

    async def numbers(self) -> list[str]:
        """Every active number of an active workspace (routed_numbers())."""
        conn = await agent_db.connect(self.url, WARM_TIMEOUT_S)
        try:
            rows = await (await conn.execute("SELECT n FROM routed_numbers() AS n")).fetchall()
            await conn.commit()
        finally:
            await conn.close()
        return [row["n"] for row in rows]

    async def keep_warm(self, every_s: float = WARM_EVERY_S) -> None:
        """Forever: looks every active number up again, so calls find their answer cached. A failure
        is logged once until it clears; calls then look up as before."""
        failing = False
        while True:
            try:
                async with task_observe.watch("worker.agent_routing", "warm") as w:  # TASK_OBSERVE: notes the pass, changes nothing
                    numbers = await asyncio.wait_for(self.numbers(), WARM_TIMEOUT_S)
                    for number in numbers:
                        await self.pick(number, refresh=True, timeout_s=WARM_TIMEOUT_S, quiet=True)
                    w.add(len(numbers))
                if failing:
                    log.info("routing: keeping %d number(s) warm again", len(numbers))
                failing = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Postgres down: try again next time
                if not failing:
                    log.warning("routing: could not keep the numbers warm (%s); calls look up as before",
                                type(exc).__name__)
                failing = True
            await asyncio.sleep(every_s)

    async def changed(self, number: str) -> None:
        """Postgres said who answers `number` changed: look it up again now (logged as any change)."""
        number = agent_db.e164(number)
        if not number:
            return
        try:
            await self.pick(number, refresh=True, timeout_s=WARM_TIMEOUT_S, quiet=True)
        except Exception as exc:  # noqa: BLE001 - pick handles Postgres; anything else: keep_warm catches up
            log.warning("routing: %s changed, but looking it up again failed (%s)", number, type(exc).__name__)

    async def listen(self, *, check_s: float = LISTEN_CHECK_S, retry_s: float = LISTEN_RETRY_S) -> None:
        """Forever: LISTENs on CHANNEL and looks each number it names up again at once (the module's
        note). A lost connection is logged once until it is back; keep_warm covers the gap."""
        failing, tasks = False, set()
        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(self.url, connect_timeout=5, autocommit=True)
                try:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    log.info("routing: %s: a change to who answers a number is heard by the next call",
                             "listening again" if failing else "listening for changes")
                    failing = False
                    while True:
                        async for note in conn.notifies(timeout=check_s):
                            task = asyncio.create_task(self.changed(note.payload), name="routing change")
                            tasks.add(task)
                            task.add_done_callback(tasks.discard)
                        await conn.execute("SELECT 1")  # quiet a while: is the connection still there?
                finally:
                    await conn.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Postgres down or restarted: connect again
                if not failing:
                    log.warning("routing: stopped hearing changes (%s); numbers are still refreshed every %.0f s",
                                type(exc).__name__, WARM_EVERY_S)
                failing = True
            await asyncio.sleep(retry_s)

    async def _look_up(self, number: str) -> Picked:
        if not number:
            return self._closed("no dialled number")
        self.lookups += 1
        conn = await agent_db.connect(self.url, self.timeout_s)
        try:
            route = await route_of(conn, number)
            if route is None:
                return self._closed("number not in Postgres")
            if route.employee_id is None or route.version_id is None:
                return self._closed("no live employee on the number", route)
            async with conn.transaction():
                await agent_db.enter_workspace(conn, route.workspace_id)
                employee = await (await conn.execute(
                    "SELECT status FROM employees WHERE id = %s", (route.employee_id,))).fetchone()
                version = await (await conn.execute(
                    "SELECT id, n, settings, system_prompt, fact_ids, greeting_clip, loaded_at FROM employee_versions "
                    "WHERE id = %s", (route.version_id,))).fetchone()
                facts = await (await conn.execute(
                    "SELECT f.* FROM unnest(%s::uuid[]) WITH ORDINALITY AS v(id, n) JOIN facts f ON f.id = v.id "
                    "WHERE f.enabled ORDER BY v.n", (version["fact_ids"] if version else [],))).fetchall()
                balance, rent_stopped = None, False
                if self.credits:
                    balance = (await (await conn.execute(
                        "SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %s",
                        (route.workspace_id,))).fetchone())["paise"]
                    # Phase 8b: rent unpaid at 6 PM on its rent date (dashboard/rent_notices.py).
                    stop = await (await conn.execute(
                        "SELECT rent_stopped_at IS NOT NULL AS stopped FROM phone_numbers WHERE id = %s",
                        (route.phone_number_id,))).fetchone()
                    rent_stopped = bool(stop and stop["stopped"])
                diary, diary_why, call_hours = None, "", ""
                if employee is not None and employee["status"] == "live":
                    try:
                        call_hours = await read_call_hours(conn, route.workspace_id)
                    except psycopg.Error as exc:
                        log.warning("routing: calling hours unreadable (%s); a call back time is agreed as before",
                                    type(exc).__name__)
                if self.booking and employee is not None and employee["status"] == "live":
                    try:
                        diary, diary_why = await read_diary(conn, route.workspace_id, route.employee_id,
                                                            datetime.now(timezone.utc))
                    except psycopg.Error as exc:
                        diary_why = f"calendar unreadable ({type(exc).__name__})"
        finally:
            await conn.close()
        if employee is None or version is None:
            return self._closed("no live employee on the number", route)
        picked = await asyncio.to_thread(self._build, version, facts, route)
        if employee["status"] != "live":  # paused: its own voice says the closed line, if it can be had
            return self._closed(f"employee {employee['status']}", route,
                                picked.employee if picked.from_database else None)
        if balance is not None and picked.from_database:
            picked = replace(picked, balance_paise=int(balance), no_credit=balance <= 0 or rent_stopped,
                             rent_stopped=rent_stopped)
        if self.booking and picked.from_database:
            picked = replace(picked, diary=diary, diary_why=diary_why)
        if picked.from_database:
            picked = replace(picked, call_hours=call_hours)
            if version["loaded_at"] is None:
                await self._stamp(route.workspace_id, version["id"])
            self._note_serving(route.workspace_id, route.employee_id, version["id"])
        return picked

    def _note_serving(self, workspace_id, employee_id, version_id) -> None:
        """This process now serves `version_id` of `employee_id` (it has just been looked up, and the employee is
        live): written to agent_serving in a task of its own, at most every SERVING_CONFIRM_S for the same version
        (a new version is written at once). Never awaited by the look-up; a failure is logged and tried again at
        the next look-up."""
        if not self.serving:
            return
        key = (employee_id, version_id)
        now = time.monotonic()
        if now - self._serving_noted.get(key, float("-inf")) < runtime_report.SERVING_CONFIRM_S:
            return
        self._serving_noted[key] = now  # claimed now, so look-ups at the same moment write once
        task = asyncio.create_task(self._write_serving(workspace_id, employee_id, version_id, key),
                                   name="runtime serving")
        self._serving_tasks.add(task)
        task.add_done_callback(self._serving_tasks.discard)

    async def _write_serving(self, workspace_id, employee_id, version_id, key) -> None:
        try:
            for attempt in range(SERVING_TRIES):
                try:
                    conn = await agent_db.connect(self.url, self.timeout_s)
                    try:
                        async with conn.transaction():
                            await agent_db.enter_workspace(conn, workspace_id)
                            await conn.execute(
                                "INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id)"
                                " VALUES (%s, %s, %s, %s)"
                                " ON CONFLICT (instance_id, employee_id) DO UPDATE SET version_id = EXCLUDED.version_id,"
                                " loaded_at = CASE WHEN agent_serving.version_id <> EXCLUDED.version_id THEN now()"
                                " ELSE agent_serving.loaded_at END, confirmed_at = now()",
                                (workspace_id, employee_id, runtime_report.INSTANCE_ID, version_id))
                    finally:
                        await conn.close()
                    break
                except psycopg.errors.ForeignKeyViolation:
                    # This process has not reported itself yet (agent_instances): its first report is moments away
                    # (the router's first look-up runs at start-up, before it). Try again shortly, a few times.
                    if attempt == SERVING_TRIES - 1:
                        raise
                    await asyncio.sleep(SERVING_RETRY_S)
        except asyncio.CancelledError:
            raise
        except psycopg.errors.ForeignKeyViolation:
            self._serving_noted.pop(key, None)  # still not reported: the next look-up tries again
            log.debug("routing: serving note waits for the first runtime report")
        except Exception as exc:  # noqa: BLE001 - Postgres slow or down: a note lost, never a call
            self._serving_noted.pop(key, None)
            if not self._serving_failing:
                log.warning("routing: could not note the version served (%s); the next look-up tries again",
                            type(exc).__name__)
            self._serving_failing = True
        else:
            self._serving_failing = False

    async def _stamp(self, workspace_id, version_id) -> None:
        """When this version was first loaded for calls (employee_versions.loaded_at, migrations/0075): the
        dashboard's Instructions tab says a version is in calls only from then. A failure costs the stamp,
        never the call."""
        try:
            conn = await agent_db.connect(self.url, self.timeout_s)
            try:
                async with conn.transaction():
                    await agent_db.enter_workspace(conn, workspace_id)
                    await conn.execute("UPDATE employee_versions SET loaded_at = now() WHERE id = %s"
                                       " AND loaded_at IS NULL", (version_id,))
            finally:
                await conn.close()
        except Exception as exc:  # noqa: BLE001 - Postgres slow or down: the next load tries again
            log.warning("routing: could not note that version %s is loaded (%s)", version_id, type(exc).__name__)

    async def past(self, route: Route, caller: str) -> Past | None:
        """What the workspace knows of `caller` from earlier calls (voice_agent/caller_memory.py):
        read for each call, never cached, since the cache above is per dialled number. None if
        they have not called before; raises if Postgres fails or is slow (the caller logs it)."""
        number = agent_db.e164(caller)
        if not number:
            return None

        async def look() -> Past | None:
            conn = await agent_db.connect(self.url, LOOKUP_TIMEOUT_S)
            try:
                async with conn.transaction():
                    await agent_db.enter_workspace(conn, route.workspace_id)
                    return await read_past(conn, route.workspace_id, number, datetime.now(timezone.utc))
            finally:
                await conn.close()

        return await asyncio.wait_for(look(), LOOKUP_TIMEOUT_S)

    def _build(self, version: dict, facts: list[dict], route: Route) -> Picked:
        """The version as the call's employee, with its clips loaded and converted: blocking
        (disk, CPU), so in a worker thread."""
        try:
            config = from_version(self.settings, version, [fact_from_row(f) for f in facts],
                                  label=f"db:{str(route.employee_id)[:8]}:v{version['n']}")
        except ValueError as exc:
            return self._closed(f"version unusable ({exc})", route)
        prompt = self.clip(config.greeting_clip) if config.greeting_path else None
        if not prompt:
            return self._closed("its greeting is not recorded", route)
        nudge = self.clip(config.nudge_clip) or b""
        nudges = {code: pcm for code in config.languages if code != "en"
                  if (pcm := self.clip(config.nudge_clip_for(code)))}
        for pcm in (prompt, nudge, *nudges.values()):
            for rate in self.rates:
                if pcm:
                    warm_at_rate(pcm, CLIP_RATE, rate)
        if self.warm is not None:
            self.warm(config)
        return Picked(config, prompt, route, "database", nudge, nudges)
