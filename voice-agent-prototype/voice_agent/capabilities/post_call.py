"""Category 7: post-call actions: the agent's work after the caller has hung up (LoopbackCall.finish). Work the dashboard does with a
finished call afterwards (sorting, calendar events) is category 4."""

from voice_agent.capabilities import Capability

A = "the phone agent (exotel_app.py)"


def _p(id, name, summary, handlers, **kw) -> Capability:
    kw.setdefault("category", "post_call_action")
    kw.setdefault("execution", "post_call")
    kw.setdefault("executed_by", A)
    kw.setdefault("initiated_by", "the call ending")
    kw.setdefault("availability", "always")
    return Capability(id=id, name=name, summary=summary, handlers=tuple(handlers), **kw)


ENTRIES = [
    _p("postcall.extract_details", "Work out the lead's details, outcome and callback time",
       "One model request reads the transcript and returns the details the caller gave, a summary, the outcome and any agreed callback time; plain code then checks them against what was actually said.",
       ["py:exotel_app:LoopbackCall.note_details", "py:voice_agent.details:extract_notes", "py:voice_agent.details:extract_checked"],
       inputs="the call's transcript and the employee's details list", outputs="details, summary, outcome, callback_at", depends_on=("call_llm",),
       result_source="the model's JSON, then the agent's checks", timeout_s=None, failure="A failed or unparseable request: no notes (logged); the call is still recorded.",
       tracking="the call's lead and summary; the request is counted in usage rows. With ACTION_TRACKING=1 an action_runs row: succeeded when "
                "notes came back, failed when they did not", records_in=("leads", "usage_log", "action_runs"), correlation_root="calls.id"),
    _p("postcall.cost_rows", "Count what the call used and cost", "Turns the call's measured use (line seconds, speech, voice characters, model tokens) into priced usage rows.",
       ["py:exotel_app:LoopbackCall.note_usage", "py:voice_agent.call_cost:collect"], inputs="the call's usage", outputs="usage rows and a cost",
       result_source="the provider's own token counts where it gave them, estimates marked as such", failure="A part with no rate is marked, not hidden.",
       tracking="usage_log and call_finance", records_in=("usage_log", "call_finance"), correlation_root="calls.id"),
    _p("postcall.recordings", "Save the call's recordings", "Writes the caller's side, the agent's side and a timeline to disk.",
       ["py:exotel_app:LoopbackCall.write_recordings"], inputs="the call's audio", outputs="in, out and timeline files", depends_on=("disk",), result_source="files on disk",
       failure="Best effort.", tracking="calls.recording_path. With ACTION_TRACKING=1 an action_runs row (succeeded) once the files are written; a "
                                  "write that fails is not recorded: the step stops", records_in=("calls", "action_runs"), correlation_root="calls.id"),
    _p("postcall.call_record", "Write the call to Postgres",
       "In one transaction: the call, its transcript, the lead, a do-not-call entry if asked, the outbound queue row closed, questions the employee had no fact for, usage rows, the credit charge and the finance row.",
       ["py:exotel_app:LoopbackCall.submit_record", "py:voice_agent.call_records:write", "sql:outbound_finished"],
       inputs="the finished call", outputs="the rows above", depends_on=("postgres",), availability="agent_value:db.calls_to_pg",
       result_source="the committed transaction", retry="written once (ON CONFLICT on the carrier's call id)",
       failure="A Postgres that is down, slow or refusing drops the record and logs it; the call stays in the ops history.",
       tracking="calls and the rows it writes. With ACTION_TRACKING=1 an action_runs row (succeeded only: when the database itself is what failed there is nothing to write it to; the log has it)",
       records_in=("calls", "transcript_turns", "leads", "do_not_call", "unanswered_questions", "usage_log", "credit_ledger", "call_finance", "action_runs"), correlation_root="calls.id"),
    _p("postcall.ops_history", "Keep the call in the agent's ops history", "Every turn (what was heard, said, facts used, guards, timings) is kept in the agent's own database for 90 days.",
       ["py:voice_agent.ops:OpsBus", "py:voice_agent.ops_store:OpsStore"], inputs="the call's turns", outputs="calls.db rows", depends_on=("disk",),
       result_source="SQLite rows", tracking="the ops store", records_in=("ops calls.db",)),
]
