"""The Tools & Actions Inventory (Phase 2a of the runtime and tools work; dashboard/tools.py over voice_agent/capabilities/), over HTTP
against a throwaway database. Covered:

- availability is worked out from live state and is never assumed: with nothing reporting and everything off, no capability is "On";
  "Always on" and "Runs when used" are said only for what the registry marks (the code has no switch / it needs a person);
- each rule kind: the Actions tab's own states (answering, call-backs, ...), the phone agent's report (flags, values, search, fresh or
  not), this server's settings (a switch, "=value", test mode), the workspace's Pipeline switch, an integration;
- the view: all eight kinds, every registered capability once, administrative ones grouped by area, the 14 operations that are not in the
  Activity log together, web_search carrying the real schema, a detail page per capability, JSON for the whole or one;
- the existing Actions tab is exactly what it was without ?view= (and with TOOLS_TAB off), and ?tab=actions still works;
- who may see it: a viewer (read-only, no form), another business (404, page and JSON), signed out (401); two businesses with different
  switches see different availability; no secret, no host, no connection string anywhere.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_tools_tab.py
"""

import html
import json
import os
import re
import tempfile
import uuid
import warnings
from pathlib import Path

os.environ.update(SARVAM_API_KEY="x", GROQ_API_KEY="y", CARTESIA_API_KEY="z")

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from call_fakes import LOG  # noqa: E402,F401
import exotel_app  # noqa: E402
from dashboard import tools  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_knowledge import hire  # noqa: E402
from voice_agent import capabilities as caps  # noqa: E402
from voice_agent.agent_db import AgentDbSettings  # noqa: E402
from voice_agent.capabilities import REGISTRY  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.search import SEARCH_TOOL  # noqa: E402

failures = 0
MARKS = {"SARVAM_API_KEY": "SARVAMTOOLSMARK1", "CARTESIA_API_KEY": "CARTESIATOOLSMARK2", "RAZORPAY_KEY_SECRET": "RAZORSECRETTOOLS3",
         "RAZORPAY_KEY_ID": "rzp_test_TOOLSID4"}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cur = admin.execute(sql, args)
        return cur.fetchall() if cur.description else []


def state_of(data: dict, capability_id: str) -> dict:
    for c in data["categories"]:
        for s in c["sections"]:
            for e in s["entries"]:
                if e["id"] == capability_id:
                    return e["availability"]
    raise KeyError(capability_id)


def real_report(**overrides) -> dict:
    cfg = exotel_app.runtime_config(load_settings(), AgentDbSettings())
    for key, value in overrides.items():
        cfg[key] = {**cfg[key], **value} if isinstance(cfg.get(key), dict) and isinstance(value, dict) else value
    return cfg


def beat(urls, instance, cfg):
    with psycopg.connect(urls.agent, autocommit=True) as conn:
        conn.execute("SELECT runtime_heartbeat(%s::uuid, 'internal-host', 4242, 'b', now(), %s::jsonb)", (instance, json.dumps(cfg)))


def rule_tests() -> None:
    print("availability: each rule, from live state")
    off = settings("postgresql://x@127.0.0.1/none", WHATSAPP="off", OUTBOUND="off", CREDITS="0", CALLS_OUT="0", CAMPAIGNS="0", NUMBERS="0",
                   TEST_CALLS="0", AUTO_RELEASE="off", ASSISTANT="off")

    def ctx(**kw):
        d = dict(settings=off, act=None, report=None, report_fresh=False, pipeline_on=None)
        d.update(kw)
        return tools.Context(d["settings"], d["act"], d["report"], d["report_fresh"], d["pipeline_on"])

    def cap(rule: str):
        return caps.Capability(id="agent.x", name="x", summary="x", category="agent_action", execution="internal", initiated_by="a", executed_by="b",
                               handlers=("py:exotel_app:LoopbackCall.hang_up",), result_source="r", tracking="none", availability=rule)

    state = lambda rule, **kw: tools.availability(cap(rule), ctx(**kw))  # noqa: E731
    check("always: 'Always on', said as a fact about the code, not as a switch", state("always")["state"] == "always")
    check("on_demand: 'Runs when used', not 'On'", state("on_demand")["state"] == "on_demand")
    check("operator: 'Run by an operator'", state("operator")["state"] == "operator")
    check("unknown is Unknown", state("unknown")["state"] == "unknown")
    check("a rule that does not exist is Unknown, never On", state("setting:no_such_thing")["state"] == "unknown" and "no setting" in state("setting:no_such_thing")["why"])
    report = {"flags": {"goal_checklist": True, "caller_memory": False}, "search": {"configured": True}, "calls": {"max_minutes": 0, "nudge_after_s": 8.0},
              "db": {"credits": True, "routing": False}}
    check("agent_flag with no report: Unknown (no guessing)", state("agent_flag:goal_checklist")["state"] == "unknown")
    check("agent_flag, fresh report, true: On; false: Off", state("agent_flag:goal_checklist", report=report, report_fresh=True)["state"] == "on"
          and state("agent_flag:caller_memory", report=report, report_fresh=True)["state"] == "off")
    stale = state("agent_flag:goal_checklist", report=report, report_fresh=False)
    check("agent_flag from a stale report: the value, with 'not reporting now' said", stale["state"] == "on" and "not reporting now" in stale["why"], stale)
    check("agent_flag the report does not name: Unknown", state("agent_flag:wat", report=report, report_fresh=True)["state"] == "unknown")
    check("agent_value: a limit of 0 is Off; a true database feature On; a missing value Unknown", state("agent_value:calls.max_minutes", report=report, report_fresh=True)["state"] == "off"
          and state("agent_value:db.credits", report=report, report_fresh=True)["state"] == "on" and state("agent_value:db.nothing", report=report, report_fresh=True)["state"] == "unknown")
    check("agent_search: configured is On, not configured is Off", state("agent_search", report=report, report_fresh=True)["state"] == "on"
          and state("agent_search", report={"search": {"configured": False}}, report_fresh=True)["state"] == "off")
    check("agent_reporting: On only while an agent is reporting", state("agent_reporting", report=report, report_fresh=True)["state"] == "on"
          and state("agent_reporting", report=report, report_fresh=False)["state"] == "off")
    live = settings("postgresql://x@127.0.0.1/none", OUTBOUND="mock", WHATSAPP="mock", CREDITS="1", AUTO_RELEASE="alert")
    check("setting: a real switch On, off Off", tools.availability(cap("setting:credits_on"), ctx(settings=live))["state"] == "on"
          and tools.availability(cap("setting:credits_on"), ctx())["state"] == "off")
    check("setting: mock mode is 'On (test mode)', never plain On", tools.availability(cap("setting:whatsapp"), ctx(settings=live))["state"] == "test")
    check("setting with =value: equal is On, otherwise Off", tools.availability(cap("setting:whatsapp=mock"), ctx(settings=live))["state"] == "on"
          and tools.availability(cap("setting:whatsapp=mock"), ctx())["state"] == "off")
    check("setting 'off' as a string is Off; a mode that is not off or mock (here auto_release 'alert') is On",
          tools.availability(cap("setting:outbound"), ctx())["state"] == "off" and tools.availability(cap("setting:auto_release"), ctx(settings=live))["state"] == "on")
    check("workspace:pipeline: On, Off, and Unknown when it could not be read", state("workspace:pipeline", pipeline_on=True)["state"] == "on"
          and state("workspace:pipeline", pipeline_on=False)["state"] == "off" and state("workspace:pipeline", pipeline_on=None)["state"] == "unknown")
    act = {"actions": [{"key": "callbacks", "title": "AI callbacks", "state": "blocked", "why": "Credit is below ₹50"}, {"key": "answer", "title": "Answering", "state": "on", "why": ""},
                       {"key": "campaigns", "title": "Campaign calls", "state": "server", "why": "Not on this server"}],
           "integrations": [{"key": "calendar", "name": "Google Calendar", "state": "ok", "text": "Connected"}, {"key": "line", "name": "Phone line", "state": "warn", "text": "No number"}]}
    check("action: the Actions tab's own state is followed, with its reason (blocked says why)", state("action:callbacks", act=act)["state"] == "blocked"
          and "Credit is below" in state("action:callbacks", act=act)["why"] and state("action:answer", act=act)["state"] == "on"
          and state("action:campaigns", act=act)["state"] == "server")
    check("action the Actions tab does not report: Unknown", state("action:message", act=act)["state"] == "unknown")
    check("integration: connected On, a warning Can't run, absent Off", state("integration:calendar", act=act)["state"] == "on"
          and state("integration:line", act=act)["state"] == "blocked" and state("integration:sheet", act=act)["state"] == "off")

    print("\nnothing is shown as On without live evidence")
    empty = ctx()
    states = {}
    for c in caps.ENTRIES:
        states[c.id] = tools.availability(c, empty)
    check("with nothing reporting, no act view and everything off, not one capability of the registry is 'On'",
          not [i for i, a in states.items() if a["state"] in ("on", "test")], [i for i, a in states.items() if a["state"] in ("on", "test")][:5])
    check("every rule in the registry evaluates: none says 'no rule' or 'no setting' (a typo in a rule would show here)",
          not [i for i, a in states.items() if "No rule" in a["why"] or "has no setting" in a["why"]], [i for i, a in states.items() if "No rule" in a["why"] or "has no setting" in a["why"]][:5])
    check("'Always on' is said only for entries the registry marks always", {i for i, a in states.items() if a["state"] == "always"} == {c.id for c in caps.ENTRIES if c.availability == "always"})
    check("an agent-dependent entry is Unknown, not Off, when no agent has reported",
          states["agent.goals_refresh"]["state"] == "unknown" and states["agent.caller_memory"]["state"] == "unknown" and states["model.web_search"]["state"] == "unknown")


def flow(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(**extra):
        env = {"ASSISTANT": "fake", "CLIPS_DIR": str(clips_dir), "GREETING_CLIPS": "fake", "NUMBERS": "0", "HIRE_V2": "1", "NUMBER_REQUESTS": "0",
               "RUNTIME_TAB": "1", "TOOLS_TAB": "1", "OUTBOUND": "mock", "WHATSAPP": "off", "CREDITS": "1", **MARKS, **extra}
        return create_app(settings(urls.dashboard, **env), sender=sender, fetch=fixture_fetch)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000091")
        eid = hire(client, urls)
        ws = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        base, inv = f"/employees/{eid}?tab=actions", f"/employees/{eid}?tab=actions&view=inventory"
        js = f"/employees/{eid}/tools.json"

        print("\nthe Actions tab is what it was")
        r = client.get(base)
        check("?tab=actions opens as before, with the Actions content", r.status_code == 200 and 'id="act-title"' in r.text and 'id="action-answer"' in r.text, r.status_code)
        check("it gains two plain links: What it does, and Inventory", 'class="tl-pill is-on"' in r.text and "view=inventory" in r.text)
        check("?tab=tools (the alias) still reaches it", client.get(f"/employees/{eid}?tab=tools").status_code == 200)

        print("\nthe Inventory")
        r = client.get(inv)
        text = r.text
        check("opens, and is not cached", r.status_code == 200 and "no-store" in r.headers.get("cache-control", "") and 'id="tl-title"' in text, r.status_code)
        check("all eight kinds, each a section of its own", all(f'id="cat-{c}"' in text for c in caps.CATEGORIES), [c for c in caps.CATEGORIES if f'id="cat-{c}"' not in text])
        ids = re.findall(r'id="cap-([a-z0-9_-]+)"', text)
        check(f"every registered capability appears once ({len(REGISTRY)})", len(ids) == len(REGISTRY) == len(set(ids)), (len(ids), len(REGISTRY)))
        data = client.get(js).json()
        check("the JSON has the same eight kinds in order, the total, and no capability twice",
              [c["key"] for c in data["categories"]] == list(caps.CATEGORIES) and data["total"] == len(REGISTRY)
              and sum(len(s["entries"]) for c in data["categories"] for s in c["sections"]) == len(REGISTRY))
        check("web_search is the only AI-callable tool", [e["id"] for c in data["categories"] if c["key"] == "model_tool" for s in c["sections"] for e in s["entries"]] == ["model.web_search"])
        admin = next(c for c in data["categories"] if c["key"] == "admin_action")
        check("administrative operations are grouped by area (collapsed), the ones not in the Activity log together at the end",
              len(admin["sections"]) > 10 and admin["sections"][-1]["key"] == "unaudited" and len(admin["sections"][-1]["entries"]) == 14
              and 'class="tl-group"' in text and 'id="group-unaudited"' in text)
        check("the explanation says 'Unknown', 'Always on' and 'Runs when used' mean something and that nothing here changes anything",
              "Unknown" in text and "Always on" in text and "Runs when used" in text and "Nothing here changes anything" in text)
        check("an entry that is a worker says it is a worker's, not a tool's: the kinds keep their own explanation",
              "Functions the language model can ask for" in part(text, "cat-model_tool") and "Loops and tasks that run in the background" in part(text, "cat-worker_action"))

        print("\nright now, from live state")
        a = state_of(data, "agent.goals_refresh")
        check("no agent has reported: what depends on the agent's settings is Unknown, not On", a["state"] == "unknown" and state_of(data, "model.web_search")["state"] == "unknown", a)
        check("the page says why (no agent has reported, see the Runtime tab)", "No phone agent has reported" in text)
        check("the dialler follows this server's OUTBOUND (mock here): On in test mode; WhatsApp replies Off (WHATSAPP is off in this app)",
              state_of(data, "worker.dialer")["state"] == "test" and state_of(data, "worker.whatsapp_replies")["state"] == "off", (state_of(data, "worker.dialer"), state_of(data, "worker.whatsapp_replies")))
        check("call-backs follow the Actions tab: Off until switched on", state_of(data, "schedule.callback_at_agreed_time")["state"] == "off")
        check("the Pipeline's worker follows the workspace's switch", state_of(data, "worker.pipeline")["state"] in ("on", "off"))
        check("something with no switch says so: the silence nudge is Always on; a booking step the agent has not reported is Unknown",
              state_of(data, "agent.silence_nudge")["state"] == "always" and state_of(data, "agent.free_times")["state"] == "unknown")
        check("an operator-only action is 'Run by an operator', with no button implied", state_of(data, "admin.employee.imported")["state"] == "operator")

        print("\nan agent reports (the same report the agent builds), and a switch is flipped")
        agent = uuid.uuid4()
        cfg = real_report(flags={"goal_checklist": False, "caller_memory": True})
        beat(urls, agent, cfg)
        data = client.get(js).json()
        check("goal extraction is Off (the agent says so), caller memory On, web search follows the agent's key",
              state_of(data, "agent.goals_refresh")["state"] == "off" and state_of(data, "agent.caller_memory")["state"] == "on"
              and state_of(data, "model.web_search")["state"] == ("on" if cfg["search"]["configured"] else "off"), state_of(data, "agent.goals_refresh"))
        check("the agent's own limits: the call-length limit follows its report", state_of(data, "agent.max_length")["state"] == "on")
        check("the page no longer says no agent has reported", "No phone agent has reported" not in client.get(inv).text)
        db(urls, "UPDATE agent_instances SET last_seen = now() - interval '1 hour'")
        stale = state_of(client.get(js).json(), "agent.caller_memory")
        check("when the agent goes quiet the last value is shown, with that said", stale["state"] == "on" and "not reporting now" in stale["why"], stale)
        db(urls, "DELETE FROM agent_instances")

        print("\ncall-backs follow the Actions tab as its own states change")
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090091', %s)", ws, eid)
        db(urls, "INSERT INTO callout_settings (workspace_id, callbacks_on, on_since) VALUES (%s, true, now()) ON CONFLICT (workspace_id) DO UPDATE SET callbacks_on = true, on_since = now()", ws)
        s = state_of(client.get(js).json(), "schedule.callback_at_agreed_time")
        check("on, but no credit: Can't run, with the Actions tab's reason", s["state"] == "blocked" and "Credit is below" in s["why"], s)
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor, note) VALUES (%s, 'adjustment', 50000, 'admin', 'test')", ws)
        check("with credit: On", state_of(client.get(js).json(), "schedule.callback_at_agreed_time")["state"] == "on")
        db(urls, "UPDATE workspaces SET pipeline = true WHERE id = %s", ws)
        check("the Pipeline's worker is On when the workspace's Pipeline is on, Off when it is off",
              state_of(client.get(js).json(), "worker.pipeline")["state"] == "on"
              and (db(urls, "UPDATE workspaces SET pipeline = false WHERE id = %s RETURNING 1", ws) and state_of(client.get(js).json(), "worker.pipeline")["state"] == "off"))
        db(urls, "UPDATE workspaces SET pipeline = true WHERE id = %s", ws)

        print("\none capability in full")
        r = client.get(f"/employees/{eid}?tab=actions&view=detail&id=model.web_search")
        t = r.text
        check("web_search: its detail page opens, with who starts it, where it runs, the limits and where it lives in the code",
              r.status_code == 200 and "the language model" in t and "CallSearch" in t and "3.0 s" in t and "voice_agent.search:CallSearch.run" in t, r.status_code)
        shown = html.unescape(part(t, "tool-schema"))  # what a browser shows: the page escapes quotes
        check("it shows the real function schema the model is offered (the same JSON as the object the agent sends)",
              '"name": "web_search"' in shown and '"required"' in shown and json.loads(shown[shown.index("{"):shown.rindex("}") + 1]) == SEARCH_TOOL)
        check("it says the permission basis is reading the code, not a test; a model tool says nobody's permission is involved",
              "Not started by a person" in part(t, "tool-permission"))
        check("it says where it is recorded today and does not invent a last run", "There is no separate execution history yet" in part(t, "tool-tracking") and "Last run" not in t)
        check("it says plainly when related records cannot be joined (no guessing)", "Not available: there is no shared id" in part(t, "tool-correlation"))
        t2 = client.get(f"/employees/{eid}?tab=actions&view=detail&id=worker.dialer").text
        check("a worker with a real shared id says what it is: outbound_calls.id", "outbound_calls.id" in part(t2, "tool-correlation"))
        check("a control link is filled in for this employee, and a server-managed one says so", "{employee_id}" not in client.get(
            f"/employees/{eid}?tab=actions&view=detail&id=agent.free_times").text and "Managed by server configuration" in client.get(
            f"/employees/{eid}?tab=actions&view=detail&id=agent.max_length").text)
        t3 = client.get(f"/employees/{eid}?tab=actions&view=detail&id=app.add_calendar_event").text
        check("a known gap is shown on the detail page, in words", "Implemented, with known gaps" in t3 and "added at Google before" in t3)
        check("an unknown capability id is a 404", client.get(f"/employees/{eid}?tab=actions&view=detail&id=nope.nothing").status_code == 404)
        one = client.get(f"{js}?id=worker.dialer").json()
        check("the JSON for one capability carries its handlers and where it lives", one["capability"]["id"] == "worker.dialer"
              and any(h["kind"] == "task" and h["target"] == "dialer" for h in one["capability"]["handlers"]))
        check("an unknown id in the JSON is a 404", client.get(f"{js}?id=nope.nothing").status_code == 404)

        print("\nsecrets")
        body = client.get(js).text + client.get(inv).text + t + t2
        check("no key or secret is on the page or in the JSON (each was set to a marker)", not any(m in body for m in MARKS.values()))
        check("no connection string, host, or pid", "postgresql://" not in body and "internal-host" not in body and "4242" not in body)

        print("\nTOOLS_TAB off")
        with TestClient(app(TOOLS_TAB="0"), follow_redirects=False, cookies=dict(client.cookies)) as off:
            r = off.get(inv)
            check("?view=inventory is ignored: the tab is exactly the Actions content, with no new links", r.status_code == 200 and 'id="action-answer"' in r.text
                  and "tl-pill" not in r.text and 'id="tl-title"' not in r.text, r.status_code)
            check("the JSON is a 404", off.get(js).status_code == 404)
            check("a detail link is ignored too", 'id="tool-detail"' not in off.get(f"/employees/{eid}?tab=actions&view=detail&id=model.web_search").text)
        owner = dict(client.cookies)

    print("\na viewer")
    viewer = db(urls, "INSERT INTO users (phone) VALUES ('+919800000092') RETURNING id")[0][0]
    db(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, viewer)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000092")
        r = client.get(inv)
        section = r.text[r.text.find('id="tl-summary"'):r.text.rfind("</section>")]
        check("a viewer sees the inventory", r.status_code == 200 and 'id="tl-title"' in r.text, r.status_code)
        check("  and nothing in it can change anything: no form, button, input or select", not re.search(r"<(form|button|input|select|textarea)\b", section),
              re.findall(r"<(?:form|button|input|select)\b", section)[:3])
        check("  the JSON, and one capability's JSON, are the same for a viewer", client.get(js).status_code == 200 and client.get(f"{js}?id=worker.dialer").status_code == 200)
        check("  a POST to the tab is refused", client.post(inv).status_code in (403, 405))

    print("\nsomeone from another business")
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000093")
        mine = hire(client, urls)
        check("a 404 for Asha's inventory, a capability's detail, and the JSON; and for a made-up id",
              client.get(inv).status_code == 404 and client.get(f"{inv}&id=x").status_code == 404 and client.get(js).status_code == 404
              and client.get(f"{js}?id=worker.dialer").status_code == 404 and client.get("/employees/not-an-id/tools.json").status_code == 404)
        db(urls, "UPDATE workspaces SET pipeline = false WHERE id <> %s", ws)
        mine_js = client.get(f"/employees/{mine}/tools.json").json()
        check("their own inventory is theirs: the same registry, but availability from THEIR workspace (their Pipeline is off, Asha's is on)",
              state_of(mine_js, "worker.pipeline")["state"] == "off" and mine_js["employee"]["id"] == mine and
              state_of(TestClient(app(), cookies=owner, follow_redirects=False).__enter__().get(js).json(), "worker.pipeline")["state"] == "on")
        check("their JSON names their employee only, never Asha's", str(eid) not in json.dumps(mine_js))
    with TestClient(app(), follow_redirects=False) as client:
        check("signed out: the JSON is a 401", client.get(js).status_code == 401)


def part(text: str, element_id: str) -> str:
    start = text.find(f'id="{element_id}"')
    return "" if start < 0 else text[start:text.find("</section>", start) if element_id.startswith("cat-") else text.find("</dd>", start)]


def main() -> None:
    rule_tests()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        flow(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
