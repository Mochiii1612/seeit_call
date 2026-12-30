# Callvilo agent platform: architecture audit (Phase 0 of the universal agent infrastructure brief, 30 Dec 2026)

Scope: the layers the first audit ([AI_EMPLOYEE_2_AUDIT.md](AI_EMPLOYEE_2_AUDIT.md)) did not cover: the model adapter, tool
calling, the per-turn loop, memory, retrieval, the voice pipeline, workflows, integrations, security, traces and evaluation.
Read from the repository only (30 Dec 2026, HEAD 9396ef3); nothing was changed, nothing was run against production.

Status words used below: **Exists** (in code, tested), **Partial** (some of it, or only for one case), **Missing**
(nothing in the repository), **Proposed** (a design for a later phase, not built).

What the first program (AI Employee 2.0, phases 0-5) already delivered, so it is not repeated here: layered instructions
and the effective prompt (Instructions tab, `voice_agent/effective_prompt.py`), drafts, publish, restore, a `loaded_at`
stamp, the business profile and offerings, price rules, document approval, the Actions tab, and 17 acceptance tests
([AI_EMPLOYEE_2_QA.md](AI_EMPLOYEE_2_QA.md)).

## 1. The one finding that shapes everything

**Callvilo has one real tool, and it is not a platform.** The model is offered a single function, `web_search`
(`voice_agent/search.py`), read-only, at most 2 a call and one a turn, 3 s timeout, 3 snippets of 280 characters. Everything
else an employee "does" is one of three other things:

1. **A marker in the reply text.** `<<END_CALL>>` ends an outbound call (`voice_agent/outbound.py`, `campaign_script.py`);
   `[TEAM]` hands a WhatsApp chat to the team (`dashboard/whatsapp_brain.py`). The marker is stripped and never spoken.
2. **A post-call extraction.** After the call, one `complete()` request reads the transcript and returns the lead's details,
   outcome and agreed call-back time (`voice_agent/details.py`). Plain code then writes the lead, the callback queue and the
   Google Calendar event (`dashboard/gcal.py`).
3. **A queue worker.** `dashboard/dialer.py`, `pipeline_calls.py`, `campaigns.py`, `whatsapp_brain.reply_once` claim rows
   in Postgres and act. The model does not choose these; rules and the business's settings do.

This is already the right shape for the brief's principle "the model may recommend; the workflow engine executes", and it
is why nothing the model says can place a call or send a message by itself. What is missing is a **named, validated,
recorded** interface between the model and those actions. Today there is no tool registry, no schema validation of
model-written arguments (only `ToolCall.args()` returning `{}` on bad JSON), no permission check per tool, and no
execution record. `web_search`'s query is deliberately never logged (it can name the caller's city).

## 2. Architecture map

| Brief layer | Where it lives | Status |
|---|---|---|
| 1 Business workspace | `workspaces`, `memberships (owner/manager/viewer)`, `dashboard/business.py` (profile, offerings, industry), row-level security on every workspace table | **Exists** |
| 2 Employee configuration | `employees`, `employee_versions` (frozen prompt, settings, fact_ids), `voice`, `booking`, `callout_settings`, catalogue/templates | **Exists**; **no model/provider setting** (see 3.1) |
| 3 Instructions and prompt | Instructions tab, `compose.py`, `effective_prompt.py` shared by agent and dashboard | **Exists** (phase 1) |
| 4 Orchestration | `exotel_app.py` (3,454 lines): `LoopbackCall` runs STT turn → context → LLM → filters → TTS; guards in `sanitize.py`, `exit_intent.py`, `silence.py`, `barge_in.py`, `goals.py`, `questions.py` | **Exists** but one file, no named stages |
| 5 Tools | `search.py` only; markers; post-call extraction | **Partial** (section 3.2) |
| 6 Knowledge and memory | `facts.py` (keyword retrieval), `ingest.py`, `knowledge_sources`, `caller_memory.py`, `conversation.py` | **Partial** (3.4, 3.5) |
| 7 Voice and communication | Vobiz (live) and Exotel (older) telephony, Sarvam STT websocket, Sarvam/Cartesia TTS, WhatsApp Cloud API | **Exists** (3.6) |
| 8 Workflows | `dialer.py`, `calls_out.py`, `campaigns.py`, `pipeline_*.py`, SQL `claim_*` functions | **Exists**, but per feature (3.7) |
| 9 Observability and evaluation | `ops.py` + SQLite `calls.db`, Postgres call records, `usage_log`, `failures.py`, Actions tab, `eval_employee.py` | **Partial** (3.8, 3.9) |
| MCP | none: no client, no server, no mention in code or config | **Missing**; **not pretending** |

## 3. Findings by area

### 3.1 Models and providers (brief section 3)

- **Exists:** `voice_agent/llm.py`. `GroqLLM` and `SarvamLLM` (a subclass: same OpenAI-format client, other address, key
  header, reasoning field, usage request). `make_llm(settings)` builds one from `LLM_PROVIDER`, `LLM_MODEL`,
  `LLM_TEMPERATURE`. Streaming, tool-call reassembly (`_ToolCallParts`), finish reasons, token usage, 429 body logging, a
  per-model minimum reasoning effort. Models seen in code: `openai/gpt-oss-120b/20b`, `qwen/qwen3.6-27b`, `qwen3.8-27b`,
  `qwen38-27b` (Sarvam). Max tokens 500 including reasoning.
- **The same client is not the only LLM caller.** Five places ask a model: the call itself (`exotel_app.py:968`),
  the post-call details (`details.py`), the WhatsApp brain (`whatsapp_brain.py`, its own `reply`/`complete`), the hire-flow
  assistant (`assistant.py`, Sarvam, daily-limited by `usage.py`) and the desk prototype (`main.py`). Each builds its
  request on its own; there is no shared timeout, retry or cost policy beyond what `GroqLLM` has.
- **Partial:** the model is chosen **once for the whole server** by environment variables. No business or employee can
  have its own, and nothing in the dashboard shows it. The model that served a call *is* recorded, in the call's cost
  rows (`call_cost.py`: "sarvam:qwen38-27b"), so a switch is visible afterwards in cost, not as a change event.
- **Retries:** the Groq SDK retries on its own and only the 429 body is logged; there is no Callvilo-level retry,
  fallback provider or circuit breaker. A paid-service failure (credit, key) is recognised (`failures.py`) and ends the
  call with the call-back clip; that is the only provider-failure policy.
- **Missing:** a provider-independent interface above `GroqLLM` (the OpenAI chat format is the de facto interface and
  works for both providers in use; Anthropic or Gemini would need an adapter), per-employee model settings, a
  model-change record, tool-support and context-budget as data.

### 3.2 Tools and function calling (brief sections 4, 5, 6)

- **Exists:** the OpenAI `tools` format in (`stream_reply(..., tools=[SEARCH_TOOL])`), `delta.tool_calls` out, a
  `tool` message back (`search.tool_messages`). `CallSearch` enforces the limits whatever the model does: cap per call, hard
  timeout, trimmed snippets, one search a turn (a second request in the same turn is not run and is logged).
- **Exists, and good:** failure is never turned into a claim. A failed or empty search plays `SEARCH_FAILED`.
  `exit_intent`, `sanitize.ReplyFilter` and the `never_say` list stop markers and leaked reasoning reaching the caller.
- **Missing:** registry, schemas for anything but `web_search`, a permission engine, an execution record (id, status,
  duration, redacted arguments), a tool test page, per-employee tool sets (every employee gets `web_search` when the
  server has a Tavily key), idempotency keys for model-requested actions (there are none, because no model-requested
  action exists yet).
- **Consequence for the brief:** the "Tools & Functions" tab, a registry and execution log would show **one tool** plus
  the system actions (callback, booking, WhatsApp, Pipeline calls) that exist as workers, not as model tools. Giving the
  model *more* tools is a product decision with latency, cost and safety effects on a live phone call (a tool round
  trip adds a full LLM request, 0.5-1.5 s, and Groq's per-minute token limit is already the binding constraint). The
  honest first step is a registry that **describes what exists** (the search tool, the end-call marker, the team
  handover marker, and the workers) and records each use, before any new model-callable tool is added.

### 3.3 The per-turn loop (brief section 7)

- **Exists:** `LoopbackCall` in `exotel_app.py`. Events in: audio frames, STT partial/final. Per turn: identity and
  business resolved at call start by `routing.py` (a warm cache keyed by the dialled number), employee version from the
  database, per-turn system notes (`effective_prompt.py`), facts, the model, the filters, TTS, call memory update.
  Bounded: one tool round per turn, `EMPTY_REPLY_TRIES` retries on an empty reply, silence watchdog, barge-in, a 10-minute
  call cap, credit and wallet guards.
- **Partial:** the stages are real but not named in code or in the trace. `exotel_app.py` is one 3,454-line module; the
  stage boundaries the brief lists (context assembly, tool selection, permission validation, result processing) are
  inline. Splitting it is a risk to a live voice path with no benefit to callers, so this audit does **not** propose a
  rewrite: the proposal is to **emit named stage events** from where they already happen.

### 3.4 Knowledge and retrieval (brief section 8)

- **Exists:** `facts.py` keyword retrieval (topic, keywords, text words), a glossary from the template (caller's language to
  the documents' words), inverse-frequency weighting above `ALL_FACTS_BELOW`, pinned facts every turn, `TOP_K`.
  `ingest.py` reads sites and files into suggested facts; the owner approves (phase 2/5: topic, valid-until, checked,
  document approval). Facts from unapproved documents and expired facts stay off calls. The grounding checks
  (`grounding.py`) require drafted facts to quote their source and carry only numbers the quote has.
- **Not embeddings, on purpose:** the module's own text says so ("move to embeddings when the store outgrows a screen").
  The repository holds no vector store, no reranker. For the tens to low hundreds of facts per employee in production,
  the trade-off was right; a vector store is **Proposed** only if a business outgrows it (see questions).
- **Partial source tracing:** each turn stores the facts the model was given and which it used (`turns.facts`, `turns.used`
  in `ops_store.py`, guard "unsourced claim"). Today that is in `/ops` (internal, SSH tunnel); the business has no per-answer "which records influenced this" view
  (`dashboard/knowledge_health.py` reports on the facts, not on answers).
- **Prompt-injection posture:** facts and website text are owner-reviewed before a caller can hear them (strong). Web
  search snippets reach the model as a `tool` message with an instruction to answer from them (acceptable, but they are
  not fenced as untrusted data). Caller speech is, by design, untrusted: it only produces text, never an action.

### 3.5 Memory and context (brief section 9)

- **Exists:** in-call memory, `conversation.py` (last 20 turns or about 1,200 estimated tokens; a cut-off reply is kept as
  its heard part plus a marker). Cross-call memory, `caller_memory.py` (CALLER_MEMORY): for a returning number, the last
  3 calls and 5 leads in the dialled workspace only (row-level security), 90 days, built once per call, never cached across
  calls, details marked "not yet confirmed", time-words dropped as stale, and (phase 1) a remembered name is confirmed before
  it is used. Per-call checklist `goals.py`.
- **Isolation:** memory is read through the agent's database role with the workspace set, so a caller's history cannot
  cross businesses; the cross-business test exists for tables, and `caller_memory` reads only `calls`/`leads`.
- **Partial:** each remembered item has a source (the lead/call it came from) and a confirmation state implicitly, but there
  is **no memory record of its own**: no expiry or retention setting per item, and no page where an administrator sees
  "what the AI remembers about this number" apart from the Leads and Conversations pages. Retention today: ops history
  90 days (`KEEP_DAYS`), `LOOKBACK_DAYS = 90`.

### 3.6 Voice (brief section 10)

- **Exists:** Sarvam realtime STT websocket with server VAD (partials as a "speaking" signal only, finals as the
  transcript); `barge_in.py` (echo versus caller, pause then verdict by acknowledgement/stop-word lists in every language);
  `silence.py`; `exit_intent.py` and `goodbye.py` (a clear closing signal stops questions and ends the call); TTS Sarvam
  Bulbul / Cartesia, per-employee voice (`employees.voice`), dead-air trimming; recordings, `recording_store.py`;
  transcripts per turn; language holding (`language.py`, HOLD_LANGUAGE); spoken times.
- **The voice setting is real and shown** (employee page, catalogue voices); speed and style are not per-employee settings.
- **Known limits (from memory, not re-measured):** Sarvam VAD late by about 1.1 s on one measured call; Cartesia pauses
  300-500 ms; Groq's token limit per minute binds on fast calls.

### 3.7 Workflows and automation (brief section 11)

- **Exists:** `calls_out` queue and `dialer.py` (claims inside business hours, with tries, gaps, do-not-call, credit, one
  at a time per business; a call whose placement is unknown is never re-sent), `campaigns`, the Pipeline rules (each with a
  switch), `pipeline_wa_auto`, `pipeline_bookings` (unique open booking per person and track, unique admission), `rent`/
  `auto_release` workers, the WhatsApp worker's claim, hourly and daily reply caps, pause on handover.
- **Idempotency:** achieved by claims and unique indexes (53 lines using `UNIQUE`, `ON CONFLICT` or the word idempotent across the migrations and modules) instead of idempotency keys; the
  Vobiz purchase call is explicitly never repeated (`vobiz_api.py`).
- **Partial:** there is **no generic workflow definition** (trigger, condition, action as data); each feature is its own
  worker. MayInKrish-specific behaviour is in the Pipeline module, not the universal engine, but the Pipeline *is* an
  education-placement-shaped workflow set. A reusable "workflow template" layer is **Proposed** (Phase 5) and should be
  built over these workers, not replace them.

### 3.8 Integrations and secrets (brief sections 12, 13)

- **Exists:** the Actions tab (phase 3) shows per employee the phone line, credit, WhatsApp, Google Calendar and Sheet,
  and team updates as ok/warn/bad/none, with last failures. Google tokens are sealed (AES-GCM, bound to the workspace id,
  `gcal.py`); SMTP and platform keys live in the server's `.env` and are never shown; the dashboard never displays a key.
  `failures.py` makes a credit or key failure visible on Home.
- **Partial:** health is computed from the records that exist, so an integration nobody used recently shows "none", not
  "healthy". There is no probe of an integration. Roles are `owner / manager / viewer` at workspace level, not per tool.

### 3.9 Observability and evaluation (brief sections 14, 15)

- **Exists:** `ops_store.py` SQLite `calls` and `turns`: transcript, STT language, reply, raw reply, facts given, facts
  used, guards that fired (repeat, sanitizer, search, empty reply, unsourced claim), per-stage timings (`llm_first_ms`, ...),
  90-day retention. `usage_log` rows per call (line, STT, TTS, LLM, details) with real cost. Postgres call records for the
  dashboard (transcript turns, lead, outcome, questions without a fact). `eval_employee.py` scores retrieval offline.
- **Missing:** a customer-facing **trace**: the internal `/ops` has most of it, but it is not tenant-scoped (no login by
  design, reached through an SSH tunnel). Tool/action executions are not records. No scenario-test harness per employee
  (test calls are browser-only and cost money), so none of the brief's seven Karthik scenarios can be run as an automated
  pass/fail with history. The unit and integration suite is large (114 `test_*.py` files; the deploy script's
  `OFFLINE_TESTS` and `LOCAL_TESTS` run before each push) but it tests code, not an employee's behaviour on a script.

## 4. Brief's acceptance criteria against today

| # | Criterion | Today |
|---|---|---|
| 1 | Existing infrastructure documented | This file and AI_EMPLOYEE_2_AUDIT.md |
| 2 | Model configuration visible | **No** (server-wide env only) |
| 3 | Effective prompt inspectable | Yes |
| 4 | Business instructions editable | Yes |
| 5-8 | Central tools, schemas, permissions, observable executions | **No** (one tool; no registry or records) |
| 9 | Failed tool calls handled | Yes for `web_search` |
| 10 | Duplicate actions prevented | Yes for workers (claims, unique indexes); n/a for model tools |
| 11 | Retrieval traceable | Partial (`/ops` internal only) |
| 12 | Memory isolated | Yes (RLS); no memory page |
| 13 | Interruptions handled | Yes |
| 14 | Call lifecycle | Yes |
| 15 | Workflows configurable | Per feature switches, not as data |
| 16 | Integrations show health | Partial (from records, no probe) |
| 17 | Businesses isolated | Yes (RLS, tested) |
| 18 | Existing employees keep working | Required by every phase |
| 19 | Dashboard reflects runtime | Prompt yes; model, tools no |
| 20 | Regression tests for critical workflows | Code yes; employee scenarios no |

## 5. Proposed phases (Proposed: nothing below is built; each needs your approval)

Ordered by value to a business and by risk to the live phone line. Every phase keeps the voice path unchanged unless said.

1. **Model and provider visibility.** One `agent_models` record (provider, model, temperature, max tokens, tool support) with
   a change log; the server default becomes the first row; the Models tab shows what the agent *actually* used for the
   last calls (from cost rows) and who changed it. Per-employee override behind a flag, **off** until you ask: switching a
   live employee's model is the riskiest knob (Qwen replies cut off on 8 Dec). No new provider adapter yet.
2. **Tool and action registry that describes what exists.** A code registry (id, display name, category, read-only or
   changes something, schema, timeout, needs: integration, version) with `web_search`, end-call, team handover, and the
   workers (callback, booking, WhatsApp, Pipeline call). An `agent_actions` log (id, call, tool, status, duration,
   redacted arguments, result summary, error) written from the places those already happen. A Tools tab on the employee
   page reading the registry and the log. **No new model-callable tool and no change to any call.**
3. **Trace and sources for the business.** The turn's facts given and used, guards, timings and the actions above, shown
   per call on the Conversation page, scoped by workspace (what `/ops` has, behind login). Stage names emitted from the
   existing code, not a refactor.
4. **Memory page and retention.** A read view of what the AI knows about a number (from `leads`/`calls`), the retention
   setting per workspace, delete on request. No new store.
5. **Scenario tests per employee.** Scripts of caller lines with expected checks (price → team handover, goodbye → call
   ends, 9 AM call-back respects hours, name asked when unsure), run offline against the **real prompt and retrieval** with a
   recorded or fake model, plus an opt-in paid run. Results and history on the Testing tab.
6. **Workflow templates over the existing workers**, and integration probes. Only if 1-5 show the need.
7. **Full regression, security and isolation run, then a read-only production check** (as phase 5 of the first program).

## 6. Questions before Phase 1

1. **Per-employee models:** should an employee ever be able to choose its own model, or only the server default with a
   visible history? (Recommendation: visible default first, per-employee later, admin-only.)
2. **New model tools:** do you want the AI to call tools mid-call (check calendar, send a WhatsApp, create a callback) or keep
   those as post-call workers? The first is faster for the caller to be told "done", but each adds latency and risk.
   (Recommendation: keep workers; add a read-only calendar check only if booking on the call needs it.)
3. **Embeddings:** is any business near the size where keyword retrieval misses (hundreds of documents)? If not, skip.
4. **MCP:** any named external service you want to connect? Without one, MCP stays unbuilt.
