"""The phone agent's runtime report (Phase 1 of the runtime and tools work; voice_agent/runtime_report.py,
migrations/0080, voice_agent/routing.py's serving note). Covered:

- the report is built from named parts, its flag states are what the agent's own functions answer, and a key,
  an address or anything else off the allow-list is refused (before sending, and again by the database);
- the database takes no unrestricted payload: unknown names, arrays, long or secret-looking strings, too much
  depth or size, a bad host or time; a runaway caller writes at most every 10 s;
- nobody but the two functions reaches agent_instances (the agent and the dashboard roles are refused the table);
- one row per process, refreshed by upsert; two agents are two rows; a clean stop is marked; a report clears it;
  old instances go, with their serving rows;
- a Postgres that is down, or accepts and never answers, costs the reporter a few seconds and the event loop
  nothing (a loop-lag probe runs through it); the failure is logged once, then recovery;
- the serving note: written once per version, refreshed, a new version at once, tied by the database to that
  employee's own versions in that workspace and to a real instance; never awaited by a look-up;
- what the dashboard role may read: only instances serving the employee asked about, in its own workspace.

Needs the laptop's Postgres (dev/compose.yaml). No network, no API key, no paid request.

    python test_runtime_report.py
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

from call_fakes import LOG  # noqa: F401  (sets fake keys first)

import psycopg  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import agent_db, runtime_report  # noqa: E402
from voice_agent.agent_db import AgentDbSettings  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

NUMBER = "+918000000000"
NUMBER_B = "+918000000077"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"  [{detail}]"))
    failures += 0 if ok else 1


def raises(fn, *kinds) -> bool:
    try:
        fn()
    except kinds or Exception:
        return True
    return False


def sample() -> dict:
    return exotel_app.runtime_config(load_settings(), AgentDbSettings())


# ------------------------------------------------------------------ the report itself

def report_tests() -> None:
    print("the report: named parts, the agent's own answers")
    cfg = sample()
    runtime_report.check_config(cfg)
    check("a real report passes its own check, under the 8 KB the database takes",
          len(json.dumps(cfg).encode()) < runtime_report.MAX_BYTES, len(json.dumps(cfg)))
    check("it names exactly the allowed parts", set(cfg) <= set(runtime_report.TOP_KEYS) and "llm" in cfg and "flags" in cfg)
    check("every flag it names is on the allow-list, and each is a plain true or false",
          set(cfg["flags"]) <= set(runtime_report.FLAG_NAMES) and all(isinstance(v, bool) for v in cfg["flags"].values()))
    saved = {k: os.environ.get(k) for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_TEMPERATURE", "GOAL_CHECKLIST", "NO_REPEATS",
                                            "CALLER_MEMORY", "STT_SILENCE_MS", "MAX_CALL_MINUTES", "REPEAT_ANSWERS")}
    try:
        os.environ.update(LLM_PROVIDER="sarvam", LLM_MODEL="", LLM_TEMPERATURE="0", GOAL_CHECKLIST="off",
                          NO_REPEATS="off", CALLER_MEMORY="off", STT_SILENCE_MS="400", MAX_CALL_MINUTES="0",
                          REPEAT_ANSWERS="off")
        got = sample()
        check("Sarvam with no model set: its default model, and temperature 0 is 0 (not the default)",
              got["llm"]["provider"] == "sarvam" and got["llm"]["model"] == "qwen38-27b" and got["llm"]["temperature"] == 0,
              got["llm"])
        check("the post-call request and the goals check use that same client's model, at temperature 0",
              got["post_call"]["model"] == got["llm"]["model"] and got["goals"]["model"] == got["llm"]["model"]
              and got["post_call"]["temperature"] == 0.0)
        check("flags follow the functions the agent asks: goal checklist, no-repeats, caller memory, repeat answers off",
              not got["flags"]["goal_checklist"] and not got["flags"]["no_repeats"] and not got["flags"]["caller_memory"]
              and not got["flags"]["repeat_answers"] and not got["goals"]["enabled"], got["flags"])
        check("silence 400 ms and no call-length limit (0), as the agent reads them",
              got["stt"]["silence_ms"] == 400 and got["calls"]["max_minutes"] == 0, (got["stt"], got["calls"]))
        os.environ.update(LLM_PROVIDER="groq", LLM_MODEL="qwen/qwen3.8-27b", LLM_TEMPERATURE="", MAX_CALL_MINUTES="7")
        again = sample()
        check("Groq with a model set: that model, Groq's default temperature, its reasoning setting, 7 minutes",
              again["llm"] == {"provider": "groq", "model": "qwen/qwen3.8-27b", "temperature": 0.7, "max_tokens": 300,
                              "reasoning": "none"} and again["calls"]["max_minutes"] == 7, again["llm"])
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print("\nthe report: nothing else, and no secret")
    marks = {"SARVAM_API_KEY": "SARVAMMARK123", "GROQ_API_KEY": "GROQMARK123", "CARTESIA_API_KEY": "CARTESIAMARK123",
             "TAVILY_API_KEY": "tvly-TAVILYMARK123"}
    saved = {k: os.environ.get(k) for k in marks}
    try:
        os.environ.update(marks)
        text = json.dumps(sample())
        check("no key reaches the report (each is set to a marker, none is in it)", not any(m in text for m in marks.values()))
        check("search says only that it is configured", json.loads(text)["search"]["configured"] is True)
    finally:
        for k, v in saved.items():
            os.environ[k] = v if v is not None else ""
    base = dict(llm={}, post_call={}, goals={}, stt={}, tts={}, telephony={}, search={}, calls={}, flags={}, db={})
    check("a flag off the allow-list is refused", raises(lambda: runtime_report.allowed_config(
        **{**base, "flags": {"api_key": True}}), runtime_report.UnsafeReport))
    refused = {
        "an unknown top-level name": {"v": 1, "environ": {}},
        "an array": {"v": 1, "llm": {"x": [1]}},
        "a long string": {"v": 1, "llm": {"model": "m" * 121}},
        "a URL": {"v": 1, "llm": {"model": "https://example.com/x"}},
        "an Authorization word": {"v": 1, "llm": {"model": "Bearer abc"}},
        "a key-looking value": {"v": 1, "llm": {"model": "sk-abcdef123"}},
        "a connection string": {"v": 1, "llm": {"model": "postgres host"}},
        "a name with capitals": {"v": 1, "llm": {"Model": "x"}},
        "too deep": {"v": 1, "llm": {"a": {"b": {"c": 1}}}},
        "an address": {"v": 1, "llm": {"model": "someone@example.com"}},
        "a huge number": {"v": 1, "llm": {"n": 10 ** 12}},
        "something that is not JSON": {"v": 1, "llm": {"x": object()}},
    }
    for what, bad in refused.items():
        check(f"refused before sending: {what}", raises(lambda b=bad: runtime_report.check_config(b), runtime_report.UnsafeReport))
    big = {"v": 1, "llm": {f"k{i}": "x" * 100 for i in range(120)}}
    check("refused before sending: over 8 KB", raises(lambda: runtime_report.check_config(big), runtime_report.UnsafeReport))
    check("the same short, plain values are accepted", not raises(lambda: runtime_report.check_config(
        {"v": 1, "llm": {"model": "openai/gpt-oss-120b", "temperature": 0.3, "on": True, "none": None}})))

    print("\nswitches")
    check("RUNTIME_REPORT is off unless 1/on", not runtime_report.runtime_report_on({}) and not runtime_report.runtime_report_on(
        {"RUNTIME_REPORT": "0"}) and runtime_report.runtime_report_on({"RUNTIME_REPORT": "1"})
        and runtime_report.runtime_report_on({"RUNTIME_REPORT": "On"}))
    check("the interval is 60 s, kept within 30-600", runtime_report.report_every_s({}) == 60
          and runtime_report.report_every_s({"RUNTIME_REPORT_EVERY_S": "1"}) == 30
          and runtime_report.report_every_s({"RUNTIME_REPORT_EVERY_S": "99999"}) == 600
          and runtime_report.report_every_s({"RUNTIME_REPORT_EVERY_S": "abc"}) == 60)
    check("the freshness threshold is 180 s, configurable within 90-900",
          runtime_report.fresh_s({}) == 180 and runtime_report.fresh_s({"RUNTIME_FRESH_S": "5"}) == 90
          and runtime_report.fresh_s({"RUNTIME_FRESH_S": "300"}) == 300 and runtime_report.fresh_s({"RUNTIME_FRESH_S": "x"}) == 180)
    with tempfile.TemporaryDirectory() as tmp:
        check("no BUILD file: the build is empty", runtime_report.build_id(Path(tmp)) == "")
        (Path(tmp) / "BUILD").write_text("d2f5529-dirty\n")
        check("a BUILD file's revision is the build", runtime_report.build_id(Path(tmp)) == "d2f5529-dirty")
        (Path(tmp) / "BUILD").write_text("rm -rf / ; whoami\n")
        check("a BUILD file holding anything but a short word is ignored", runtime_report.build_id(Path(tmp)) == "")


# ------------------------------------------------------------------ the database

def beat_sql(conn, instance, cfg, *, host="agent-1", pid=1234, build="abc123", started=None):
    """The agent's one call, made by hand."""
    from datetime import datetime, timezone
    return conn.execute("SELECT runtime_heartbeat(%s::uuid, %s, %s::integer, %s, %s::timestamptz, %s::jsonb)",
                        (instance, host, pid, build, started or datetime.now(timezone.utc), json.dumps(cfg)))


def database_tests(urls) -> None:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    cfg = sample()
    a = uuid.uuid4()
    print("\nthe database: what it takes")
    with psycopg.connect(urls.agent, autocommit=True) as conn:
        beat_sql(conn, a, cfg, started=now)
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        row = admin.execute("SELECT beats, host, pid, build, stopped_at IS NULL, config -> 'llm' ->> 'provider' "
                            "FROM agent_instances WHERE instance_id = %s", (a,)).fetchone()
        check("a first report makes the row", row is not None and row[0] == 1 and row[1] == "agent-1" and row[3] == "abc123"
              and row[4] and row[5] == cfg["llm"]["provider"], row)
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            beat_sql(conn, a, cfg, started=now)
        check("a second within 10 s changes nothing (a runaway caller writes at most every 10 s)",
              admin.execute("SELECT beats FROM agent_instances WHERE instance_id = %s", (a,)).fetchone()[0] == 1)
        admin.execute("UPDATE agent_instances SET last_seen = now() - interval '1 minute' WHERE instance_id = %s", (a,))
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            beat_sql(conn, a, {**cfg, "llm": {**cfg["llm"], "model": "changed-model"}}, started=now)
        row = admin.execute("SELECT beats, config -> 'llm' ->> 'model', (SELECT count(*) FROM agent_instances), "
                            "last_seen > now() - interval '5 seconds' FROM agent_instances WHERE instance_id = %s", (a,)).fetchone()
        check("a later report updates the SAME row (no new row), its beats and its configuration, by the database's clock",
              row[0] == 2 and row[1] == "changed-model" and row[2] == 1 and row[3], row)

        print("\nthe database: what it refuses")
        def refused(label, config=None, **kw):
            args = dict(instance=uuid.uuid4(), cfg=config if config is not None else cfg, started=now)
            args.update(kw)
            try:
                with psycopg.connect(urls.agent, autocommit=True) as conn:
                    beat_sql(conn, args.pop("instance"), args.pop("cfg"), **args)
            except psycopg.Error as exc:
                check(f"refused: {label}", True)
                return
            check(f"refused: {label}", False, "it was stored")

        refused("an unknown top-level name", {**cfg, "environ": {"PATH": "x"}})
        refused("an array", {**cfg, "llm": {**cfg["llm"], "list": [1, 2]}})
        refused("a string over 120 characters", {**cfg, "llm": {**cfg["llm"], "model": "m" * 121}})
        refused("a URL", {**cfg, "llm": {**cfg["llm"], "model": "https://x.example/y"}})
        refused("a key-looking value", {**cfg, "llm": {**cfg["llm"], "model": "sk-abcdef0123"}})
        refused("a token word", {**cfg, "llm": {**cfg["llm"], "model": "my token here"}})
        refused("a connection string", {**cfg, "llm": {**cfg["llm"], "model": "postgres db"}})
        refused("a name with capitals", {**cfg, "llm": {"Model": "x"}})
        refused("a name with a dash", {**cfg, "llm": {"a-b": "x"}})
        refused("too deep", {**cfg, "llm": {"a": {"b": {"c": 1}}}})
        refused("a huge number", {**cfg, "llm": {"n": 10 ** 12}})
        refused("over 8 KB", {**cfg, "llm": {f"k{i}": "x" * 100 for i in range(120)}})
        refused("a configuration that is not an object", [1, 2, 3])
        refused("a host with a space", host="bad host")
        refused("a pid that is not one", pid=0)
        refused("a build with a space", build="a b")
        refused("a start time in the future", started=datetime(2099, 1, 1, tzinfo=timezone.utc))
        refused("a start time years ago", started=datetime(2001, 1, 1, tzinfo=timezone.utc))
        check("and none of those left a row", admin.execute("SELECT count(*) FROM agent_instances").fetchone()[0] == 1)

        print("\nthe database: who can reach what")
        def denied(label, url, sql, *args):
            try:
                with psycopg.connect(url, autocommit=True) as conn:
                    conn.execute(sql, args).fetchall()
            except psycopg.errors.InsufficientPrivilege:
                check(label, True)
                return
            except psycopg.Error as exc:
                check(label, False, type(exc).__name__)
                return
            check(label, False, "it was allowed")

        denied("the agent role cannot read agent_instances", urls.agent, "SELECT * FROM agent_instances")
        denied("nor change it", urls.agent, "UPDATE agent_instances SET stopped_at = now() RETURNING 1")
        denied("nor delete from it", urls.agent, "DELETE FROM agent_instances RETURNING 1")
        denied("the dashboard role cannot read it either (not even its columns)", urls.dashboard, "SELECT config FROM agent_instances")
        denied("nor host or pid", urls.dashboard, "SELECT host, pid FROM agent_instances")
        denied("the dashboard role cannot send a report", urls.dashboard,
               "SELECT runtime_heartbeat(%s::uuid, 'h', 1, 'b', now(), '{}'::jsonb)", uuid.uuid4())
        denied("the agent role cannot call the dashboard's reads", urls.agent, "SELECT * FROM runtime_platform(180)")
        denied("nor runtime_instances", urls.agent, "SELECT * FROM runtime_instances(%s::uuid)", uuid.uuid4())

        print("\nthe database: instances, stops, old rows")
        b = uuid.uuid4()
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            beat_sql(conn, b, cfg, host="agent-2", pid=999, started=now)
        check("a second agent is a second row", admin.execute("SELECT count(*) FROM agent_instances").fetchone()[0] == 2)
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            conn.execute("SELECT runtime_stopped(%s::uuid)", (b,))
        check("a clean stop is marked", admin.execute("SELECT stopped_at IS NOT NULL FROM agent_instances "
                                                      "WHERE instance_id = %s", (b,)).fetchone()[0])
        admin.execute("UPDATE agent_instances SET last_seen = now() - interval '1 minute' WHERE instance_id = %s", (b,))
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            beat_sql(conn, b, cfg, host="agent-2", pid=999, started=now)
        check("a report after a stop clears it (the process came back, or the stop was early)",
              admin.execute("SELECT stopped_at IS NULL FROM agent_instances WHERE instance_id = %s", (b,)).fetchone()[0])
        old = uuid.uuid4()
        admin.execute("INSERT INTO agent_instances (instance_id, started_at, last_seen) VALUES (%s, now() - interval '9 days',"
                      " now() - interval '8 days')", (old,))
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            beat_sql(conn, uuid.uuid4(), cfg, started=now)
        check("an instance silent for 7 days is removed by the next report",
              admin.execute("SELECT count(*) FROM agent_instances WHERE instance_id = %s", (old,)).fetchone()[0] == 0)
        admin.execute("DELETE FROM agent_instances")


# ------------------------------------------------------------------ the reporter

async def reporter_tests(urls) -> None:
    cfg = sample()
    print("\nthe reporter: reports, repeats, restarts, stops")
    r1 = runtime_report.Reporter(urls.agent, lambda: cfg, every_s=30, build="b1")
    await r1.beat()
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        row = admin.execute("SELECT instance_id, build, pid FROM agent_instances").fetchall()
        check("one beat: one row, this instance, its build and pid", len(row) == 1 and row[0][0] == r1.instance_id
              and row[0][1] == "b1" and row[0][2] == os.getpid(), row)
        r2 = runtime_report.Reporter(urls.agent, lambda: cfg, every_s=30, instance_id=uuid.uuid4(), build="b2")
        await r2.beat()
        check("a second agent process (another instance id) is another row", admin.execute(
            "SELECT count(*) FROM agent_instances").fetchone()[0] == 2)
        await r1.stop()
        stopped = {i: s for i, s in admin.execute("SELECT instance_id, stopped_at IS NOT NULL FROM agent_instances").fetchall()}
        check("stop marks only this instance stopped", stopped[r1.instance_id] and not stopped[r2.instance_id], stopped)
        restarted = runtime_report.Reporter(urls.agent, lambda: cfg, every_s=30, instance_id=uuid.uuid4())
        await restarted.beat()
        check("a restart is a new row; the old one stays, stopped", admin.execute(
            "SELECT count(*) FROM agent_instances").fetchone()[0] == 3)
        admin.execute("DELETE FROM agent_instances")

    print("\nthe reporter: the loop, and failures")
    loop_log: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record):
            loop_log.append(f"{record.levelname} {record.getMessage()}")

    handler = Catch()
    logging.getLogger("voice_agent.runtime_report").addHandler(handler)
    logging.getLogger("voice_agent.runtime_report").setLevel(logging.INFO)
    down = runtime_report.Reporter(f"postgresql://callvilo_agent@127.0.0.1:{free_port()}/none", lambda: cfg, every_s=0.05,
                                   beat_timeout_s=1.0, connect_timeout_s=1.0)
    down.start()
    await asyncio.sleep(1.3)
    check("Postgres down: the task keeps trying and counts the failures, nothing is raised",
          down.failures >= 2 and down.beats == 0 and not down._task.done(), (down.failures, down.beats))
    warnings = [m for m in loop_log if m.startswith("WARNING")]
    check("the failure is logged once, not every attempt", len(warnings) == 1, loop_log)
    down.url = urls.agent  # Postgres is back
    await asyncio.sleep(0.4)
    check("when it is back the report goes through, and the recovery is logged",
          down.beats >= 1 and down.failures == 0 and any("reporting again" in m for m in loop_log), loop_log)
    await down.stop()

    hang = await asyncio.start_server(lambda rd, wr: asyncio.sleep(3600), "127.0.0.1", 0)
    port = hang.sockets[0].getsockname()[1]
    slow = runtime_report.Reporter(f"postgresql://callvilo_agent@127.0.0.1:{port}/none", lambda: cfg, every_s=0.05,
                                   beat_timeout_s=0.5, connect_timeout_s=1.0)
    lag = {"max": 0.0}

    async def probe():  # how late the event loop wakes: what a call would feel
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lag["max"] = max(lag["max"], time.perf_counter() - t - 0.01)

    watcher = asyncio.create_task(probe())
    slow.start()
    await asyncio.sleep(2.0)
    watcher.cancel()
    check("a Postgres that accepts and never answers: each report is cut off at its limit and the task goes on",
          slow.failures >= 2 and not slow._task.done(), slow.failures)
    check(f"and the event loop never waited on it (worst wake-up delay {lag['max'] * 1000:.1f} ms)", lag["max"] < 0.05, lag)
    t0 = time.perf_counter()
    await slow.stop()
    check(f"stopping while Postgres hangs takes at most a couple of seconds ({time.perf_counter() - t0:.2f} s)",
          time.perf_counter() - t0 < 3.0)
    hang.close()

    class Boom(Exception):
        pass

    def broken():
        raise Boom("config failed")

    fails = runtime_report.Reporter(urls.agent, broken, every_s=0.05)
    fails.start()
    await asyncio.sleep(1.0)
    check("a report that cannot even be built is a logged failure, not a crash", fails.failures >= 2 and not fails._task.done())
    await fails.stop()
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM agent_instances")  # the rows the earlier reporters made
    unsafe = runtime_report.Reporter(urls.agent, lambda: {"v": 1, "llm": {"model": "https://x.y/z"}}, every_s=0.05)
    unsafe.start()
    await asyncio.sleep(1.0)
    with psycopg.connect(urls.admin) as admin:
        check("an unsafe report is never sent (the check fails before any connection)",
              unsafe.failures >= 1 and admin.execute("SELECT count(*) FROM agent_instances").fetchone()[0] == 0)
    await unsafe.stop()
    logging.getLogger("voice_agent.runtime_report").removeHandler(handler)


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------------ the serving note

async def serving_tests(urls, ids_a, ids_b, settings, trana) -> None:
    cfg = sample()
    print("\nthe serving note: written by the router, once, refreshed, a new version at once")
    reporter = runtime_report.Reporter(urls.agent, lambda: cfg, every_s=30)
    await reporter.beat()  # this process exists in agent_instances

    def router(**kw):
        return Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings,
                      clip=exotel_app.recorded_clip, serving=True, **kw)

    def rows():
        with psycopg.connect(urls.admin) as admin:
            return admin.execute("SELECT employee_id, version_id, loaded_at, confirmed_at, instance_id FROM agent_serving "
                                 "WHERE workspace_id = %s", (ids_a["workspace_id"],)).fetchall()

    off = Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings, clip=exotel_app.recorded_clip)
    await off.pick(NUMBER)
    await asyncio.sleep(0.3)
    check("with RUNTIME_REPORT off the router writes no serving note", rows() == [] and not off._serving_tasks)

    r = router()
    picked = await r.pick(NUMBER)
    await asyncio.gather(*list(r._serving_tasks))
    got = rows()
    check("a look-up of a live employee notes this instance serves its live version", len(got) == 1
          and got[0][0] == ids_a["employee_id"] and got[0][1] == ids_a["version_id"]
          and got[0][4] == runtime_report.INSTANCE_ID and picked.from_database, got)
    first_loaded, first_confirmed = got[0][2], got[0][3]
    await r.pick(NUMBER, refresh=True)
    await asyncio.gather(*list(r._serving_tasks))
    check("looked up again within 300 s: not written again (the note is deduplicated)", rows()[0][3] == first_confirmed)
    r._serving_noted.clear()
    await r.pick(NUMBER, refresh=True)
    await asyncio.gather(*list(r._serving_tasks))
    again = rows()[0]
    check("after the confirm interval: confirmed_at moves, loaded_at (when it began serving) does not",
          again[3] > first_confirmed and again[2] == first_loaded, again)

    with psycopg.connect(urls.admin, autocommit=True) as admin:
        v2 = admin.execute("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids,"
                           " greeting_clip) SELECT workspace_id, employee_id, n + 1, settings, system_prompt, fact_ids,"
                           " greeting_clip FROM employee_versions WHERE id = %s RETURNING id", (ids_a["version_id"],)).fetchone()[0]
        admin.execute("UPDATE employees SET live_version_id = %s WHERE id = %s", (v2, ids_a["employee_id"]))
    await r.pick(NUMBER, refresh=True)
    await asyncio.gather(*list(r._serving_tasks))
    after = rows()[0]
    check("a new published version is noted at once, and loaded_at restarts for it", after[1] == v2 and after[2] > first_loaded, after)

    print("\nthe serving note: never in a look-up's way, never fatal")
    slow = router()

    async def slow_write(*a, **k):
        await asyncio.sleep(5)

    slow._write_serving = slow_write
    t0 = time.perf_counter()
    await slow.pick(NUMBER, refresh=True)
    took = time.perf_counter() - t0
    check(f"a serving write that takes 5 s does not delay the look-up ({took * 1000:.0f} ms)", took < 1.0, took)
    for t in list(slow._serving_tasks):
        t.cancel()
    broken = Router(f"postgresql://callvilo_agent@127.0.0.1:{free_port()}/none", fallback=trana, fallback_prompt=b"TRANA",
                    settings=settings, clip=exotel_app.recorded_clip, serving=True)
    await broken._write_serving(ids_a["workspace_id"], ids_a["employee_id"], ids_a["version_id"], ("e", "v"))
    check("a write that fails is swallowed and logged, and tried again at the next look-up",
          ("e", "v") not in broken._serving_noted and broken._serving_failing)
    import voice_agent.routing as routing_module
    saved_retry = routing_module.SERVING_RETRY_S
    routing_module.SERVING_RETRY_S = 0.1
    try:
        fresh = router()
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            admin.execute("DELETE FROM agent_instances WHERE instance_id = %s", (runtime_report.INSTANCE_ID,))
            admin.execute("DELETE FROM agent_serving")
        write = asyncio.create_task(fresh._write_serving(ids_a["workspace_id"], ids_a["employee_id"], ids_a["version_id"], ("e2", "v2")))
        await asyncio.sleep(0.25)  # this process has not reported yet: the database refuses the note, and it tries again
        check("before this process has reported itself the note is refused by the database and retried, not failed",
              not write.done() and not fresh._serving_failing)
        await reporter.beat()  # the first report arrives
        await write
        check("  and lands once the first report is in (the start-up case: the router looks up before the first report)",
              len(rows()) == 1 and rows()[0][4] == runtime_report.INSTANCE_ID and not fresh._serving_failing, rows())
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            admin.execute("DELETE FROM agent_instances WHERE instance_id = %s", (runtime_report.INSTANCE_ID,))
        routing_module.SERVING_TRIES, saved_tries = 2, routing_module.SERVING_TRIES
        try:
            gave_up = router()
            await gave_up._write_serving(ids_a["workspace_id"], ids_a["employee_id"], ids_a["version_id"], ("e3", "v3"))
        finally:
            routing_module.SERVING_TRIES = saved_tries
        check("if it never reports, the attempts end quietly and the key is released for the next look-up",
              ("e3", "v3") not in gave_up._serving_noted and not gave_up._serving_failing)
    finally:
        routing_module.SERVING_RETRY_S = saved_retry
    await reporter.beat()

    print("\nthe serving note: what the database itself will not allow")
    other_employee = ids_b["employee_id"]
    other_version = ids_b["version_id"]

    def insert(ws, emp, ver, inst=runtime_report.INSTANCE_ID, as_url=urls.admin, enter=None):
        try:
            with psycopg.connect(as_url, autocommit=False) as conn:
                if enter:
                    conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(enter),))
                conn.execute("INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id)"
                             " VALUES (%s, %s, %s, %s)", (ws, emp, inst, ver))
                conn.commit()
        except psycopg.Error as exc:
            return type(exc).__name__
        return "stored"

    check("workspace A's employee with workspace B's version: refused", insert(
        ids_a["workspace_id"], ids_a["employee_id"], other_version) == "ForeignKeyViolation")
    check("workspace A's employee with ANOTHER employee's version in the same workspace: refused", insert_other_employee(urls, ids_a))
    check("an employee that is not in that workspace: refused", insert(
        ids_a["workspace_id"], other_employee, ids_b["version_id"]) == "ForeignKeyViolation")
    check("an instance that has not reported: refused", insert(
        ids_a["workspace_id"], ids_a["employee_id"], v2, inst=uuid.uuid4()) == "ForeignKeyViolation")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM agent_serving")
    result = insert(ids_b["workspace_id"], ids_b["employee_id"], ids_b["version_id"], as_url=urls.agent,
                    enter=ids_a["workspace_id"])
    check("the agent role inside workspace A cannot write a row for workspace B (row-level security)",
          result == "InsufficientPrivilege", result)
    result = insert(ids_a["workspace_id"], ids_a["employee_id"], v2, as_url=urls.agent, enter=ids_a["workspace_id"])
    check("  and inside its own workspace the same insert is stored", result == "stored", result)
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM employee_versions WHERE id = %s AND id <> (SELECT live_version_id FROM employees WHERE id = %s)",
                      (v2, ids_a["employee_id"]))

    print("\nwhat the dashboard role may read")
    r = router()
    await r.pick(NUMBER)
    await asyncio.gather(*list(r._serving_tasks))
    router_b = router()
    await router_b.pick(NUMBER_B)
    await asyncio.gather(*list(router_b._serving_tasks))

    def read(ws, fn, *args):
        with psycopg.connect(urls.dashboard) as conn:
            if ws:
                conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            return conn.execute(f"SELECT * FROM {fn}", args).fetchall()

    own = read(ids_a["workspace_id"], "runtime_instances(%s::uuid)", ids_a["employee_id"])
    check("a business sees the instance serving its employee, with the version it serves: no host, no pid, no instance id (9 columns)",
          len(own) == 1 and len(own[0]) == 9 and own[0][5] == db_served_version(urls, ids_a["employee_id"]), own)
    check("the same call for another business's employee returns nothing",
          read(ids_a["workspace_id"], "runtime_instances(%s::uuid)", ids_b["employee_id"]) == [])
    check("workspace B asking about workspace A's employee gets nothing either",
          read(ids_b["workspace_id"], "runtime_instances(%s::uuid)", ids_a["employee_id"]) == [])
    check("outside a workspace transaction it returns nothing", read(None, "runtime_instances(%s::uuid)", ids_a["employee_id"]) == [])
    platform = read(ids_a["workspace_id"], "runtime_platform(180)")
    check("the platform's configuration comes back as one row, with no instance id and no count",
          len(platform) == 1 and platform[0][0]["llm"] and platform[0][2] is True and len(platform[0]) == 4, platform)
    check("outside a workspace transaction it returns nothing", read(None, "runtime_platform(180)") == [])
    other = uuid.uuid4()
    with psycopg.connect(urls.agent, autocommit=True) as conn:
        beat_sql(conn, other, cfg, host="unrelated", pid=5, build="x")
    check("an instance serving nobody in this workspace is invisible to it (its build is not in the result)",
          all(row[0] != "x" for row in read(ids_a["workspace_id"], "runtime_instances(%s::uuid)", ids_a["employee_id"])))
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE agent_instances SET last_seen = now() - interval '1 hour'")
    stale = read(ids_a["workspace_id"], "runtime_platform(180)")
    check("when every instance is silent for an hour, any_fresh is false (and the newest report time is still given)",
          stale[0][2] is False and stale[0][1] is not None, stale)
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE agent_instances SET stopped_at = now()")
    check("stopped instances are not fresh either",
          read(ids_a["workspace_id"], "runtime_platform(99999)")[0][2] is False)
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM agent_instances WHERE instance_id = %s", (runtime_report.INSTANCE_ID,))
        n = admin.execute("SELECT count(*) FROM agent_serving WHERE instance_id = %s", (runtime_report.INSTANCE_ID,)).fetchone()[0]
    check("removing an instance removes its serving rows (cascade)", n == 0, n)


def db_served_version(urls, employee_id):
    with psycopg.connect(urls.admin) as admin:
        return admin.execute("SELECT version_id FROM agent_serving WHERE employee_id = %s", (employee_id,)).fetchone()[0]


def insert_other_employee(urls, ids_a) -> bool:
    """A second employee in workspace A, and a version of THAT employee offered for the first: refused."""
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        e2 = admin.execute("INSERT INTO employees (workspace_id, name, template_key, job_type, direction, languages, voice,"
                           " opening_line, status, business_name) VALUES (%s, 'Second', 'solar_inbound', 'Answer calls',"
                           " 'inbound', '{en}', '{}', 'Hi', 'live', 'Example Solar') RETURNING id",
                           (ids_a["workspace_id"],)).fetchone()[0]
        v = admin.execute("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids,"
                          " greeting_clip) VALUES (%s, %s, 1, '{}', 'x', '{}', '') RETURNING id",
                          (ids_a["workspace_id"], e2)).fetchone()[0]
        try:
            admin.execute("INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id) VALUES (%s, %s, %s, %s)",
                          (ids_a["workspace_id"], ids_a["employee_id"], runtime_report.INSTANCE_ID, v))
        except psycopg.errors.ForeignKeyViolation:
            return True
        return False


def migration_tests() -> None:
    """0080 applied to a database that already holds a business (migrations 0001-0079 and their rows), then the
    hand-run rollback: nothing that was there changes, and the rollback leaves exactly what 0079 left."""
    import secrets
    import shutil
    from dashboard import migrate as migrate_module
    from dashboard.testdb import ROOT, SERVER
    print("\nthe migration, on a database that already holds data, and its rollback")
    name = f"callvilo_test_{secrets.token_hex(4)}"
    with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    real = migrate_module.MIGRATIONS
    with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as folder:
        try:
            url = f"{SERVER}/{name}"
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute((ROOT / "deploy" / "db_roles.sql").read_text(encoding="utf-8"))
            for path in sorted(real.glob("*.sql")):
                if path.name < "0080":
                    shutil.copy(path, Path(old) / path.name)
            migrate_module.MIGRATIONS = Path(old)
            migrate_module.migrate(url, log=lambda *_: None)
            example_employee(Path(folder))
            os.environ["EMPLOYEES_DIR"] = folder
            ids = import_employee.load(url, import_employee.export("examplesolar"), owner_email="o@example.com", number="+918000000055")
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("INSERT INTO calls (workspace_id, employee_id, employee_version_id, provider, provider_call_id, direction,"
                             " started_at) VALUES (%s, %s, %s, 'vobiz', 'pre-existing', 'inbound', now())",
                             (ids["workspace_id"], ids["employee_id"], ids["version_id"]))
                before = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                          for t in ("workspaces", "employees", "employee_versions", "facts", "calls", "phone_numbers")}
                before_cols = conn.execute("SELECT table_name, count(*) FROM information_schema.columns WHERE table_schema = 'public'"
                                           " AND table_name IN ('employees', 'employee_versions', 'calls') GROUP BY 1 ORDER BY 1").fetchall()
            migrate_module.MIGRATIONS = real
            applied = migrate_module.migrate(url, log=lambda *_: None)
            with psycopg.connect(url, autocommit=True) as conn:
                after = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in before}
                after_cols = conn.execute("SELECT table_name, count(*) FROM information_schema.columns WHERE table_schema = 'public'"
                                          " AND table_name IN ('employees', 'employee_versions', 'calls') GROUP BY 1 ORDER BY 1").fetchall()
                check("0080 applies on top of existing data, and is the only migration it applied", 
                      conn.execute("SELECT count(*) FROM schema_migrations WHERE name LIKE '0080%'").fetchone()[0] == 1, applied)
                check("every row that was there is still there (workspaces, employees, versions, facts, calls, numbers)", before == after, (before, after))
                check("the existing tables gained no column (the migration only adds tables, functions and one unique constraint)",
                      before_cols == after_cols, (before_cols, after_cols))
                instance = conn.execute("INSERT INTO agent_instances (instance_id, started_at) VALUES (gen_random_uuid(), now())"
                                        " RETURNING instance_id").fetchone()[0]
                check("a pre-existing employee version can be the target of a serving row (the new composite keys hold for old rows)",
                      conn.execute("INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id) VALUES (%s, %s, %s, %s)"
                                   " RETURNING 1", (ids["workspace_id"], ids["employee_id"], instance, ids["version_id"])).fetchone() is not None)
                again = migrate_module.migrate(url, log=lambda *_: None)
                check("running the migrator again changes nothing", not again, again)
                tables = {r[0] for r in conn.execute("SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace")}
                funcs = {r[0] for r in conn.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'runtime\\_%'")}
                check("the new tables and four functions exist",
                      {"agent_instances", "agent_serving"} <= tables and {"runtime_heartbeat", "runtime_stopped", "runtime_platform",
                                                                           "runtime_instances", "runtime_config_ok"} <= funcs, (tables & {"agent_instances", "agent_serving"}, funcs))
                conn.execute("DELETE FROM agent_instances")
                conn.execute((ROOT / "docs" / "RUNTIME_ROLLBACK.sql").read_text(encoding="utf-8"))
                tables = {r[0] for r in conn.execute("SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace")}
                funcs = {r[0] for r in conn.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'runtime\\_%'")}
                constraint = conn.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'employee_versions_owner_key'").fetchone()[0]
                check("the hand-run rollback removes the tables, the functions and the constraint",
                      not ({"agent_instances", "agent_serving"} & tables) and not funcs and constraint == 0, (tables & {"agent_instances", "agent_serving"}, funcs, constraint))
                rolled = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in before}
                check("and still every row that was there", rolled == before, (before, rolled))
        finally:
            migrate_module.MIGRATIONS = real
            with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def main() -> None:
    report_tests()
    migration_tests()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        database_tests(urls)
        asyncio.run(reporter_tests(urls))
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        settings = load_settings()
        ids_a = import_employee.load(urls.admin, import_employee.export("examplesolar"),
                                     owner_email="owner@example.com", number=NUMBER)
        ids_b = import_employee.load(urls.admin, import_employee.export("examplesolar"),
                                     owner_email="other@example.com", number=NUMBER_B)
        asyncio.run(serving_tests(urls, ids_a, ids_b, settings, load_employee(settings, "default")))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
