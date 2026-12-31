"""Category 5: scheduled actions: time rules. A rule has no loop of its own: a worker (category 4) carries it out, and `handlers`
names where the rule is written."""

from dataclasses import replace

from voice_agent.capabilities import Capability, Control

D = "the dashboard process"


def _s(id, name, summary, schedule, handlers, **kw) -> Capability:
    kw.setdefault("category", "scheduled_action")
    kw.setdefault("execution", "scheduled")
    kw.setdefault("executed_by", D)
    kw.setdefault("initiated_by", "a time rule, carried out by a worker")
    kw.setdefault("result_source", "the worker that carries it out: its own rows (see the tracking column)")
    return Capability(id=id, name=name, summary=summary, schedule=schedule, handlers=tuple(handlers), **kw)


ENTRIES = [
    _s("schedule.callback_at_agreed_time", "Call back at the time the caller agreed",
       "A callback is placed inside the business's calling hours and days, once the gap since the last try has passed, with tries left.",
       "when the agreed time arrives, within the hours the owner set", ["sql:claim_due_callbacks", "py:dashboard.dialer:dial_once"],
       depends_on=("vobiz", "postgres"), availability="action:callbacks", control=Control(kind="link", label="Calls out: hours and tries", href="/calls-out"),
       retry="tries then give up; do-not-call checked at claim time", result_source="Vobiz's hang-up callback and the queue row",
       tracking="outbound_calls", records_in=("outbound_calls",), correlation_root="outbound_calls.id"),
    _s("schedule.visit_reminder", "Remind about a booked visit the day before",
       "Each booked visit tomorrow gets a reminder call, in the same hours.", "daily, for tomorrow's visits",
       ["sql:queue_reminders", "py:dashboard.dialer:dial_once"], depends_on=("vobiz", "postgres"), availability="action:reminders",
       control=Control(kind="link", label="Calls out: reminder calls", href="/calls-out"), tracking="outbound_calls", records_in=("outbound_calls",)),
    _s("schedule.pipeline_follow_ups", "Pipeline follow-ups",
       "Call again the next morning after a short call; interest follow-up 24 hours after a brochure; resume reminder 2 days after the ask; "
       "batch reminder the day before; feedback 7 days after a batch starts; meeting reminder the day before.",
       "each rule on its own clock, every Pipeline pass", ["py:dashboard.pipeline_calls:calls_once", "sql:pipeline_due_calls", "sql:pipeline_queue_call",
        "sql:pipeline_call_hold", "sql:pipeline_message_hold", "sql:pipeline_control_lock", "sql:outbound_release_held"],
       depends_on=("postgres", "vobiz"), availability="workspace:pipeline", control=Control(kind="link", label="Pipeline: calling rules", href="/pipeline"),
       retry="each rule makes its to-do once per reference; a rule switched off makes none", tracking="pipeline_tasks", records_in=("pipeline_tasks",),
       correlation_root="pipeline_people.id"),
    _s("schedule.rent_reminders", "Rent reminders and the 6 PM stop",
       "An email 7, 3 and 1 days before a number's rent date when the balance won't cover it; at 6 PM on the rent date an unpaid number stops answering.",
       "7, 3 and 1 days before; 6 PM India time on the day", ["py:dashboard.rent_notices:remind", "py:dashboard.rent_notices:stop_unpaid", "sql:rent_coming", "sql:stop_unpaid_numbers"],
       depends_on=("smtp", "postgres"), availability="setting:credits_on", retry="claim_notice() once per stage", tracking="notices_sent and activity_log", records_in=("notices_sent", "activity_log")),
    _s("schedule.auto_release", "Release an unpaid number before Vobiz renews it",
       "Countdown from 48 hours before the Vobiz renewal; the release goes to Vobiz 6 hours before.", "renewal minus 48 hours, renewal minus 6 hours",
       ["py:dashboard.auto_release:run", "sql:cycled_numbers", "sql:releases_pending"], depends_on=("vobiz", "smtp", "postgres"), availability="setting:auto_release",
       retry="standard release, cancellable for 24 hours", tracking="activity_log", records_in=("activity_log",)),
    _s("schedule.morning_summaries", "Morning summaries",
       "From 9 AM India time: the summary of what waits for us (open requests, stopped numbers, unfinished orders), the Pipeline owner's summary, and the team's daily update at the owner's time.",
       "once a day", ["py:dashboard.daily_summary:send_if_due", "py:dashboard.pipeline:daily_once", "sql:summary_waiting", "sql:pipeline_summary_owners"],
       depends_on=("smtp", "meta_whatsapp", "postgres"), availability="setting:credits_on", retry="claim_notice() once a day", tracking="notices_sent", records_in=("notices_sent",)),
    _s("schedule.wallet_checks", "Provider wallet checks", "Hourly check of Vobiz, Sarvam and Cartesia balances; renewals within 5 days are warned about.",
       "hourly", ["py:dashboard.wallets:gather", "sql:claim_wallet_alert"], depends_on=("vobiz", "cartesia", "postgres"), availability="setting:production",
       retry="each level alerted once a day", tracking="wallet_alerts", records_in=("wallet_alerts",)),
    _s("schedule.calendar_and_sheet_sync", "Calendar and Sheet sync", "The owner's busy times are read, and the Pipeline's Google Sheet rewritten when the lists change.",
       "every SYNC_EVERY_S", ["py:dashboard.gcal:sync_all", "py:dashboard.pipeline_sheet:sync_all"], depends_on=("google_calendar", "google_sheets"),
       availability="setting:google_enabled",
       tracking=("calendar_connections and pipeline_sheets. With TASK_RUNS=1 the Calendar half's event attempts and failed reads are also noted in "
                 "task_runs, under worker.google_calendar and not under this entry; the Sheet half is not recorded there."),
       records_in=("calendar_connections", "pipeline_sheets")),
    _s("schedule.retention", "Retention: delete old data",
       "Call data and recordings after 90 days; test calls, outbound rows and notices on their own limits; with TASK_RUNS=1, the workers' recorded attempts (task_runs) after 90 days.", "daily",
       ["sql:prune_call_data", "sql:prune_test_calls", "sql:prune_outbound_calls", "sql:prune_notices", "sql:prune_task_runs", "py:voice_agent.call_records:prune_forever"],
       executed_by="the phone agent and the dashboard", depends_on=("postgres",), availability="agent_value:db.calls_to_pg",
       failure="Best effort, logged. Source-of-truth records (the ledger, the activity log, leads) are never pruned."),
    _s("schedule.template_review", "Check Meta's review of our WhatsApp templates", "Asks Meta whether each submitted template has been approved.",
       "every Pipeline pass", ["py:dashboard.pipeline_whatsapp:check_templates", "sql:pipeline_pending_templates"], depends_on=("meta_whatsapp",),
       availability="workspace:pipeline", tracking="the template's status", records_in=("pipeline_templates",)),
]


# With TASK_RUNS=1 each call attempt the dialer finishes (Vobiz accepted it, refused it, or gave no clear answer; never a claim, never a
# call in mock mode) is also noted in task_runs, under the rule that scheduled it. The call's own outcome stays in outbound_calls and calls.
_TASK_RUNS = {"schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups"}
_RUNS_NOTE = (" With TASK_RUNS=1 each call attempt this rule scheduled is also noted in task_runs (accepted, refused or unclear; a claim is not an attempt). "
              "Not recorded: a call in mock mode, a pass the wallet guard holds, a pass cancelled mid-call. What became of the call stays in "
              "outbound_calls and calls."
              " Readable for the business, newest first, through dashboard/task_history.py (no screen uses it yet).")
ENTRIES = [replace(e, tracking=e.tracking + _RUNS_NOTE, records_in=(*e.records_in, "task_runs")) if e.id in _TASK_RUNS else e for e in ENTRIES]
