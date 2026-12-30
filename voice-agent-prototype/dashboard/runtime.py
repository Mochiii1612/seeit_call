"""The employee page's Runtime tab: what the AI employee actually runs on, and whether the dashboard and the
agent agree (Phase 1 of the runtime and tools work, 30 Dec 2026).

    view = await runtime.view(db, session, employee_id, settings, unpublished=..., workers=...)

Nothing here is a setting you can change: it reports. Where a value comes from decides how it is shown:

  * the phone agent runs in another process, so it reports itself (voice_agent/runtime_report.py, migrations/0080):
    the model for phone calls, post-call notes and the goals check, its flags, STT, TTS and search settings. Every
    report is checked again here before it is shown (clean()): a name or value that is not on the allow-list is
    dropped, never displayed;
  * WhatsApp and the employee assistant run in THIS process: their model comes from the same constants the
    running objects were built with (whatsapp_brain.describe, assistant.describe);
  * the version rows are the employee's own: published (employee_versions), draft (what the employee row holds
    now), and SERVED (agent_serving, written by the router when it loads a version) are three different things
    and are shown separately. Publishing, or loaded_at, is never taken as proof that an agent serves a version;
  * health is shown only where something reliable exists: this page's own queries, the agent's reports, whether
    the dashboard's own worker tasks are alive, the calendar's last read. Everything else says "Status not
    verified" and why.

What a business may see of the agents: the platform's one configuration (runtime_platform(): no instance id, no
count) and the instances that serve THIS employee (runtime_instances(employee): the database returns nothing for
another business's employee). Host and pid are not readable by the dashboard role at all.

Instance states (judged on the database's clock, FRESH seconds, RUNTIME_FRESH_S, default 180):
  running     not stopped, reported within FRESH seconds
  stopped     it recorded a clean shutdown
  quiet       not reporting, but its router still notes serving this employee: the agent runs, its reports do not
  lost        not reporting, no clean stop, and nothing newer: it went away unexpectedly
A "stopped", "quiet" or "lost" instance is never counted as serving anything. Neither is a running one whose router
has stopped confirming it serves this employee (SERVING_FRESH_S): the employee was paused, its number moved, or the
agent no longer loads it. A serving record is evidence only while it keeps being renewed.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from dashboard import catalogue, whatsapp_brain
from dashboard import assistant as assistant_module
from dashboard.config import DashboardSettings
from dashboard.db import Database
import psycopg

from voice_agent import runtime_report
from voice_agent.llm import DEFAULT_MODELS, DEFAULT_TEMPERATURES

log = logging.getLogger(__name__)
SCHEMA = 1
GRACE_S = 120  # a version published this long ago should be served (a publish reaches the agent in seconds)
FAILURES_HOURS = 24
CALENDAR_STALE_MIN = 30  # voice_agent/booking.py STALE_MINUTES: a calendar not read for this long is not trusted

# Flag and setting states.
ON, OFF, NOT_CONFIGURED, NOT_AVAILABLE, UNKNOWN = "on", "off", "not_configured", "not_available", "unknown"
STATE_TEXT = {ON: "Enabled", OFF: "Disabled", NOT_CONFIGURED: "Not configured", NOT_AVAILABLE: "Not available",
              UNKNOWN: "Unknown"}

MANAGED = "Managed by server configuration."
PROTECTED = "Protected runtime configuration."

# What each agent flag is called and does, in the owner's words. A flag the agent reports that is not here is
# not shown (the allow-list is the agent's, the wording is ours).
AGENT_FLAGS = {
    "goal_checklist": ("Goal extraction", "Works out what the caller has already told it, every few seconds, so it does not ask again."),
    "caller_memory": ("Caller memory", "Greets a returning caller with what the business already knows about them."),
    "repeat_answers": ("Repeat-answer guard", "Does not say the same answer twice in a call."),
    "no_repeats": ("Repeat-question guard", "Does not ask again what the caller just answered or put off."),
    "read_back": ("Read-back of details", "Reads a name or number back before keeping it."),
    "wait_for_rest": ("Half-sentence wait", "Waits a moment when the caller stops in the middle of a sentence."),
    "yes_answers": ("Telugu yes as an answer", "Treats a short yes as the answer to the question it just asked."),
    "hold_language": ("Hold the chosen language", "Keeps a language the caller asked for against Latin-letter text."),
    "follow_caller": ("Follow the caller's language", "Switches to the language the caller is speaking."),
    "spoken_times": ("Times in words", "Says am/pm times in English words."),
    "spoken_examples": ("Spoken examples", "Uses example lines in the caller's language."),
    "keyterm_swaps": ("Key-word corrections", "Fixes known mis-hearings of the business's own words."),
    "stt_keyterms": ("Speech key terms", "Tells speech recognition the business name and areas."),
    "stt_finals": ("Fuller final transcripts", "Asks speech recognition for fuller final transcripts."),
    "noisy_line": ("Noisy-line handling", "Treats echo and line noise more carefully when the caller talks over it."),
    "booking": ("Offer free times", "Offers callers only the times free on the owner's calendar."),
    "book_on_call": ("Book on the call", "Books the agreed time during the call."),
    "do_not_call": ("Do-not-call from the call", "Notes a caller who asks not to be called."),
    "callback_times": ("Call-back times", "Works out the call-back time the caller agreed."),
    "agreed_only": ("Agreed times only", "Records a call-back only when the caller agreed to it."),
    "whole_facts": ("Whole facts", "Gives the AI whole facts, not clipped passages."),
    "live_lines": ("Live lines", "Uses recorded lines of the business where it has them."),
}

# The model rows the page always shows, in this order.
PURPOSES = (("phone", "Phone calls"), ("whatsapp", "WhatsApp"), ("assistant", "Employee assistant"),
            ("post_call", "Post-call processing"), ("goals", "Goal extraction (during a call)"))

# Allowed fields of each reported section, with their kind: str, int, float, bool, or a tuple of allowed words.
SECTIONS: dict[str, dict] = {
    "llm": {"provider": ("groq", "sarvam"), "model": str, "temperature": float, "max_tokens": int, "reasoning": str},
    "post_call": {"provider": ("groq", "sarvam"), "model": str, "temperature": float, "max_tokens": int,
                  "max_tokens_notes": int},
    "goals": {"enabled": bool, "provider": ("groq", "sarvam"), "model": str, "temperature": float, "refresh_s": float},
    "stt": {"provider": ("sarvam",), "model": str, "silence_ms": int},
    "tts": {"default_backend": ("cartesia", "sarvam"), "pauses_cartesia": str, "pauses_sarvam": str},
    "telephony": {"vobiz_audio": str, "sample_rate_hz": int},
    "search": {"configured": bool, "per_call": int, "timeout_s": float, "max_snippets": int},
    "calls": {"max_minutes": float, "nudge_after_s": float, "nudges_before_goodbye": int, "empty_reply_tries": int,
              "max_sentences": int},
    "db": {"calls_to_pg": bool, "routing": bool, "credits": bool},
}


# ------------------------------------------------------------------ a report, checked again

def clean(config) -> dict | None:
    """The report as the page may show it: None if it fails the allow-list check (nothing of it is shown), else
    only the known sections and fields with the right kind of value; anything else is dropped."""
    if not isinstance(config, dict):
        return None
    try:
        runtime_report.check_config(config)
    except runtime_report.UnsafeReport:
        return None
    out: dict = {}
    for section, fields in SECTIONS.items():
        got = config.get(section)
        if not isinstance(got, dict):
            continue
        kept = {}
        for name, kind in fields.items():
            value = got.get(name)
            if isinstance(kind, tuple):
                ok = isinstance(value, str) and value in kind
            elif kind is bool:
                ok = isinstance(value, bool)
            elif kind is int:
                ok = isinstance(value, int) and not isinstance(value, bool)
            elif kind is float:
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                ok = isinstance(value, str) and len(value) <= runtime_report.MAX_STRING
            if ok:
                kept[name] = value
        out[section] = kept
    flags = config.get("flags")
    out["flags"] = {k: v for k, v in (flags or {}).items() if k in runtime_report.FLAG_NAMES and isinstance(v, bool)} \
        if isinstance(flags, dict) else {}
    return out


# ------------------------------------------------------------------ instances

def instance_state(row: dict, fresh_s: int) -> tuple[str, str]:
    """(key, words) for one instance row, on the database's clock. See the module docstring."""
    now = row["db_now"]
    age = (now - row["last_seen"]).total_seconds()
    if row["stopped_at"] is not None:
        return "stopped", "Stopped cleanly"
    if age <= fresh_s:
        return "running", "Running and reporting"
    confirmed = row.get("confirmed_at")
    if confirmed is not None and confirmed > row["last_seen"] \
            and (now - confirmed).total_seconds() <= runtime_report.SERVING_FRESH_S:
        return "quiet", "Running, but not reporting"
    return "lost", "Disconnected unexpectedly (no stop was recorded)"


def instances_of(rows: list[dict], fresh_s: int, live_version_id, versions: dict) -> list[dict]:
    """The instances serving this employee, labelled Agent A, B... in the order they started, each with its state.
    Instances silent for more than STALE_DAYS are left out (the database keeps them 7 days)."""
    out = []
    for index, row in enumerate(sorted(rows, key=lambda r: r["started_at"])):
        key, words = instance_state(row, fresh_s)
        silent_s = (row["db_now"] - row["last_seen"]).total_seconds()
        if key != "running" and silent_s > runtime_report.STALE_DAYS * 86400:
            continue
        active = key in ("running", "quiet")
        confirmed_s = (row["db_now"] - row["confirmed_at"]).total_seconds() if row["confirmed_at"] else None
        # Serving is a fact only while the router keeps confirming it, and only for an agent that is running.
        serving_current = bool(active and confirmed_s is not None and confirmed_s <= runtime_report.SERVING_FRESH_S)
        out.append({
            "label": f"Agent {chr(ord('A') + index)}" if index < 26 else f"Agent {index + 1}", "state": key,
            "state_text": words, "active": active, "build": row["build"] or "", "started_at": row["started_at"],
            "last_seen": row["last_seen"], "stopped_at": row["stopped_at"], "confirmed_at": row["confirmed_at"],
            "serving_current": serving_current,
            "serving_version": versions.get(row["version_id"]),
            "serving_is_published": row["version_id"] == live_version_id, "serving_since": row["loaded_at"],
            "config": clean(row["config"]),
        })
    return out


# ------------------------------------------------------------------ what the page shows

def _model_row(key: str, title: str, *, provider="", model="", temperature=None, max_tokens=None, source="", note="",
               state=ON, extra: str = "") -> dict:
    return {"key": key, "title": title, "provider": provider, "model": model, "temperature": temperature,
            "max_tokens": max_tokens, "source": source, "note": note, "state": state, "state_text": STATE_TEXT[state],
            "extra": extra}


def _is_default(provider: str, model: str, temperature) -> tuple[bool, bool]:
    return (model == DEFAULT_MODELS.get(provider),
            temperature is not None and temperature == DEFAULT_TEMPERATURES.get(provider))


def model_rows(report: dict | None, dash: dict, stale: bool, instances: list[dict]) -> list[dict]:
    """One row per purpose: provider, model, temperature, max tokens and where the setting comes from."""
    rows = []
    agent_note = "" if not stale else "Last reported; the agent is not reporting now."
    for key, title in PURPOSES:
        if key in ("phone", "post_call", "goals"):
            part = (report or {}).get(key if key != "phone" else "llm") if report else None
            if not part:
                rows.append(_model_row(key, title, state=UNKNOWN, source="Agent server configuration",
                                       note="No agent report to read it from."))
                continue
            provider, model = part.get("provider", ""), part.get("model", "")
            model_default, temp_default = _is_default(provider, model, part.get("temperature"))
            source = "Agent environment" + (" · model is the provider's default" if model_default else " · model set by LLM_MODEL")
            if key == "post_call":
                source = "The call's own client (same provider and model as phone calls)"
            if key == "goals":
                source = "The call's own client; " + ("on" if part.get("enabled") else "switched off (GOAL_CHECKLIST)")
            row = _model_row(key, title, provider=provider, model=model, temperature=part.get("temperature"),
                             max_tokens=part.get("max_tokens"), source=source, note=agent_note,
                             state=OFF if key == "goals" and not part.get("enabled") else ON,
                             extra=(f"Reasoning: {part['reasoning']}" if part.get("reasoning") else
                                    f"With a summary: up to {part['max_tokens_notes']} tokens" if part.get("max_tokens_notes") else
                                    f"Refreshed at most every {part['refresh_s']:g} s" if part.get("refresh_s") else ""))
            if key == "phone" and not temp_default:
                row["source"] += " · temperature set by LLM_TEMPERATURE"
            # Two running agents that disagree are shown, not averaged.
            seen = {(i["config"] or {}).get("llm", {}).get("provider", "") + "/" + (i["config"] or {}).get("llm", {}).get("model", "")
                    for i in instances if i["active"] and i["config"]}
            if key == "phone" and len(seen) > 1:
                row["note"] = "Instances differ: " + "; ".join(sorted(s.strip("/") for s in seen))
                row["state"], row["state_text"] = UNKNOWN, "Instances differ"
            rows.append(row)
        else:
            rows.append(dash[key])
    return rows


def dashboard_models(settings: DashboardSettings) -> dict[str, dict]:
    """WhatsApp's and the assistant's models, from the objects' own constants (this process)."""
    out = {}
    wa = whatsapp_brain.describe(settings)
    if wa["mode"] == "sarvam":
        out["whatsapp"] = _model_row("whatsapp", "WhatsApp", provider=wa["provider"], model=wa["model"],
                                     temperature=wa["temperature"], max_tokens=wa["max_tokens"],
                                     source="Dashboard environment (WHATSAPP_AI=sarvam)"
                                            + (" · model set by ASSISTANT_MODEL" if wa["model_set"] else " · model is Sarvam's default"),
                                     note=f"{MANAGED} The lead note after a chat uses the same model.")
    else:
        out["whatsapp"] = _model_row("whatsapp", "WhatsApp", state=NOT_AVAILABLE, source="Dashboard environment (WHATSAPP_AI=fake)",
                                     note="Rules only: no model is asked, so no model is used.")
    asst = assistant_module.describe(settings.assistant, settings.assistant_model)
    if asst["mode"] == "sarvam":
        out["assistant"] = _model_row("assistant", "Employee assistant", provider=asst["provider"], model=asst["model"],
                                      temperature=asst["temperature"], max_tokens=asst["max_tokens"],
                                      source="Dashboard environment (ASSISTANT=sarvam)"
                                             + (" · model set by ASSISTANT_MODEL" if asst["model_set"] else " · model is Sarvam's default"),
                                      note=MANAGED)
    else:
        out["assistant"] = _model_row("assistant", "Employee assistant", state=NOT_AVAILABLE,
                                      source=f"Dashboard environment (ASSISTANT={asst['mode']})",
                                      note="No model is asked: " + ("rules draft the facts." if asst["mode"] == "off"
                                                                    else "a fixed test assistant answers."))
    return out


def _flag_row(key, label, what, state, *, where="Agent environment", note="", stale=False) -> dict:
    return {"key": key, "label": label, "what": what, "state": state, "state_text": STATE_TEXT[state], "where": where,
            "note": note, "stale": stale}


def flag_rows(report: dict | None, stale: bool, settings: DashboardSettings) -> dict:
    """The agent's flags (from its report) and the dashboard's own, each Enabled, Disabled, Not configured,
    Not available or Unknown."""
    agent = []
    flags = (report or {}).get("flags", {}) if report else {}
    for name, (label, what) in AGENT_FLAGS.items():
        if report is None or name not in flags:
            agent.append(_flag_row(name, label, what, UNKNOWN, note="No agent report says."))
        else:
            agent.append(_flag_row(name, label, what, ON if flags[name] else OFF, stale=stale,
                                   note="Last reported; the agent is not reporting now." if stale else ""))
    search = (report or {}).get("search") if report else None
    if search is None:
        agent.insert(0, _flag_row("search", "Web search", "Looks things up on the web when asked.", UNKNOWN,
                                  note="No agent report says."))
    elif not search.get("configured"):
        agent.insert(0, _flag_row("search", "Web search", "Looks things up on the web when asked.", NOT_CONFIGURED,
                                  note="No search key is set on the agent, so the AI is never offered the search.", stale=stale))
    else:
        agent.insert(0, _flag_row("search", "Web search", "Looks things up on the web when asked.", ON,
                                  note=f"Up to {search.get('per_call', '?')} searches a call, one a turn, "
                                       f"{search.get('timeout_s', 0):g} s each.", stale=stale))
    db = (report or {}).get("db") if report else None
    for name, label, what in (("routing", "Routing by number", "Picks the employee by the number dialled."),
                              ("calls_to_pg", "Calls to the dashboard", "Writes each call, its transcript and lead to the dashboard."),
                              ("credits", "Charging calls", "Charges each call to the workspace's credit.")):
        state = UNKNOWN if db is None or name not in db else ON if db[name] else OFF
        agent.append(_flag_row(name, label, what, state, stale=stale and state != UNKNOWN))
    mode = lambda value: {"off": OFF, "fake": OFF, "mock": ON, "live": ON}.get(value, UNKNOWN)  # noqa: E731
    dash = [
        _flag_row("whatsapp", "WhatsApp", "Chats with customers on WhatsApp.", mode(settings.whatsapp),
                  where="Dashboard environment", note={"mock": "Test mode: Meta is faked, nothing is sent.",
                                                         "live": "Live through Meta's Cloud API."}.get(settings.whatsapp, "")),
        _flag_row("outbound", "Outbound calls", "Places call-backs and campaign calls.", mode(settings.outbound),
                  where="Dashboard environment", note={"mock": "Test mode: nobody is dialled.", "live": "Live through Vobiz."}.get(settings.outbound, "")),
        _flag_row("calls_out", "Calls out page", "Call-backs, reminders and hours.", ON if settings.calls_out_on else NOT_AVAILABLE,
                  where="Dashboard environment"),
        _flag_row("campaigns", "Campaigns", "Bulk outbound campaigns.", ON if settings.campaigns_on else NOT_AVAILABLE,
                  where="Dashboard environment"),
        _flag_row("credits", "Credits", "Charges calls to credit and shows low-credit warnings.",
                  ON if settings.credits_on else OFF, where="Dashboard environment"),
        _flag_row("google", "Google Calendar", "Reads the owner's calendar for free times.",
                  ON if settings.google_enabled else NOT_CONFIGURED, where="Dashboard environment",
                  note="" if settings.google_enabled else "No Google client is set on this server."),
        _flag_row("numbers", "Numbers page", "Buying and managing phone numbers.", ON if settings.numbers_on else NOT_AVAILABLE,
                  where="Dashboard environment"),
        _flag_row("test_calls", "Test calls", "Try an employee from the browser.", ON if settings.test_calls_on else NOT_AVAILABLE,
                  where="Dashboard environment"),
    ]
    return {"agent": agent, "dashboard": dash}


WORKER_RULES = (  # (task name, label, whether this server is set to run it)
    ("dialer", "Call-back dialler", lambda s: s.outbound != "off"),
    ("whatsapp", "WhatsApp replies", lambda s: s.whatsapp != "off"),
    ("google calendar", "Google Calendar sync", lambda s: s.google_enabled),
    ("auto-release", "Number auto-release", lambda s: s.credits_on and s.auto_release != "off"),
    ("recordings retention", "Recordings retention", lambda s: s.recording_store is not None),
)


def worker_rows(settings: DashboardSettings, task_names: set[str] | None = None) -> list[dict]:
    """The dashboard's own workers: asked of this process's running tasks (a crashed task is gone from the list), so
    "running" is a fact about this process; it says nothing about what the worker's last pass did."""
    names = task_names if task_names is not None else {t.get_name() for t in asyncio.all_tasks()}
    rows = []
    for name, label, wanted in WORKER_RULES:
        if not wanted(settings):
            rows.append({"name": label, "state": "none", "text": "Not set to run on this server.", "why": ""})
        elif name in names:
            rows.append({"name": label, "state": "ok", "text": "Running (its task is alive in the dashboard).",
                         "why": "Whether its last pass worked is not checked here."})
        else:
            rows.append({"name": label, "state": "bad", "text": "Not running.",
                         "why": "Set to run on this server, but no task of this name is alive in the dashboard."})
    return rows


# ------------------------------------------------------------------ the view

def _version_info(live: dict | None, draft_pending: bool, instances: list[dict], calls: dict, now: datetime,
                  has_number: bool, employee_live: bool, any_fresh: bool) -> dict:
    """Published, draft and served, separately, and the warnings the evidence supports. A draft is never a
    warning; an instance that is not running is never counted as serving."""
    if live is None:
        return {"published": None, "draft_pending": draft_pending, "serving": [], "warnings": [], "state": "unpublished",
                "state_text": "Not published yet: nothing is in calls."}
    published = {"n": live["n"], "at": live["published_at"], "id": live["id"]}
    serving = [{"label": i["label"], "n": (i["serving_version"] or {}).get("n"), "since": i["serving_since"],
                "is_published": i["serving_is_published"], "state": i["state"]} for i in instances if i["serving_current"]]
    warnings = []
    age = (now - live["published_at"]).total_seconds()
    for item in serving:
        if not item["is_published"] and age > GRACE_S:
            warnings.append({"key": "behind", "text": f"{item['label']} serves version {item['n']}; version {live['n']} was "
                                                      f"published {_ago(age)} ago."})
    served_published = [s for s in serving if s["is_published"]]
    if employee_live and has_number and age > GRACE_S and not serving:
        if any_fresh:
            warnings.append({"key": "not_loaded", "text": f"No running agent has noted serving version {live['n']} "
                                                          f"for this employee, {_ago(age)} after it was published."})
    if calls.get("late_other"):
        late = calls["late_other"]
        warnings.append({"key": "call_used_other",
                         "text": f"A call that started {_ago((late['started_at'] - live['published_at']).total_seconds())} "
                                 f"after version {live['n']} was published still used version {late['n']}.",
                         "at": late["started_at"]})
    if employee_live and has_number and not serving and not any_fresh:
        state, text = "no_agent", "No agent is reporting, so nothing says which version is being served."
    elif not has_number:
        state, text = "no_number", "No phone number is on this employee, so no agent loads it."
    elif not employee_live:
        state, text = "paused", "Paused: calls to its number hear the closed line."
    elif warnings:
        state, text = "mismatch", "The version being served does not match the published one."
    elif served_published:
        state, text = "in_sync", f"Version {live['n']} is published and a running agent serves it."
    else:
        state, text = "waiting", f"Version {live['n']} is published; no running agent has noted serving it yet."
    return {"published": published, "draft_pending": draft_pending, "serving": serving, "warnings": warnings,
            "state": state, "state_text": text}


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} seconds"
    if seconds < 5400:
        return f"{round(seconds / 60)} minutes"
    if seconds < 172800:
        return f"{round(seconds / 3600)} hours"
    return f"{round(seconds / 86400)} days"


def _banner(platform: dict, fresh_s: int) -> dict:
    if platform.get("unavailable"):
        return {"key": "unavailable", "tone": "none", "text": "Runtime reports unavailable.",
                "why": "The dashboard could not read the agents' reports just now. Everything else on this page is current."}
    newest = platform["newest_seen"]
    if newest is None:
        return {"key": "never", "tone": "none", "text": "No agent has reported yet.",
                "why": "The agent reports once it is switched on to (RUNTIME_REPORT). Until then the settings below that "
                       "come from the agent are Unknown."}
    age = (platform["db_now"] - newest).total_seconds()
    if platform["any_fresh"]:
        return {"key": "reporting", "tone": "ok", "text": "An agent is reporting.", "at": newest, "age_s": int(age),
                "why": ""}
    return {"key": "not_reporting", "tone": "bad", "text": "Agent not reporting.", "at": newest, "age_s": int(age),
            "why": f"No agent has reported in the last {fresh_s // 60 if fresh_s % 60 == 0 else fresh_s} "
                   f"{'minutes' if fresh_s % 60 == 0 else 'seconds'}. What is shown from the agent is what it last said."}


async def view(db: Database, session, employee_id: str, settings: DashboardSettings, *, unpublished: bool = False,
               task_names: set[str] | None = None) -> dict | None:
    """Everything the Runtime tab shows; None if the employee is not in this workspace. Read-only."""
    try:
        eid = uuid.UUID(str(employee_id))
    except (TypeError, ValueError):
        return None
    fresh_s = settings.runtime_fresh_s
    async with db.workspace(session.workspace_id, session.user_id) as q:
        e = await q.one("SELECT id, name, status, live_version_id, voice, languages, updated_at FROM employees"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
        if e is None:
            return None
        live = await q.one("SELECT id, n, published_at, loaded_at, settings FROM employee_versions"
                           " WHERE workspace_id = %(ws)s AND id = %(v)s", v=e["live_version_id"]) \
            if e["live_version_id"] else None
        number = await q.one("SELECT e164 FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                             " AND status = 'active' LIMIT 1", id=eid)
        versions = {r["id"]: r for r in await q.all(
            "SELECT id, n FROM employee_versions WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)}
        call = await q.one("SELECT c.started_at, v.n, c.provider FROM calls c LEFT JOIN employee_versions v"
                           " ON v.workspace_id = c.workspace_id AND v.id = c.employee_version_id"
                           " WHERE c.workspace_id = %(ws)s AND c.employee_id = %(id)s AND c.failure = ''"
                           " AND c.ended_at IS NOT NULL AND c.employee_version_id IS NOT NULL"
                           " ORDER BY c.started_at DESC LIMIT 1", id=eid)
        late_other = None
        if live is not None:
            late_other = await q.one(
                "SELECT c.started_at, v.n FROM calls c JOIN employee_versions v ON v.workspace_id = c.workspace_id"
                " AND v.id = c.employee_version_id WHERE c.workspace_id = %(ws)s AND c.employee_id = %(id)s"
                " AND c.failure = '' AND c.employee_version_id IS NOT NULL AND c.employee_version_id <> %(live)s"
                " AND c.started_at > %(pub)s + make_interval(secs => %(grace)s) ORDER BY c.started_at DESC LIMIT 1",
                id=eid, live=live["id"], pub=live["published_at"], grace=GRACE_S)
        line = await q.one("SELECT provider FROM calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                           " AND direction = 'inbound' ORDER BY started_at DESC LIMIT 1", id=eid)
        broke = await q.all(
            "SELECT failure, count(*) AS n, max(started_at) AS last FROM calls WHERE workspace_id = %(ws)s"
            " AND failure <> '' AND started_at > now() - make_interval(hours => %(h)s) GROUP BY failure"
            " ORDER BY max(started_at) DESC LIMIT 5", h=FAILURES_HOURS)
        calendar = await q.one("SELECT status, problem, synced_at FROM calendar_connections WHERE workspace_id = %(ws)s")
        wa = await q.one("SELECT status, status_note FROM whatsapp_numbers WHERE workspace_id = %(ws)s"
                         " AND employee_id = %(id)s ORDER BY created_at LIMIT 1", id=eid)
    # The agents' reports are read on their own: if they cannot be, the page still shows everything else.
    platform = {"config": None, "newest_seen": None, "any_fresh": False, "db_now": datetime.now(timezone.utc),
                "unavailable": True}
    rows: list[dict] = []
    try:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            # The functions answer only inside this workspace's transaction; naming the workspace here as well means
            # a mix-up between the session's and the query's would return nothing, not another business's rows.
            got = await q.one("SELECT config, newest_seen, any_fresh, db_now FROM runtime_platform(%(fresh)s::int)"
                              " WHERE app_workspace() = %(ws)s::uuid", fresh=fresh_s)
            rows = await q.all("SELECT instance_id, build, started_at, last_seen, stopped_at, config, version_id,"
                               " loaded_at, confirmed_at, db_now FROM runtime_instances(%(id)s::uuid)"
                               " WHERE app_workspace() = %(ws)s::uuid", id=eid)
            if got is not None:
                platform = {**got, "unavailable": False}
    except (psycopg.Error, OSError) as exc:
        log.warning("runtime tab: the agents' reports could not be read (%s)", type(exc).__name__)
    now = platform["db_now"]
    report = clean(platform["config"]) if platform["config"] is not None else None
    stale = not platform["any_fresh"]
    instances = instances_of(rows, fresh_s, e["live_version_id"], versions)
    banner = _banner(platform, fresh_s)
    dash = dashboard_models(settings)
    employee_live = e["status"] == "live"
    version = _version_info(live, unpublished, instances, {"late_other": late_other}, now, number is not None,
                            employee_live, bool(platform["any_fresh"]))

    # Voice: what the PUBLISHED version says, and what the draft holds now: never the draft as if it were live.
    published_voice = ((live or {}).get("settings") or {}).get("voice") or {}
    draft_voice = e["voice"] or {}
    pv = catalogue.voice(published_voice.get("speaker", "")) if live else None
    dv = catalogue.voice(draft_voice.get("speaker", ""))
    published_langs = list(((live or {}).get("settings") or {}).get("languages") or [])
    draft_langs = list(e["languages"] or [])
    voice = {
        "published": ({"name": pv.name, "key": pv.key, "backend": pv.backend, "languages": published_langs} if pv else None),
        "draft": {"name": dv.name, "key": dv.key, "backend": dv.backend, "languages": draft_langs},
        "draft_differs": bool(live) and (pv.key != dv.key or published_langs != draft_langs),
        "stt": (report or {}).get("stt") if report else None, "tts": (report or {}).get("tts") if report else None,
        "audio": (report or {}).get("telephony") if report else None,
        "line_provider": line["provider"] if line else "",
        "calls": (report or {}).get("calls") if report else None,
    }
    health = _health(banner, workers=worker_rows(settings, task_names), calendar=calendar, wa=wa, broke=broke, now=now)
    flags = flag_rows(report, stale, settings)
    last_call = {"at": call["started_at"], "n": call["n"], "provider": call["provider"]} if call else None
    return {
        "schema": SCHEMA, "generated_at": now,
        "employee": {"id": str(e["id"]), "name": e["name"], "status": e["status"]},
        "fresh_s": fresh_s, "banner": banner, "models": model_rows(report, dash, stale, instances),
        "flags": flags, "voice": voice, "version": version, "last_call": last_call, "instances": instances,
        "health": health, "managed": MANAGED, "protected": PROTECTED,
    }


def _health(banner: dict, *, workers: list[dict], calendar, wa, broke, now) -> list[dict]:
    """Only what can be verified is shown as healthy or broken; the rest says it is not verified, and why."""
    rows = [{"name": "Database", "state": "ok", "text": "Verified: answered this page's queries just now.", "why": ""}]
    agent = {"unavailable": ("unverified", "Status not verified.", "The reports could not be read just now."),
             "never": ("none", "No agent has reported yet.", "It reports once RUNTIME_REPORT is on."),
             "reporting": ("ok", "Verified: an agent reported within the freshness window.", ""),
             "not_reporting": ("bad", "Not reporting.", "No agent has reported within the freshness window.")}[banner["key"]]
    rows.append({"name": "Phone agent", "state": agent[0], "text": agent[1], "why": agent[2]})
    for name in ("Language model provider", "Speech recognition (STT)", "Voice (TTS)", "Phone line provider"):
        rows.append({"name": name, "state": "unverified", "text": "Status not verified.",
                     "why": "No live check exists: Callvilo does not probe this provider, and a paid probe would cost money. "
                            "Failures it caused on calls are listed below."})
    if broke:
        rows.append({"name": f"Call failures, last {FAILURES_HOURS} h", "state": "bad",
                     "text": "; ".join(f"{b['failure']} ({b['n']})" for b in broke),
                     "why": "Recorded on calls: a paid service refused the agent."})
    else:
        rows.append({"name": f"Call failures, last {FAILURES_HOURS} h", "state": "unverified",
                     "text": "None recorded.", "why": "That is not proof the providers are healthy."})
    if wa is None:
        rows.append({"name": "WhatsApp", "state": "none", "text": "No WhatsApp number on this employee.", "why": ""})
    elif wa["status"] != "connected":
        rows.append({"name": "WhatsApp", "state": "bad", "text": f"Number status: {wa['status']}.", "why": (wa["status_note"] or "")[:160]})
    else:
        rows.append({"name": "WhatsApp", "state": "unverified", "text": "Status not verified.",
                     "why": "The number was connected at setup; Callvilo does not test the connection live."})
    if calendar is None:
        rows.append({"name": "Calendar", "state": "none", "text": "Not connected.", "why": ""})
    elif calendar["status"] != "connected":
        rows.append({"name": "Calendar", "state": "bad", "text": f"Connection status: {calendar['status']}.",
                     "why": (calendar["problem"] or "")[:160]})
    elif calendar["synced_at"] is None or (now - calendar["synced_at"]) > timedelta(minutes=CALENDAR_STALE_MIN):
        rows.append({"name": "Calendar", "state": "bad", "text": "Not read recently.",
                     "why": f"Last read: {calendar['synced_at'] or 'never'}. Over {CALENDAR_STALE_MIN} minutes old, so no times are offered."})
    else:
        rows.append({"name": "Calendar", "state": "ok", "text": "Verified: read within the last "
                     f"{CALENDAR_STALE_MIN} minutes.", "why": ""})
    for w in workers:
        rows.append({"name": f"Worker: {w['name']}", "state": w["state"], "text": w["text"], "why": w["why"]})
    return rows


def to_json(view: dict) -> dict:
    """The view as plain JSON (datetimes as ISO text): the same facts as the page, no more."""
    def conv(value):
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, dict):
            return {k: conv(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [conv(v) for v in value]
        if isinstance(value, uuid.UUID):
            return str(value)
        return value
    return conv(view)
