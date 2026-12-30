"""Category 2: things the phone agent does during a call by its own rules. None is a tool the model can call: the model never
chooses them (two are started by a marker it may write, which the agent strips and acts on)."""

from voice_agent.capabilities import Capability, Control

A = "the phone agent (exotel_app.py)"
CALL_ONLY = "Callers and the line itself: nobody's permission is involved"


def _a(id, name, summary, handlers, **kw) -> Capability:
    kw.setdefault("category", "agent_action")
    kw.setdefault("execution", "internal")
    kw.setdefault("executed_by", A)
    kw.setdefault("permission", "none")
    kw.setdefault("result_source", "the agent's own state: the audio it sent and the call's end reason")
    kw.setdefault("availability", "always")
    kw.setdefault("tracking", "The call's record: calls.end_reason and the turn's guards on /ops; no execution record")
    kw.setdefault("records_in", ("calls",))
    return Capability(id=id, name=name, summary=summary, handlers=tuple(handlers), **kw)


ENTRIES = [
    _a("agent.greeting", "Greeting",
       "Plays the employee's recorded greeting when a call connects. Never synthesised live; a missing clip closes the call.",
       ["py:exotel_app:LoopbackCall.on_start", "py:exotel_app:LoopbackCall.opening_audio"],
       initiated_by="the call connecting", inputs="the live version's greeting clip", outputs="audio to the caller",
       depends_on=("disk",), failure="No clip: the closed line plays and the call ends."),
    _a("agent.end_on_goodbye", "End the call when the caller says goodbye",
       "A clear closing line from the caller stops further questions: the agent plays a cached goodbye in their language and ends.",
       ["py:exotel_app:LoopbackCall.hang_up", "py:exotel_app:LoopbackCall.close_stream", "py:voice_agent.exit_intent:detect_exit_intent"],
       initiated_by="the caller's words (rules, no model request)", inputs="the caller's transcript",
       outputs="a cached goodbye clip, then the stream closes", depends_on=("disk",),
       failure="No clip for the language: the English one; none at all: the call closes without one."),
    _a("agent.end_on_marker", "End an outbound call when the model says it is done",
       "On an outbound or campaign call the model may end its reply with <<END_CALL>>. The marker is never spoken; the call "
       "ends after that reply has played.",
       ["marker:<<END_CALL>>", "py:voice_agent.outbound:wants_to_end"],
       initiated_by="the language model, by writing a text marker (it is not a tool call)",
       inputs="the model's raw reply", outputs="hang-up after the reply plays", availability="setting:outbound",
       failure="The marker is cut from the speech by the reply filter even if the call cannot end.", depends_on=("call_llm",)),
    _a("agent.silence_nudge", "Silence nudges, then goodbye",
       "After 8 seconds of quiet the agent asks 'are you there' (twice), then says goodbye and ends the call.",
       ["py:exotel_app:LoopbackCall.watch_silence"], initiated_by="a timer in the agent",
       inputs="how long the line has been quiet", outputs="nudge clips, goodbye, hang-up", depends_on=("disk",),
       failure="No clip: the call ends."),
    _a("agent.max_length", "Call length limit",
       "A call is wrapped up politely as it nears MAX_CALL_MINUTES (default 10), then ended; closed outright shortly after.",
       ["py:exotel_app:LoopbackCall.watch_length", "py:exotel_app:max_call_s"], initiated_by="a timer in the agent",
       inputs="the call's age", outputs="a wrap-up reply, goodbye, hang-up", availability="agent_value:calls.max_minutes",
       control=Control(kind="server", label="MAX_CALL_MINUTES on the agent (./deploy.sh max-call)"),
       failure="Still open a grace period after the limit: the stream is closed."),
    _a("agent.barge_in", "Talking over the agent",
       "When the caller speaks over a reply the agent pauses, then decides from what was heard: carry on after a 'hmm' or "
       "'okay', stop for real speech or a stop word.",
       ["py:exotel_app:LoopbackCall.pause_reply", "py:exotel_app:LoopbackCall.interrupt", "py:exotel_app:LoopbackCall.resume_reply",
        "py:voice_agent.barge_in:TalkOver", "py:voice_agent.barge_in:verdict"],
       initiated_by="the caller's audio while the agent speaks", inputs="audio energy and Sarvam's transcript",
       outputs="the reply paused, stopped or resumed", depends_on=("call_stt",), availability="always",
       failure="Unclear: it carries on speaking."),
    _a("agent.provider_failure_exit", "Leave a call whose paid service has stopped",
       "If speech recognition, the model or the voice refuses the agent (credit used up, key refused) the caller hears a cached "
       "'please call back' line and the call ends; the failure is recorded on the call.",
       ["py:exotel_app:LoopbackCall.provider_failed", "py:voice_agent.failures:classify"],
       initiated_by="a paid provider's error", inputs="the provider's error", outputs="call-back line, hang-up, calls.failure",
       depends_on=("call_stt", "call_llm", "call_tts", "disk"), failure="No clip: the call ends. Once per call.",
       tracking="calls.failure on the call's record and the Home warning. With ACTION_TRACKING=1 also an action_runs row, status failed "
                "(a paid service refused the call), saying which kind of service and whether the call-back line played, not the provider's message",
       records_in=("calls", "action_runs")),
    _a("agent.busy_no_credit", "Busy line when the workspace has no credit",
       "With credits on and a balance of zero (or number rent unpaid), the caller hears the busy line and the call ends; nothing "
       "paid is used and the caller goes to Leads as a missed call.",
       ["py:exotel_app:LoopbackCall.answer_busy", "py:exotel_app:LoopbackCall.busy_clip"],
       initiated_by="the router's answer for the dialled number", inputs="the workspace's balance and rent state",
       outputs="the busy clip, hang-up, a 'Missed - no credit' lead", depends_on=("postgres", "disk"),
       availability="agent_value:db.credits", failure="No clip: the call-back line or the goodbye, else it ends at once.",
       tracking="The call's record ('Missed - no credit'). With ACTION_TRACKING=1 also an action_runs row: succeeded when the line was "
                "started, failed (no_clip) when there was none", records_in=("calls", "leads", "action_runs")),
    _a("agent.closed_line", "Closed line when nobody answers the number",
       "If the number's employee is paused or missing, or its workspace is paused, the caller hears the closed line and the "
       "call ends. No other business's employee ever answers it.",
       ["py:exotel_app:LoopbackCall.answer_closed", "py:exotel_app:LoopbackCall.closed_clip"],
       initiated_by="the router's answer for the dialled number", inputs="the number's route", outputs="the closed clip, hang-up",
       depends_on=("postgres", "disk"), availability="agent_value:db.routing", failure="No clip: ends at once.",
       tracking="The call's record ('Missed - employee paused'). With ACTION_TRACKING=1 also an action_runs row: succeeded when the line "
                "was started, failed (no_clip) when there was none", records_in=("calls", "action_runs")),
    _a("agent.skip_list_busy", "Busy for numbers the AI does not answer",
       "A caller on the workspace's 'numbers the AI doesn't answer' list hears the busy line and is not turned into a lead.",
       ["py:voice_agent.skip_list:SkipList", "sql:ai_skip_list"], initiated_by="the caller's number matching the list",
       inputs="the caller's number", outputs="busy, hang-up", depends_on=("postgres",), availability="agent_value:db.routing",
       control=Control(kind="link", label="Settings: numbers the AI doesn't answer", href="/settings"),
       failure="A failed look-up: the call is answered as normal."),
    _a("agent.goals_refresh", "Work out what the caller has already told it",
       "In the background, after a caller turn of two words or more, one extra model request works out which details are known "
       "and still needed, so the next reply does not ask again. Never in the way of a reply.",
       ["py:exotel_app:LoopbackCall.refresh_checklist", "py:voice_agent.goals:Checklist"],
       initiated_by="a timer (at most every 20 s) after a caller turn", inputs="the conversation so far",
       outputs="a 'Known / Still needed' note for the next turn", depends_on=("call_llm",),
       availability="agent_flag:goal_checklist", failure="No note for that turn; the reply is not delayed.",
       tracking="With ACTION_TRACKING=1 one action_runs row per call summing up its refreshes ('2 of 3 refresh(es) worked'): succeeded only "
                "if every refresh worked; no row when none was made", records_in=("action_runs",),
       control=Control(kind="server", label="GOAL_CHECKLIST on the agent (./deploy.sh checklist)")),
    _a("agent.repeat_guard", "Do not say the same thing twice",
       "A reply that starts with a sentence the caller has already heard is not spoken, and the model is asked once more.",
       ["py:voice_agent.questions:Told", "py:exotel_app:LoopbackCall.run_turn"],
       initiated_by="every reply", inputs="the reply and what has been said", outputs="a cleaned reply or one more request",
       depends_on=("call_llm",), availability="agent_flag:repeat_answers", failure="After the retry the say-again line.",
       control=Control(kind="server", label="REPEAT_ANSWERS on the agent (./deploy.sh repeat-guard)")),
    _a("agent.reply_cleanup", "Clean every reply before it is spoken",
       "Cuts leaked reasoning, markers, unfinished endings and over-long replies; an empty reply is asked for once more, then "
       "the say-again line.",
       ["py:voice_agent.sanitize:ReplyFilter", "py:exotel_app:LoopbackCall.rescue"], initiated_by="every reply",
       inputs="the model's reply", outputs="the text sent to the voice", depends_on=("call_llm",),
       failure="Two empty replies in a row: the say-again line; the exchange is not kept in memory."),
    _a("agent.caller_memory", "Recall what the business knows about a returning caller",
       "At the start of a call the agent reads this number's earlier calls and leads in the dialled workspace (last 90 days) and "
       "gives the model a note. Details are marked 'not yet confirmed'; a remembered name is confirmed before it is used.",
       ["py:exotel_app:LoopbackCall.recall", "py:voice_agent.caller_memory:read_past"],
       initiated_by="the call connecting", inputs="the caller's number", outputs="a note on every turn",
       depends_on=("postgres",), availability="agent_flag:caller_memory", failure="A look-up over 2 s: no note.",
       control=Control(kind="server", label="CALLER_MEMORY on the agent (./deploy.sh caller-memory)")),
    _a("agent.free_times", "Offer only the times that are free",
       "With booking on, the agent tells the model which times are free (from the owner's calendar and earlier bookings) so a caller "
       "is offered at most two choices.",
       ["py:voice_agent.booking:booking_note", "py:voice_agent.routing:Router.pick"],
       initiated_by="every turn", inputs="booking hours, calendar_busy, earlier bookings", outputs="a note for the model",
       depends_on=("postgres", "google_calendar"), availability="agent_flag:booking",
       failure="A calendar not read for 30 minutes: no times are offered and the agent asks for a time as before.",
       control=Control(kind="link", label="Employee: Call settings (booking hours)", href="/employees/{employee_id}?tab=behaviour")),
    _a("agent.outbound_call", "Behave as the reason for an outbound call",
       "On an answered callback, reminder, campaign or Pipeline call the agent opens with the reason, follows the script, and may end "
       "the call itself.",
       ["py:voice_agent.outbound:note", "py:exotel_app:LoopbackCall.claim_outbound", "py:voice_agent.campaign_script:note", "sql:outbound_answered"],
       initiated_by="the carrier answering a call the dialler placed", inputs="the outbound_calls row and the script",
       outputs="an opening line, step notes, the call's outcome", depends_on=("postgres", "call_llm"),
       availability="setting:outbound", control=Control(kind="link", label="Calls out", href="/calls-out"),
       failure="An answer for a call that is no longer open: the agent says goodbye."),
    _a("agent.test_call", "Browser test call",
       "The employee page's 'Start a test call' opens a websocket to the agent with a one-use token; the agent answers with the "
       "employee's draft prompt, for three minutes at most.",
       ["ws:/test-call/ws", "py:voice_agent.test_calls:TestCall", "py:voice_agent.test_calls:claim", "sql:test_call_claim", "sql:test_call_end"], initiated_by="an owner or manager in the browser",
       executed_by=A, inputs="a one-use token", outputs="a call that is recorded as a test call",
       depends_on=("postgres", "call_llm", "call_tts", "call_stt", "browser"), execution="request", permission="token",
       permission_basis="database function", permission_note="The dashboard issues the token only to an owner or manager.",
       availability="setting:test_calls_on", control=Control(kind="link", label="Employee page: Try it", href="/employees/{employee_id}?tab=overview"),
       failure="An expired or used token is refused; the call ends at the time limit.",
       tracking="test_calls rows (transcript, seconds); no execution record", records_in=("test_calls",)),
]
