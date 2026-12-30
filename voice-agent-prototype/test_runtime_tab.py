"""The employee page's Runtime tab and Tools & Actions rename (Phase 1 of the runtime and tools work;
dashboard/runtime.py, dashboard/web.py), over HTTP against a throwaway database. Covered:

- the tab list: Runtime after Instructions, "Tools & Actions" where Actions was, ?tab=actions still works, "tools" is
  another name for it, Runtime is not there (and does not loop) with RUNTIME_TAB off;
- the model for phone calls, post-call notes, the goals check, WhatsApp and the assistant, each shown with where it
  comes from, and the dashboard's two matching what the real objects are built with;
- real reports from the agent (the same report the agent builds, sent through the same database function): flags,
  voice, the "agent not reporting" and "no agent has reported yet" states, instances that differ;
- the five instance states (running, stopped, quiet, lost, never reported), judged on the database's clock, and
  the freshness threshold being configurable;
- published, draft and served versions kept apart: a draft is not a mismatch, a stopped agent is not serving, loaded_at
  is not proof, a call that used an old version is shown;
- health: only what can be verified; everything else "Status not verified", and why;
- who may see it: a viewer read-only, another business a 404 (page and JSON), no other business's agents;
- no secret, no host, no pid, nothing a report should not hold, even when a bad report is put straight in the table;
- reports that cannot be read: the page still renders.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_runtime_tab.py
"""

import json
import re
import tempfile
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

from call_fakes import LOG  # noqa: F401  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import assistant as assistant_module  # noqa: E402
from dashboard import runtime, whatsapp_brain  # noqa: E402
from dashboard.assistant import make_assistant  # noqa: E402
from dashboard.config import ConfigError  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS  # noqa: E402
from test_knowledge import hire  # noqa: E402
from voice_agent import runtime_report  # noqa: E402
from voice_agent.agent_db import AgentDbSettings  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402

failures = 0
MARKS = {"SARVAM_API_KEY": "SARVAMDASHMARK1", "CARTESIA_API_KEY": "CARTESIADASHMARK2",
         "RAZORPAY_KEY_SECRET": "RAZORSECRETMARK3", "RAZORPAY_KEY_ID": "rzp_test_IDMARK4",
         "CARTESIA_ADMIN_KEY": "CARTESIAADMINMARK5"}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def part(text: str, element_id: str) -> str:
    """One section of the page, by id, to its closing tag."""
    start = text.find(f'id="{element_id}"')
    return "" if start < 0 else text[start:text.find("</section>", start)]


def row(text: str, element_id: str) -> str:
    start = text.find(f'id="{element_id}"')
    return "" if start < 0 else text[start:text.find("</tr>", start) if element_id.startswith("model") else text.find("</li>", start)]


def real_report(**overrides) -> dict:
    """The report the agent really builds (exotel_app.runtime_config), with parts replaced for a case."""
    cfg = exotel_app.runtime_config(load_settings(), AgentDbSettings())
    for key, value in overrides.items():
        cfg[key] = {**cfg[key], **value} if isinstance(cfg.get(key), dict) and isinstance(value, dict) else value
    return cfg


def beat(urls, instance, cfg, build="b1"):
    """The agent's own call (the callvilo_agent role, the database function)."""
    with psycopg.connect(urls.agent, autocommit=True) as conn:
        conn.execute("SELECT runtime_heartbeat(%s::uuid, 'internal-host', 4242, %s, now(), %s::jsonb)",
                     (instance, build, json.dumps(cfg)))


def age(urls, instance, seconds: int) -> None:
    db(urls, "UPDATE agent_instances SET last_seen = now() - make_interval(secs => %s) WHERE instance_id = %s", seconds, instance)


def serve(urls, ws, eid, instance, version_id, *, confirmed_ago: int = 0) -> None:
    db(urls, "INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id, loaded_at, confirmed_at)"
             " VALUES (%s, %s, %s, %s, now() - interval '1 hour', now() - make_interval(secs => %s))"
             " ON CONFLICT (instance_id, employee_id) DO UPDATE SET version_id = EXCLUDED.version_id,"
             " confirmed_at = EXCLUDED.confirmed_at", ws, eid, instance, version_id, confirmed_ago)


def clear(urls) -> None:
    db(urls, "DELETE FROM agent_serving")
    db(urls, "DELETE FROM agent_instances")


def pure_tests() -> None:
    print("the real objects and the dashboard's description of them")
    for provider_env, model in (("", ""), ("qwen/qwen3.8-27b", "")):
        s = settings("postgresql://x@127.0.0.1/none", WHATSAPP_AI="sarvam", ASSISTANT="sarvam", SARVAM_API_KEY="k" * 20,
                     ASSISTANT_MODEL=provider_env)
        brain = whatsapp_brain.make_brain(s)
        d = whatsapp_brain.describe(s)
        check(f"WhatsApp: the real brain's model, temperature and tokens are what is described (model {provider_env or 'default'})",
              (brain.llm.model, brain.llm.temperature, brain.llm.max_tokens) == (d["model"], d["temperature"], d["max_tokens"])
              and d["provider"] == "sarvam", (brain.llm.model, d))
        asst = make_assistant(s.assistant, api_key=s.sarvam_api_key, model=s.assistant_model)
        a = assistant_module.describe(s.assistant, s.assistant_model)
        check(f"assistant: the same for the real assistant (model {provider_env or 'default'})",
              (asst.llm.model, asst.llm.temperature, asst.llm.max_tokens) == (a["model"], a["temperature"], a["max_tokens"]), (asst.llm.model, a))
    check("WhatsApp with the fake brain, and the assistant off or fake: described as no model",
          whatsapp_brain.describe(settings("postgresql://x@127.0.0.1/none", WHATSAPP_AI="fake"))["mode"] == "fake"
          and assistant_module.describe("off")["mode"] == "off" and assistant_module.describe("fake")["mode"] == "fake")

    print("\na report, checked again before it is shown")
    good = real_report()
    cleaned = runtime.clean(good)
    check("a real report passes and keeps its sections and flags", cleaned and cleaned["llm"]["model"] == good["llm"]["model"]
          and set(cleaned["flags"]) == set(good["flags"]), cleaned)
    check("an unknown name inside a section is dropped", "evil" not in runtime.clean({**good, "llm": {**good["llm"], "evil": "x"}})["llm"])
    check("a provider that is not on the list is dropped", "provider" not in runtime.clean(
        {**good, "llm": {**good["llm"], "provider": "someone-else"}})["llm"])
    check("a number where text belongs is dropped", "model" not in runtime.clean({**good, "llm": {**good["llm"], "model": 5}})["llm"])
    check("a flag not on the allow-list is dropped", "api_key" not in runtime.clean({**good, "flags": {"api_key": True, "caller_memory": True}})["flags"])
    check("a report that fails the allow-list check is shown not at all",
          runtime.clean({**good, "environ": {"A": "b"}}) is None and runtime.clean({**good, "llm": {"model": "https://x.y/z"}}) is None
          and runtime.clean("nope") is None and runtime.clean(None) is None)

    print("\ninstance states, on the database's clock")
    now = datetime.now(timezone.utc)

    def inst(**kw):
        base = {"db_now": now, "last_seen": now - timedelta(seconds=30), "stopped_at": None, "confirmed_at": now,
                "started_at": now - timedelta(hours=1), "loaded_at": now - timedelta(hours=1), "build": "", "config": {},
                "version_id": None}
        return {**base, **kw}

    check("reported 30 s ago: running", runtime.instance_state(inst(), 180)[0] == "running")
    check("a clean stop: stopped, even if it reported a second before", runtime.instance_state(
        inst(stopped_at=now - timedelta(seconds=5)), 180)[0] == "stopped")
    check("silent 10 minutes, but its router confirmed serving after its last report: running but not reporting",
          runtime.instance_state(inst(last_seen=now - timedelta(minutes=10), confirmed_at=now - timedelta(minutes=1)), 180)[0] == "quiet")
    check("silent 10 minutes and nothing newer: disconnected unexpectedly",
          runtime.instance_state(inst(last_seen=now - timedelta(minutes=10), confirmed_at=now - timedelta(minutes=12)), 180)[0] == "lost")
    check("silent 10 minutes with an old serving note (older than SERVING_FRESH_S): disconnected, not quiet",
          runtime.instance_state(inst(last_seen=now - timedelta(minutes=30), confirmed_at=now - timedelta(minutes=20)), 180)[0] == "lost")
    check("the threshold is the one passed: 200 s silent is running at 300 and not at 180",
          runtime.instance_state(inst(last_seen=now - timedelta(seconds=200)), 300)[0] == "running"
          and runtime.instance_state(inst(last_seen=now - timedelta(seconds=200), confirmed_at=now - timedelta(seconds=400)), 180)[0] == "lost")
    check("an instance silent for over a day is left out of the list", runtime.instances_of(
        [inst(last_seen=now - timedelta(days=2), confirmed_at=now - timedelta(days=2))], 180, None, {}) == [])
    check("a stopped, quiet or lost instance is never active", not any(
        i["active"] for i in runtime.instances_of([inst(stopped_at=now), inst(last_seen=now - timedelta(minutes=10), confirmed_at=now - timedelta(minutes=30))],
                                                  180, None, {})))

    print("\nthe dashboard's workers, asked of the running tasks")
    s = settings("postgresql://x@127.0.0.1/none", OUTBOUND="mock", WHATSAPP="off")
    rows = {r["name"]: r for r in runtime.worker_rows(s, {"dialer"})}
    check("a worker that is set to run and has a live task: running", rows["Call-back dialler"]["state"] == "ok")
    check("one set to run with no task: not running (bad)", {r["name"]: r for r in runtime.worker_rows(s, set())}["Call-back dialler"]["state"] == "bad")
    check("one not set to run on this server: said so, not bad", rows["WhatsApp replies"]["state"] == "none")

    print("\nthe thresholds")
    for value in ("89", "901", "abc"):
        try:
            settings("postgresql://x@127.0.0.1/none", RUNTIME_FRESH_S=value)
            check(f"RUNTIME_FRESH_S={value} is refused", False)
        except ConfigError:
            check(f"RUNTIME_FRESH_S={value} is refused", True)
    check("unset it is 180; 300 is taken", settings("postgresql://x@127.0.0.1/none").runtime_fresh_s == 180
          and settings("postgresql://x@127.0.0.1/none", RUNTIME_FRESH_S="300").runtime_fresh_s == 300)
    check("the agent's central threshold is the same default", runtime_report.FRESH_S == 180)


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(**extra):
        env = {"ASSISTANT": "fake", "CLIPS_DIR": str(clips_dir), "GREETING_CLIPS": "fake", "NUMBERS": "0", "HIRE_V2": "1",
               "NUMBER_REQUESTS": "0", "RUNTIME_TAB": "1", **MARKS, **extra}
        kw = {k: env.pop(k) for k in ("watch_dialer",) if k in env}
        return create_app(settings(urls.dashboard, **env), sender=sender, fetch=fixture_fetch, **kw)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000071")
        eid = hire(client, urls)
        page, tab, js = f"/employees/{eid}", f"/employees/{eid}?tab=runtime", f"/employees/{eid}/runtime.json"
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        version = db(urls, "SELECT id, n FROM employee_versions WHERE employee_id = %s ORDER BY n", eid)[0]

        print("the tabs")
        text = client.get(page + "?tab=overview").text
        order = [text.find(f"?tab={k}") for k in ("instructions", "runtime", "actions", "behaviour")]
        check("Runtime is after Instructions, Tools & Actions after it, then Call settings", order == sorted(order) and -1 not in order, order)
        check("the old Actions tab is now called Tools & Actions", ">Tools &amp; Actions<" in text and ">Actions<" not in text.split("?tab=actions", 1)[1][:80])
        old = client.get(page + "?tab=actions")
        check("an old ?tab=actions link still opens the same tab", old.status_code == 200 and 'id="act-title"' in old.text, old.status_code)
        alias = client.get(page + "?tab=tools")
        check("?tab=tools is another name for it", alias.status_code == 200 and 'id="act-title"' in alias.text, alias.status_code)
        r = client.get(tab)
        check("the Runtime tab opens", r.status_code == 200 and 'id="rt-title"' in r.text and "no-store" in r.headers.get("cache-control", ""), r.status_code)

        print("\nno agent has reported yet")
        text = r.text
        check("the banner says so, in grey, and says why", "No agent has reported yet." in text and "rt-banner is-none" in text)
        check("phone, post-call and goals models are Unknown (nothing to read them from)",
              all("Unknown" in row(text, f"model-{k}") for k in ("phone", "post_call", "goals")), row(text, "model-phone"))
        check("WhatsApp and the assistant are described from this server: no model (fake), not 'unknown'",
              "Not available" in row(text, "model-whatsapp") and "Not available" in row(text, "model-assistant"), row(text, "model-whatsapp"))
        check("agent flags are Unknown, not guessed", "Unknown" in part(text, "flag-goal_checklist") or "Unknown" in text[text.find('id="flag-goal_checklist"'):][:600])
        check("health: the agent is 'not reported yet', provider rows 'Status not verified' with the reason",
              "No agent has reported yet." in part(text, "rt-health") and part(text, "rt-health").count("Status not verified.") >= 4
              and "No live check exists" in part(text, "rt-health"))
        check("published version 1, no draft, nothing served, and no number so no agent loads it",
              "Version 1," in part(text, "rt-version") and "No unpublished changes" in part(text, "rt-version")
              and "No running agent has noted serving" in part(text, "rt-version") and "No phone number" in part(text, "rt-version"))
        check("instances: none, said plainly", 'id="instances-none"' in text and "no agent has reported at all" in text)
        data = client.get(js).json()
        check("the JSON says the same", data["banner"]["key"] == "never" and data["instances"] == [] and data["schema"] == 1, data["banner"])

        print("\na real agent reports, and serves this employee")
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090071', %s)", ws, eid)
        a = uuid.uuid4()
        cfg = real_report()
        beat(urls, a, cfg, build="d2f5529")
        serve(urls, ws, eid, a, version[0])
        text = client.get(tab).text
        data = client.get(js).json()
        phone = row(text, "model-phone")
        check("the banner: an agent is reporting", "An agent is reporting." in text and "rt-banner is-ok" in text)
        check("phone calls: the provider, model, temperature and tokens the agent itself reports",
              cfg["llm"]["model"] in phone and str(cfg["llm"]["temperature"]) in phone and str(cfg["llm"]["max_tokens"]) in phone
              and cfg["llm"]["provider"].capitalize() in phone, phone)
        check("post-call: the same client, temperature 0.0 and the notes' token limit",
              cfg["post_call"]["model"] in row(text, "model-post_call") and "0.0" in row(text, "model-post_call")
              and str(cfg["post_call"]["max_tokens"]) in row(text, "model-post_call"), row(text, "model-post_call"))
        check("each flag is what the agent reported (goal checklist, caller memory, repeat answers)",
              all(((("Enabled" if cfg["flags"][k] else "Disabled") in text[text.find(f'id="flag-{k}"'):][:700]))
                  for k in ("goal_checklist", "caller_memory", "repeat_answers")))
        check("web search says configured or not exactly as reported", ("Not configured" if not cfg["search"]["configured"] else "Enabled")
              in text[text.find('id="flag-search"'):][:700])
        check("the instance is Agent A, running and reporting, serving version 1, the published one, with its build",
              "Agent A" in part(text, "rt-instances") and "Running and reporting" in part(text, "rt-instances")
              and "Serves version 1" in part(text, "rt-instances") and "the published one" in part(text, "rt-instances")
              and "d2f5529" in part(text, "rt-instances"), part(text, "rt-instances"))
        check("version: in sync, served by Agent A", "a running agent serves it" in part(text, "rt-version")
              and "Agent A: version 1" in part(text, "rt-version"), part(text, "rt-version"))
        check("the JSON carries the same: models by purpose, one running instance, in_sync",
              [m["key"] for m in data["models"]] == ["phone", "whatsapp", "assistant", "post_call", "goals"]
              and data["version"]["state"] == "in_sync" and len(data["instances"]) == 1 and data["instances"][0]["state"] == "running", data["version"])
        check("health: the agent is verified (reporting), the database verified", "Verified: an agent reported" in part(text, "rt-health")
              and "Verified: answered this page" in part(text, "rt-health"))

        print("\nmodels differ across purposes")
        with TestClient(app(WHATSAPP_AI="sarvam", WHATSAPP="mock", ASSISTANT="sarvam", ASSISTANT_MODEL="qwen/qwen3.8-27b"),
                        follow_redirects=False, cookies=dict(client.cookies)) as other:
            data = other.get(js).json()
            models = {m["key"]: m for m in data["models"]}
            check("WhatsApp and the assistant: Sarvam, the model ASSISTANT_MODEL sets, 0.3/700 and 0.0/2500, from this server",
                  (models["whatsapp"]["provider"], models["whatsapp"]["model"], models["whatsapp"]["temperature"], models["whatsapp"]["max_tokens"])
                  == ("sarvam", "qwen/qwen3.8-27b", whatsapp_brain.CHAT_TEMPERATURE, whatsapp_brain.REPLY_MAX_TOKENS)
                  and (models["assistant"]["model"], models["assistant"]["temperature"], models["assistant"]["max_tokens"])
                  == ("qwen/qwen3.8-27b", assistant_module.ASSISTANT_TEMPERATURE, assistant_module.ASSISTANT_MAX_TOKENS)
                  and "ASSISTANT_MODEL" in models["whatsapp"]["source"], models)
            check("and they differ from the phone's model (Groq's gpt-oss, or whatever the agent reported)",
                  models["phone"]["model"] == cfg["llm"]["model"] and models["phone"]["model"] != models["whatsapp"]["model"]
                  or cfg["llm"]["model"] == "qwen/qwen3.8-27b", (models["phone"]["model"], models["whatsapp"]["model"]))
            check("the model rows name the dashboard environment as their source",
                  "Dashboard environment" in models["whatsapp"]["source"] and "Dashboard environment" in models["assistant"]["source"])
            check("WhatsApp is on in the flag list (mock: nothing is sent)", "Test mode" in other.get(tab).text)

        print("\ntwo agents that disagree")
        b = uuid.uuid4()
        other_model = "openai/gpt-oss-20b" if cfg["llm"]["model"] != "openai/gpt-oss-20b" else "openai/gpt-oss-120b"
        beat(urls, b, real_report(llm={"provider": "groq", "model": other_model}), build="newer")
        serve(urls, ws, eid, b, version[0])
        text = client.get(tab).text
        data = client.get(js).json()
        models = {m["key"]: m for m in data["models"]}
        check("two running agents are two cards: Agent A and Agent B", "Agent A" in part(text, "rt-instances") and "Agent B" in part(text, "rt-instances"))
        check("the phone row says instances differ, and names both models", models["phone"]["state_text"] == "Instances differ"
              and cfg["llm"]["model"] in models["phone"]["note"] and other_model in models["phone"]["note"], models["phone"])

        print("\nthe five states of an agent")
        clear(urls)
        text = client.get(tab).text
        check("never reported: no instance, 'No agent has reported yet'", "No agent has reported yet." in text)
        c = uuid.uuid4()
        beat(urls, c, cfg)
        serve(urls, ws, eid, c, version[0])
        check("running and reporting", "Running and reporting" in part(client.get(tab).text, "rt-instances"))
        age(urls, c, 400)
        serve(urls, ws, eid, c, version[0], confirmed_ago=30)
        text = client.get(tab).text
        check("silent 400 s but its router still confirms serving: 'Running, but not reporting', and the banner says not reporting",
              "Running, but not reporting" in part(text, "rt-instances") and "Agent not reporting." in text, part(text, "rt-instances"))
        check("  it still counts as serving (its router says so), and the history is honest about the last report",
              "Agent A: version 1" in part(text, "rt-version"))
        serve(urls, ws, eid, c, version[0], confirmed_ago=1500)
        text = client.get(tab).text
        check("silent, nothing newer, no stop: 'Disconnected unexpectedly'", "Disconnected unexpectedly" in part(text, "rt-instances"))
        check("  and a lost agent is NOT counted as serving, though its serving record says version 1",
              "Not counted: this agent is not running" in part(text, "rt-instances") and "No running agent has noted serving" in part(text, "rt-version")
              and "a running agent serves it" not in part(text, "rt-version"), part(text, "rt-version"))
        clear(urls)
        h = uuid.uuid4()
        beat(urls, h, cfg)
        serve(urls, ws, eid, h, version[0], confirmed_ago=1500)
        text = client.get(tab).text
        data = client.get(js).json()
        check("a RUNNING agent whose router stopped confirming it serves this employee (paused, number moved): not counted as serving",
              "Running and reporting" in part(text, "rt-instances") and "is no longer confirmed" in part(text, "rt-instances")
              and data["version"]["serving"] == [] and data["instances"][0]["serving_current"] is False
              and data["version"]["state"] != "in_sync", (data["version"], part(text, "rt-instances")))
        serve(urls, ws, eid, h, version[0], confirmed_ago=60)
        check("  once its router confirms again, it is", client.get(js).json()["version"]["state"] == "in_sync")
        clear(urls)
        d = uuid.uuid4()
        beat(urls, d, cfg)
        serve(urls, ws, eid, d, version[0])
        with psycopg.connect(urls.agent, autocommit=True) as conn:
            conn.execute("SELECT runtime_stopped(%s::uuid)", (d,))
        text = client.get(tab).text
        check("a clean shutdown: 'Stopped cleanly'", "Stopped cleanly" in part(text, "rt-instances"))
        check("  a stopped agent is not serving anything either",
              "Agent B: version" not in part(text, "rt-version") and "Agent A: version" not in part(text, "rt-version"), part(text, "rt-version"))
        clear(urls)

        print("\nthe freshness threshold")
        e = uuid.uuid4()
        beat(urls, e, cfg)
        serve(urls, ws, eid, e, version[0])
        age(urls, e, 200)
        check("200 s silent, default 180 s: not reporting", client.get(js).json()["banner"]["key"] == "not_reporting")
        with TestClient(app(RUNTIME_FRESH_S="300"), follow_redirects=False, cookies=dict(client.cookies)) as longer:
            check("with RUNTIME_FRESH_S=300 the same 200 s is still reporting", longer.get(js).json()["banner"]["key"] == "reporting")
        clear(urls)

        print("\npublished, draft and served are three things")
        f = uuid.uuid4()
        beat(urls, f, cfg)
        serve(urls, ws, eid, f, version[0])
        db(urls, "UPDATE employees SET opening_line = 'A changed greeting', updated_at = now() + interval '5 minutes' WHERE id = %s", eid)
        text = client.get(tab).text
        data = client.get(js).json()
        check("a draft with changes: stated, and NOT a mismatch (still in sync, no warning)",
              "Has changes that are not in calls" in part(text, "rt-version") and data["version"]["state"] == "in_sync"
              and data["version"]["warnings"] == [], data["version"])
        db(urls, "UPDATE employees SET voice = %s::jsonb WHERE id = %s", json.dumps({"backend": "sarvam", "speaker": "pavan"}), eid)
        text = client.get(tab).text
        check("a draft voice is shown as the draft, 'Not in calls until published'; the published voice stays what calls use",
              "Not in calls until published" in part(text, "rt-voice") and 'id="voice-published"' in text
              and "Pavan" in part(text, "voice-draft".replace("voice-draft", "rt-voice")), part(text, "rt-voice"))
        db(urls, "UPDATE employees SET voice = (SELECT settings -> 'voice' FROM employee_versions WHERE id = %s) WHERE id = %s", version[0], eid)
        # a second version, published 10 minutes ago, while the agent still serves version 1
        v2 = db(urls, "INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids, greeting_clip,"
                      " published_at) SELECT workspace_id, employee_id, 2, settings, system_prompt, fact_ids, greeting_clip,"
                      " now() - interval '10 minutes' FROM employee_versions WHERE id = %s RETURNING id", version[0])[0][0]
        db(urls, "UPDATE employees SET live_version_id = %s WHERE id = %s", v2, eid)
        text = client.get(tab).text
        data = client.get(js).json()
        check("published version 2 but the running agent serves version 1: a warning that says exactly that",
              data["version"]["state"] == "mismatch" and any(w["key"] == "behind" and "serves version 1" in w["text"]
                                                             and "version 2 was published" in w["text"] for w in data["version"]["warnings"])
              and 'id="warning-behind"' in text, data["version"])
        serve(urls, ws, eid, f, v2)
        data = client.get(js).json()
        check("once the agent notes serving version 2 the warning goes", data["version"]["state"] == "in_sync" and not data["version"]["warnings"], data["version"])
        db(urls, "UPDATE employee_versions SET published_at = now() - interval '5 seconds' WHERE id = %s", v2)
        serve(urls, ws, eid, f, version[0])
        check("just published (5 s ago): inside the grace period, so not a mismatch yet", client.get(js).json()["version"]["warnings"] == [])
        db(urls, "UPDATE employee_versions SET published_at = now() - interval '10 minutes' WHERE id = %s", v2)
        clear(urls)
        g = uuid.uuid4()
        beat(urls, g, cfg)
        db(urls, "UPDATE employee_versions SET loaded_at = now() WHERE id = %s", v2)
        data = client.get(js).json()
        check("loaded_at is set and an agent reports, but none has noted serving: 'not loaded' warning, never 'in sync'",
              data["version"]["state"] == "mismatch" and any(w["key"] == "not_loaded" for w in data["version"]["warnings"])
              and data["version"]["serving"] == [], data["version"])
        serve(urls, ws, eid, g, v2)
        started = datetime.now(timezone.utc)
        db(urls, "INSERT INTO calls (workspace_id, employee_id, employee_version_id, provider, provider_call_id, direction,"
                 " from_number, started_at, ended_at, duration_s) VALUES (%s, %s, %s, 'vobiz', %s, 'inbound', '+919876543210',"
                 " now() - interval '2 minutes', now() - interval '1 minute', 60)", ws, eid, version[0], str(uuid.uuid4()))
        data = client.get(js).json()
        check("a call that started well after publishing but used version 1 is reported, even though the agent says it serves 2",
              any(w["key"] == "call_used_other" for w in data["version"]["warnings"]), data["version"])
        check("the last successful call and its version are shown", data["last_call"]["n"] == 1)
        db(urls, "DELETE FROM calls")
        clear(urls)

        print("\nhealth: only what can be verified")
        text = client.get(tab).text
        health = part(text, "rt-health")
        check("language model, speech recognition, voice and phone line: 'Status not verified', with the reason, never 'healthy'",
              health.count("Status not verified.") >= 4 and "does not probe" in health, health)
        db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number, started_at, failure)"
                 " VALUES (%s, %s, 'vobiz', %s, 'inbound', '+919876543210', now() - interval '1 hour', 'Sarvam credit exhausted')", ws, eid, str(uuid.uuid4()))
        check("a recorded call failure is shown as broken, with its count (a verified failure signal)",
              "Sarvam credit exhausted (1)" in part(client.get(tab).text, "rt-health"))
        db(urls, "DELETE FROM calls")
        db(urls, "INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, status, synced_at)"
                 " VALUES (%s, 'owner@example.com', 'primary', 'x', 'connected', now() - interval '3 hours')", ws)
        check("a calendar that has not been read for 3 hours: 'Not read recently' (bad)", "Not read recently" in part(client.get(tab).text, "rt-health"))
        db(urls, "UPDATE calendar_connections SET synced_at = now() WHERE workspace_id = %s", ws)
        check("read just now: verified", "Verified: read within the last 30 minutes" in part(client.get(tab).text, "rt-health"))
        db(urls, "DELETE FROM calendar_connections")

        print("\nworkers: a task that is alive, and one that is not")
        with TestClient(app(OUTBOUND="mock"), follow_redirects=False, cookies=dict(client.cookies)) as running:
            check("the dialler is set to run and its task is alive in the dashboard", "Running (its task is alive" in part(running.get(tab).text, "rt-health"))
        with TestClient(app(OUTBOUND="mock", watch_dialer=False), follow_redirects=False, cookies=dict(client.cookies)) as stopped:
            check("set to run but no task: 'Not running'", "Not running." in part(stopped.get(tab).text, "rt-health"))
        check("off on this server: 'Not set to run', not an error", "Not set to run on this server." in part(client.get(tab).text, "rt-health"))

        print("\nsecrets, and nothing an agent report should not hold")
        beat(urls, uuid.uuid4(), cfg, build="abc")
        text, body = client.get(tab).text, client.get(js).text
        env_values = list(MARKS.values())
        check("no key or secret value is on the page or in the JSON (each was set to a marker)",
              not any(m in text or m in body for m in env_values))
        check("no host, no pid, no connection string, no 'password'", "internal-host" not in text + body and "4242" not in text + body
              and "postgresql://" not in text + body and "password" not in (text + body).lower())
        db(urls, "DELETE FROM agent_instances")
        evil = {"v": 1, "llm": {"provider": "groq", "model": "gpt", "leak": "TOPSECRETVALUE"}, "environ": {"GROQ_API_KEY": "gsk_LEAKEDKEY"}}
        other_id = uuid.uuid4()
        db(urls, "INSERT INTO agent_instances (instance_id, started_at, config) VALUES (%s, now(), %s::jsonb)", other_id, json.dumps(evil))
        serve(urls, ws, eid, other_id, v2)
        text, body = client.get(tab).text, client.get(js).text
        check("a bad report put straight into the table (past the database function) is not shown: not a word of it",
              "TOPSECRETVALUE" not in text + body and "gsk_LEAKEDKEY" not in text + body and "environ" not in (text + body).lower().replace("environment", ""))
        check("  its phone model is Unknown, the page still renders", "Unknown" in row(text, "model-phone"))
        db(urls, "UPDATE agent_instances SET config = %s::jsonb", json.dumps({"v": 1, "llm": {"provider": "groq", "model": "gpt", "leak": "ONLYUNKNOWNFIELD"}}))
        check("an unknown field inside a known section is dropped, the rest shown",
              "ONLYUNKNOWNFIELD" not in client.get(tab).text and "gpt" in row(client.get(tab).text, "model-phone"))
        clear(urls)

        print("\nreports that cannot be read")
        beat(urls, uuid.uuid4(), cfg)
        db(urls, "REVOKE EXECUTE ON FUNCTION runtime_platform(integer) FROM callvilo_dashboard")
        r = client.get(tab)
        check("the page still renders, says the reports are unavailable, and the rest is there",
              r.status_code == 200 and "Runtime reports unavailable." in r.text and 'id="rt-models"' in r.text
              and "Unknown" in row(r.text, "model-phone"), r.status_code)
        check("health says the status is not verified, not that the agent is down", "The reports could not be read just now" in part(r.text, "rt-health"))
        check("the JSON too", client.get(js).json()["banner"]["key"] == "unavailable")
        db(urls, "GRANT EXECUTE ON FUNCTION runtime_platform(integer) TO callvilo_dashboard")
        clear(urls)

        print("\nRUNTIME_TAB off")
        with TestClient(app(RUNTIME_TAB="0"), follow_redirects=False, cookies=dict(client.cookies)) as off:
            text = off.get(page + "?tab=overview").text
            check("no Runtime tab; Tools & Actions still there", "?tab=runtime" not in text and "?tab=actions" in text)
            r = off.get(tab)
            check("?tab=runtime goes to Overview, once (no redirect loop)", r.status_code == 303 and "tab=overview" in r.headers["location"], r.headers.get("location"))
            check("the JSON is a 404", off.get(js).status_code == 404)
        owner = dict(client.cookies)

    print("\na viewer")
    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000072') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, viewer)
    beat(urls, a, cfg)
    serve(urls, ws, eid, a, version[0])
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000072")
        r = client.get(tab)
        section = r.text[r.text.find('id="rt-banner"'):r.text.find("</section>", r.text.find('id="rt-health"'))]
        check("opens for a viewer", r.status_code == 200 and "What Asha runs on" in r.text, r.status_code)
        check("  and offers nothing to change: no form, button or input in it", not re.search(r"<(form|button|input|select|textarea)\b", section), re.findall(r"<(?:form|button|input|select)\b", section)[:3])
        check("  the JSON is the same for a viewer, no-store", client.get(js).status_code == 200 and client.get(js).headers["cache-control"] == "no-store")
        check("  and it is not editable: a POST to the tab's URL is refused", client.post(tab).status_code in (403, 405))

    print("\nsomeone from another business")
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000073")
        mine = hire(client, urls)  # their own employee, in their own workspace
        check("a 404 for Asha's Runtime tab and JSON, and for a made-up id",
              client.get(tab).status_code == 404 and client.get(js).status_code == 404 and client.get("/employees/not-an-id?tab=runtime").status_code == 404)
        beat(urls, uuid.uuid4(), real_report(llm={"model": "unrelated-agent-model"}), build="other-agents-build")
        text = client.get(f"/employees/{mine}?tab=runtime").text
        check("their own Runtime tab shows nothing of Asha's agents (the instances serve Asha's employee, not theirs)",
              'id="instances-none"' in text and "Agent A" not in text and "d2f5529" not in text and "other-agents-build" not in text, part(text, "rt-instances"))
        check("  it is their own employee's page, and the platform's model rows are there (one server, the same for everyone)",
              "What Asha runs on" in text and 'id="model-phone"' in text)
    with TestClient(app(), follow_redirects=False) as client:
        check("signed out: the JSON is 401", client.get(js).status_code == 401)

    print("\nthe other tabs are untouched")
    with TestClient(app(), follow_redirects=False, cookies=owner) as client:
        for key in ("overview", "knowledge", "instructions", "behaviour", "versions", "calls"):
            r = client.get(f"{page}?tab={key}")
            check(f"the {key} tab still opens", r.status_code == 200, r.status_code)


def main() -> None:
    pure_tests()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
