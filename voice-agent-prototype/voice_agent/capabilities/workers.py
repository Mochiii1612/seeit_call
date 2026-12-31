"""Category 4: background workers: loops and tasks that run with no request. The dashboard's start in its lifespan
(dashboard/web.py); the agent's start in its lifespan (exotel_app.py). Each is checked against the real task names. A schedule or
a rule a worker carries out is category 5."""

from dataclasses import replace

from voice_agent.capabilities import Capability, Control
from voice_agent.task_observe import SPECS as _OBSERVED_SPECS

D = "the dashboard process"
AG = "the phone agent (exotel_app.py)"


def _w(id, name, summary, handlers, **kw) -> Capability:
    kw.setdefault("category", "worker_action")
    kw.setdefault("execution", "background")
    kw.setdefault("executed_by", D)
    kw.setdefault("initiated_by", "a timer in the process")
    return Capability(id=id, name=name, summary=summary, handlers=tuple(handlers), **kw)


ENTRIES = [
    _w("worker.dialer", "Place due calls",
       "Every few seconds claims the calls that are due (call-backs, reminders, campaign and Pipeline calls) and places each through Vobiz.",
       ["task:dialer", "py:dashboard.dialer:dial_once", "sql:claim_due_callbacks", "sql:queue_reminders", "sql:outbound_placed", "sql:outbound_not_placed", "sql:queue_retry_or_give_up", "sql:campaign_optouts"],
       inputs="queued outbound_calls inside business hours, with tries left, not on do-not-call, with credit",
       outputs="placed calls", depends_on=("vobiz", "postgres"), availability="setting:outbound",
       control=Control(kind="link", label="Calls out", href="/calls-out"),
       result_source="Vobiz's reply, then its hang-up callback or the 20-minute sweep",
       retry="refused for our wallet (402), too many calls (429) or a number we don't own: back in the queue, try not counted; no answer / busy: queued again after the gap; a 5xx or no reply: never sent again",
       failure="One call at a time per business, a few at once in all; each outcome is written on the queue row.",
       tracking="outbound_calls (status, tries, result)", records_in=("outbound_calls",), correlation_root="outbound_calls.id"),
    _w("worker.whatsapp_replies", "Answer WhatsApp chats",
       "Claims chats that are due a reply and answers with the live employee's prompt and facts; hands a chat to the team when asked.",
       ["task:whatsapp", "py:dashboard.whatsapp_brain:reply_once", "py:dashboard.whatsapp_brain:reply_chat", "sql:whatsapp_claim", "marker:[TEAM]"],
       inputs="a chat due a reply (REPLY_WAIT_S after the customer's last message)", outputs="a reply, or a handover marked [TEAM]",
       depends_on=("meta_whatsapp", "sarvam", "postgres"), availability="setting:whatsapp",
       control=Control(kind="link", label="WhatsApp", href="/whatsapp"), result_source="Meta's reply and the message row",
       retry="released with a retry time on a failure; paused chats, the 24-hour window, hourly and daily caps and STOP all stop it",
       failure="A 45-second limit on the model request.", tracking="whatsapp_messages and whatsapp_chats", records_in=("whatsapp_messages", "whatsapp_chats"),
       correlation_root="whatsapp_chats.id"),
    _w("worker.whatsapp_lead_notes", "Note a lead from a quiet WhatsApp chat",
       "After a chat goes quiet, one model request notes the lead's details, outcome and any callback time.",
       ["py:dashboard.whatsapp_brain:leads_once", "py:dashboard.whatsapp_brain:note_lead"], inputs="a quiet chat",
       outputs="a lead kept with the chat", depends_on=("sarvam", "postgres"), availability="setting:whatsapp",
       result_source="the lead row", failure="A lead the team marked done is left alone.", tracking="leads", records_in=("leads",),
       correlation_root="whatsapp_chats.id"),
    _w("worker.pipeline", "Run the Pipeline",
       "One loop does the Pipeline's work: sort calls, make follow-up to-dos and queue calls, send due WhatsApp messages and read replies, "
       "check template reviews, sync the Google Sheet, send team updates and the owner's morning summary.",
       ["task:pipeline", "py:dashboard.pipeline:sort_once", "py:dashboard.pipeline_calls:calls_once", "py:dashboard.pipeline_whatsapp:send_once",
        "py:dashboard.pipeline_whatsapp:replies_once", "py:dashboard.pipeline_whatsapp:check_templates", "py:dashboard.pipeline_sheet:sync_all",
        "py:dashboard.pipeline:daily_once", "sql:pipeline_due_messages", "sql:pipeline_due_replies", "sql:pipeline_rule_workspaces", "sql:pipeline_sheet_workspaces", "sql:pipeline_team_workspaces", "sql:pipeline_step_lists"],
       inputs="workspaces with the Pipeline on", outputs="lists, to-dos, queued calls, messages, sheet tabs", depends_on=("postgres", "meta_whatsapp", "google_sheets", "smtp"),
       availability="workspace:pipeline", control=Control(kind="link", label="Pipeline", href="/pipeline"),
       result_source="each step's own rows", retry="each step claims its work (pipeline_due_calls, pipeline_due_messages, ...); a rule switched off makes none",
       failure="A step that fails is retried on the next pass.", tracking="pipeline_events, pipeline_tasks and whatsapp_messages",
       records_in=("pipeline_events", "pipeline_tasks", "whatsapp_messages"), correlation_root="pipeline_people.id"),
    _w("worker.pipeline_team_updates", "Send the team's WhatsApp updates",
       "Tells the team's own numbers how a calling run is going, one approved TEAM_UPDATE message each, written once before it is sent.",
       ["py:dashboard.pipeline_team_updates:send_test", "py:dashboard.pipeline_team_updates:day_lines"], inputs="run events and the owner's settings",
       outputs="messages to at most 5 members", depends_on=("meta_whatsapp", "postgres"), availability="workspace:pipeline",
       retry="unique by what set it off and its key, so a restart or a second dashboard never sends it twice; at most a few a day to one number",
       result_source="Meta's status webhooks", tracking="pipeline_team_updates", records_in=("pipeline_team_updates",)),
    _w("worker.google_calendar", "Sync Google Calendar",
       "Reads the owner's busy times into calendar_busy for the agent, and adds events for new call-backs.",
       ["task:google calendar", "py:dashboard.gcal:sync_all", "py:dashboard.gcal:sync_one", "sql:calendar_workspaces"],
       inputs="connected workspaces", outputs="busy times, events", depends_on=("google_calendar", "postgres"), availability="setting:google_enabled",
       result_source="Google's replies", retry="a revoked token marks the connection broken; each lead's event has three tries",
       failure="The problem is kept on the connection and shown on the employee's page.", tracking="calendar_connections (status, problem, synced_at) and leads",
       records_in=("calendar_connections", "leads")),
    _w("worker.low_credit_emails", "Warn owners their credit is low",
       "Emails an owner when the balance cannot cover what is coming.", ["task:low-credit emails", "py:dashboard.credits:send_alerts", "sql:claim_credit_alerts"],
       inputs="balances", outputs="emails", depends_on=("smtp", "postgres"), availability="setting:credits_on",
       retry="claimed in the database before it is sent; a failed send is NOT given back (unlike rent and summary notices), so that day's alert for that level is not sent again",
       failure="A failed send is logged with the owner's workspace id and not retried.", result_source="the mail server's acceptance",
       tracking="credit_alerts (the claim)", records_in=("credit_alerts",)),
    _w("worker.notices", "Rent notices, 6 PM stops and the daily summary",
       "Emails rent reminders, stops a number still unpaid at 6 PM on its rent date, and sends the morning summary of what waits.",
       ["task:notices", "py:dashboard.rent_notices:remind", "py:dashboard.rent_notices:stop_unpaid", "py:dashboard.daily_summary:send_if_due", "sql:claim_notice", "sql:unclaim_notice", "sql:stop_unpaid_numbers", "sql:rent_stopped", "sql:workspace_owner"],
       inputs="rent dates and open requests", outputs="emails, stopped numbers", depends_on=("smtp", "postgres"), availability="setting:credits_on",
       retry="claim_notice() once per key; a failed send unclaims it", result_source="the mail server and the number's status",
       tracking="notices_sent and activity_log", records_in=("notices_sent", "activity_log")),
    _w("worker.auto_release", "Release numbers whose rent is unpaid",
       "Counts down a customer number to its Vobiz renewal, warns, and asks Vobiz to release it 6 hours before it would be renewed.",
       ["task:auto-release", "py:dashboard.auto_release:run", "sql:release_unpaid", "sql:releases_pending", "sql:release_sent", "sql:release_cancelled", "sql:release_finished", "sql:set_vobiz_renewal", "sql:overdue_numbers"], inputs="numbers with a renewal date",
       outputs="countdown, emails, a release request", depends_on=("vobiz", "smtp", "postgres"), availability="setting:auto_release",
       result_source="Vobiz's reply", retry="a standard release (never immediate), pending for 24 hours and cancellable; dry run in 'alert' mode",
       tracking="activity_log (number.rent_due, number.release_sent, number.released)", records_in=("activity_log", "phone_numbers")),
    _w("worker.numbers_watch", "Watch Vobiz numbers and finish interrupted orders",
       "Refreshes what Vobiz holds for our account, and finishes number orders a restart interrupted.",
       ["task:numbers watch", "task:numbers resume", "py:dashboard.number_buy:resume", "sql:open_number_orders"], inputs="Vobiz inventory", outputs="refreshed numbers, finished orders",
       depends_on=("vobiz", "postgres"), availability="setting:vobiz_inventory=live", retry="resume is idempotent per recorded step",
       result_source="Vobiz's reply", tracking="number_orders", records_in=("number_orders",)),
    _w("worker.loss_guard", "Alert on a call that lost money", "Looks every minute for charged calls whose cost was more than the charge and alerts us once.",
       ["task:loss guard", "sql:claim_loss_alerts"], inputs="call_finance", outputs="an alert in the journal (and email if set up)", depends_on=("postgres", "smtp"), availability="always",
       retry="claimed once", result_source="the claim", tracking="loss_alerts", records_in=("loss_alerts",)),
    _w("worker.wallet_check", "Check our provider wallets", "Hourly: reads Vobiz's balance and renewals, Sarvam's and Cartesia's credit, and alerts each level once a day.",
       ["task:wallet check", "py:dashboard.wallets:gather", "sql:claim_wallet_alert", "sql:wallet_usage", "sql:latest_provider_balances"], inputs="provider APIs", outputs="alerts", depends_on=("vobiz", "cartesia", "postgres"),
       availability="setting:production", result_source="the providers' replies", retry="each level alerted once a day", tracking="wallet_alerts", records_in=("wallet_alerts",)),
    _w("worker.recordings_retention", "Delete old recordings", "Removes recordings (and the copies in Supabase) older than 90 days.",
       ["task:recordings retention", "py:voice_agent.recording_store:prune_forever"], inputs="recording files", outputs="files deleted", depends_on=("supabase", "disk"),
       availability="setting:recording_store", result_source="best effort", failure="Logged."),
    # ----------------------------------------------------------------------------------------------- the agent's own
    _w("worker.agent_routing", "Keep who answers each number up to date",
       "Looks every number up in the background so no call waits, and re-looks a number up the moment Postgres says it changed.",
       ["task:routing warm", "task:routing changes", "task:routing change", "py:voice_agent.routing:Router.keep_warm", "py:voice_agent.routing:Router.listen", "sql:number_route", "sql:routed_numbers"],
       executed_by=AG, inputs="phone_numbers, employees, versions", outputs="cached answers", depends_on=("postgres",), availability="agent_value:db.routing",
       result_source="the cache the next call reads", retry="the last good answer is used for 24 hours if Postgres is slow",
       tracking="the agent's journal", ),
    _w("worker.agent_serving_note", "Note which version this agent serves",
       "Each look-up of a live employee writes 'this instance serves version N' (at most every 5 minutes), for the Runtime tab.",
       ["task:runtime serving", "py:voice_agent.routing:Router._note_serving"], executed_by=AG, inputs="a live employee's version",
       outputs="an agent_serving row", depends_on=("postgres",), availability="agent_reporting", result_source="the database row",
       retry="tried a few times if the agent has not reported yet; a failure is logged", tracking="agent_serving", records_in=("agent_serving",)),
    _w("worker.agent_runtime_report", "Report what this agent is running",
       "Once a minute writes an allow-listed snapshot of the agent's configuration, for the Runtime tab.",
       ["task:runtime report", "py:voice_agent.runtime_report:Reporter", "sql:runtime_heartbeat", "sql:runtime_stopped", "sql:runtime_config_ok"], executed_by=AG, inputs="the agent's settings", outputs="an agent_instances row",
       depends_on=("postgres",), availability="agent_reporting", result_source="the database row",
       failure="Logged once; the agent carries on.", tracking="agent_instances", records_in=("agent_instances",)),
    _w("worker.agent_call_records", "Write finished calls to Postgres", "A queue worker writes each finished call's record in one transaction, so no call waits on Postgres.",
       ["task:call records", "py:voice_agent.call_records:CallWriter"], executed_by=AG, inputs="finished calls", outputs="the call's rows",
       depends_on=("postgres",), availability="agent_value:db.calls_to_pg", result_source="the committed transaction",
       failure="A Postgres that is down drops the record (logged); the call stays in the ops history.", tracking="calls", records_in=("calls",)),
    _w("worker.agent_retention", "Delete old call data and recordings",
       "Deletes call data and local recordings after 90 days, and copies recordings to Supabase.",
       ["task:retention", "task:recordings to supabase", "task:supabase retention", "py:voice_agent.call_records:prune_forever", "sql:prune_call_data"],
       executed_by=AG, inputs="calls and recordings", outputs="rows and files removed, files uploaded", depends_on=("postgres", "supabase", "disk"),
       availability="agent_value:db.calls_to_pg", result_source="best effort", failure="Logged; local copies kept if an upload fails."),
    _w("worker.call_deletion_storage", "Finish deleted calls' copies outside the database",
       "For each call a business deleted: removes the recording's copy in Supabase Storage and the dashboard's cached copy; deletes the Google Calendar event made from the lead (or, if the booking stands, rewrites it without the call's information); rewrites the Pipeline's Google Sheet and reads it back. Each is checked before it is reported done.",
       ["task:call deletion storage", "py:dashboard.call_deletion:process_storage", "py:dashboard.call_deletion:process_calendar", "py:dashboard.call_deletion:process_sheet",
        "py:dashboard.call_deletion:external_forever", "sql:call_cleanup_claim", "sql:call_cleanup_report"],
       inputs="the cleanup rows (call_cleanups) whose storage, calendar or sheet step is due", outputs="a recording removed from storage and the cache, an event deleted or cleaned, a sheet rewritten",
       depends_on=("supabase", "google_calendar", "google_sheets", "postgres"), availability="setting:call_deletion", result_source="a read-back: the storage listing, the event, the sheet's cells",
       retry="30 s, 60 s, 2 min ... six tries, then the step says failed until a retry is asked for", failure="Logged by class name; the deletion is not reported complete.",
       tracking="call_cleanups (the step and its tries)", records_in=("call_cleanups",), correlation_root="call_cleanups.id"),
    _w("worker.agent_call_cleanup", "Delete deleted calls' recordings and history here",
       "For each call a business deleted, removes the recording's files from this machine, the call from the agent's own history and live view, and the Supabase copy, then reports.",
       ["task:call cleanup", "py:voice_agent.call_cleanup:Cleaner", "py:voice_agent.call_cleanup:cleanup_forever"], executed_by=AG, inputs="the cleanup rows (call_cleanups) whose agent step is due",
       outputs="files and history removed", depends_on=("postgres", "supabase", "disk"), availability="agent_value:db.calls_to_pg",
       result_source="a check that no file and no storage object is left", retry="30 s, 60 s, 2 min ... six tries, then the step says failed until a retry is asked for",
       failure="Logged by class name; the deletion is not reported complete. Holds the uploader's lock while it removes files, so nothing is uploaded back.",
       tracking="call_cleanups (the step and its tries)", records_in=("call_cleanups",), correlation_root="call_cleanups.id"),
    _w("worker.agent_number_rent", "Take number rent daily", "Takes each number's rent from the workspace's credits on its rent date.",
       ["task:rent", "py:voice_agent.credits:rent_forever", "sql:charge_number_rent"], executed_by=AG, inputs="rent dates and balances", outputs="ledger rows",
       depends_on=("postgres",), availability="agent_value:db.credits", result_source="the ledger rows", retry="idempotent per date",
       tracking="credit_ledger", records_in=("credit_ledger",)),
]


# With TASK_OBSERVE=1 each worker voice_agent/task_observe.py watches also notes its passes in worker_state: that it is alive,
# when it last finished a pass without an error, and how many passes in a row failed. (Not a record of what a pass did.)
_OBSERVED = {spec.worker_id for spec in _OBSERVED_SPECS.values()}
_NOTE = (" With TASK_OBSERVE=1 each pass is also noted in worker_state: whether it is alive, when it last finished without an error, "
         "and how many in a row failed (not what the pass did).")
ENTRIES = [replace(e, tracking=e.tracking + _NOTE, records_in=(*e.records_in, "worker_state")) if e.id in _OBSERVED else e
           for e in ENTRIES]


# With TASK_RUNS=1 the attempts a worker finishes are also noted in task_runs, after its pass. What each worker notes, in words that say
# what is NOT an attempt, and where what became of it stays:
_TASK_RUNS_NOTES = {
    "worker.dialer": (" With TASK_RUNS=1 each call attempt is also noted in task_runs (accepted, refused or unclear; a claim is not an attempt). "
                      "Not recorded: a call in mock mode, a pass the wallet guard holds, a pass cancelled mid-call. Campaign calls are noted here; "
                      "the other three rules' calls under their own capability. What became of the call stays in outbound_calls and calls."
                      " Readable for the business, newest first, through dashboard/task_history.py (no screen uses it yet)."),
    "worker.low_credit_emails": (" With TASK_RUNS=1 each email attempt through the SMTP relay is also noted in task_runs: accepted, refused, not sent, or "
                                 "uncertain (every timeout: the relay may have accepted it); a claim is not an attempt, and the print and disabled "
                                 "senders are not recorded; an owner with no address is noted as skipped. Accepted is not delivered. The claim stays in credit_alerts as before."
                                 " Readable for the business, newest first, through dashboard/task_history.py (no screen uses it yet)."),
    "worker.google_calendar": (" With TASK_RUNS=1 each event add is also noted in task_runs: Google has the event (added now, or already there: HTTP 409 on its "
                               "fixed id), Google refused access, Google answered with an error, or Google gave no answer (uncertain: the event may exist, "
                               "and the next try finds it); and a READ that failed (refreshing access, reading busy times) once an hour for each stage and "
                               "kind of failure. The same notes are made by the first sync the connect route runs right after a connection is made (the same function, "
                               "the same keys); connecting itself is not an attempt (activity_log has it). A good read is not recorded (synced_at is), "
                               "nor is a claim, a lead not tried, a connection already broken or one that cannot be read."
                               " Readable for the business, newest first, through dashboard/task_history.py (no screen uses it yet)."),
}
ENTRIES = [replace(e, tracking=e.tracking + _TASK_RUNS_NOTES[e.id], records_in=(*e.records_in, "task_runs")) if e.id in _TASK_RUNS_NOTES else e
           for e in ENTRIES]
