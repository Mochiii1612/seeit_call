"""Category 1: model-callable tools. Exactly one exists today. If a second is ever added, test_capabilities.py fails until it
is registered here (it scans the source for tool schemas and for tools= arguments to the model)."""

from voice_agent.capabilities import Capability, Control
from voice_agent.search import SEARCH_TOOL

ENTRIES = [
    Capability(
        id="model.web_search", name="Web search",
        summary="The model asks for a short web search (news, weather, prices, scores, opening hours) and answers from what "
                "comes back. The only function the model can call.",
        category="model_tool", execution="live", initiated_by="the language model, during a turn (tool_choice auto)",
        executed_by="the phone agent (CallSearch, with Tavily as the search provider)",
        handlers=("py:voice_agent.search:CallSearch.run", "py:voice_agent.search:TavilySearch.search",
                  "py:exotel_app:LoopbackCall.search_and_answer", "py:exotel_app:LoopbackCall.answer_from"),
        inputs="query: a short text (required), checked before any search: a string, not empty or only white space, at most 2,000 characters, no control characters; other keys are ignored. The agent uses a valid query as written.",
        outputs="At most 3 snippets of 280 characters, sent back to the model as a tool message for a second request.",
        result_source="what Tavily returned within the timeout; a failed or empty search is never presented as an answer",
        depends_on=("tavily", "call_llm"), availability="agent_search", timeout_s=3.0,
        retry="none: one search a turn, two a call; a second request in the same turn is logged and not run",
        failure="Timeout or error: the caller hears the fixed 'could not find that' line in their language. A request that fails the "
                "checks is refused without calling the search provider, counts against the two a call, and is answered the same way "
                "(SEARCH_VALIDATION off brings back the old reading, where it became an empty query).",
        control=Control(kind="server", label="Set by the agent's search key; there is no per-employee switch"),
        tracking="Counted in the call's guards on /ops (the query is deliberately never logged). With ACTION_TRACKING=1, one action_runs "
                 "row per request, from what the search actually did: succeeded, failed, timed out, skipped (refused, budget or no provider) or "
                 "cancelled (the caller spoke first); a count and a reason, never the query or the results",
        records_in=("action_runs",), schema=SEARCH_TOOL, correlation_root="",
        known_gaps=(),
    ),
]
