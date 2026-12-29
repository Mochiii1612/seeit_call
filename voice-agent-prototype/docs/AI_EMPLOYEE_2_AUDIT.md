# AI Employee 2.0: audit of what exists (Phase 0, 29 Dec 2026)

This audit covers the Callvilo dashboard (`dashboard/`), the phone agent (`exotel_app.py`, `voice_agent/`) and the
database (`dashboard/migrations/`, production checked read-only). It was written before any structural change.
Each gap ends with the phase that would close it.

## 1. How an employee's prompt is built today

When an employee goes live or is published, `dashboard/compose.py compose()` builds the system prompt and
freezes it into `employee_versions.system_prompt`, together with `settings` and `fact_ids`
(migrations/0001). The sections, in order:

| Section | Comes from | Who edits it |
|---|---|---|
| `# Identity` | `catalogue.job(...).identity`, with the name, business and city | Hire flow: name and business |
| `# Business` | `employees.instructions` (at most 15,000 characters, `compose.instructions_block`) | The Pipeline's **Train the AI** page only (`dashboard/pipeline_train.py`), so only in Pipeline workspaces |
| `# Batches` | `pipeline_batches` | Train page, Pipeline only |
| `# Style` | Template JSON (`voice_agent/assets/templates/*.json`), with the owner's style choice | Nobody (code) |
| `# Task` | Steps, strictness, details to collect, unknown-question action | Employee page, Call settings |
| `# Situations` | Template JSON | Nobody (code) |
| `# Guardrails` | Template JSON, plus the owner's "never say" lines | Template: nobody. Lines: Call settings |

- **No dashboard page shows the prompt.** No template reads `system_prompt`, so the owner can't see what the
  AI is told. → Phase 1.
- The Business section (the owner's own words) is reachable only from the Pipeline. Other workspaces have
  no way to write instructions. → Phase 1.
- A version's prompt is frozen, so a change in the Train page reaches calls only after Publish. That is
  correct, but the page doesn't make it obvious. → Phase 1.

## 2. What the agent adds during a call (invisible in the dashboard)

These are system messages added per call or per turn, on top of the frozen prompt:

| Layer | Where |
|---|---|
| Facts, plus the honesty rule ("only say what the facts say") | `exotel_app.py facts_and_honesty`, `call_notes`, `turn_instructions` |
| How to sound in the caller's language (example lines) | `language_note`, the template's `style_notes` |
| Time in India, the caller's city, searches left, and the closing reminder | `turn_instructions`, `reply_reminder` |
| Caller who called before (last call, known details, call back due) | `voice_agent/caller_memory.py note` |
| Booking times, or call-back hours | `voice_agent/booking.py booking_note`, `call_hours_note` |
| Goals checklist | `voice_agent/goals.py` |
| Outbound calls: why we're calling, opening line, step notes | `voice_agent/outbound.py note`, `pipeline_opening`, `pipeline_note`, `campaign_prompt` |
| Campaign scripts | `voice_agent/campaign_script.py note`, `opening` |

These are platform rules (Layer A/B in the brief). Many of them are tested against real calls and
should stay protected, but **nothing shows they exist or what they say.** The dashboard can't preview the
effective prompt for an inbound or an outbound call. → Phase 1: one shared builder (`voice_agent/effective_prompt.py`)
that both the agent and the dashboard call, so the preview is exactly what the agent sends.

**Conflict found while preparing Karthik 2.0:** for a number that called before, `caller_memory.note` tells the AI
to greet the caller by their remembered name in its first reply. Karthik 2.0 (Part 3.3) says not to assume
it's the same person. Karthik's text now says to ask the name when unsure or when they say they're someone
else. The note itself is shared by every business, so changing it is a product decision (see the questions at
the end).

## 3. Versions

- `employee_versions` keeps the number, settings, frozen prompt, fact_ids, greeting clip, who published it and when.
- The Versions panel (`templates/employee.html versions_panel`) shows only the number, date and who.
  There is **no diff, no restore, no change summary and no draft state**. Unpublished edits are simply the
  employee row.
- `employee_instructions` (migrations/0049) keeps every save of the Train-page text and can restore one.
  It is Pipeline only.
- **No record shows that the agent loaded a version.** The agent reads the live version per call
  (`voice_agent/employee_db.from_version`, through routing with a warm cache). Publishing is a single
  transaction, so a failed publish keeps the old version, but the dashboard can't say "live in calls since …".
  → Phase 1.

## 4. Knowledge

| Exists | Table / code | Missing |
|---|---|---|
| Facts (topic, text, keywords, pinned, enabled, flagged + reason, source) | `facts` | Verification status, expiry, category, language, who checked it |
| Website and files read into suggested facts | `knowledge_sources` (website / file / manual; pending / ready / failed + error), `dashboard/knowledge.py` | Pages found, excluded pages, re-sync history, freshness shown to the owner |
| Questions the AI couldn't answer | `unanswered_questions` (+ resolved_fact_id), `fact_gaps` (hire v2) | Suggested answer, approval, FAQ made from it |
| Courses and batches | `pipeline_batches` (Pipeline only) | A general products/services record for every industry |
| Brochures and resumes | `pipeline_files` (Pipeline) and `knowledge_sources` files (employee) | One document library with approval, version, expiry and processing status |
| (none) | (none) | FAQs, policies, pricing records, Knowledge Health |

→ Phase 2.

## 5. Pricing

- There is no pricing setting. An uploaded price list becomes ordinary facts, and the AI says prices from facts.
- MayInKrish's "never talk about fees" rule lives only as text in Karthik's instructions, plus one code guard:
  an approved WhatsApp message whose text mentions the fee is never sent (`pipeline_whatsapp.py`, `pipeline.asked_price`,
  tested in `test_pipeline_whatsapp.py`). This is why the student brochure's v1 ("you pay the fee only after you
  are placed") can never go out: v2 has no fee line, and if v2 were ever paused the brochure waits instead of
  falling back to v1.
- → Phase 2: a pricing policy per workspace (disclose / ranges / human-only / selected products) with a per-employee
  override. With human-only, price facts are kept out of the prompt and a price question opens a team to-do.
  MayInKrish is human-only; every other business keeps today's behaviour (approved prices may be said).

## 6. Actions

What an employee may do is controlled in several places:

- `callout_settings`: callbacks, reminders, hours and tries.
- `BOOK_ON_CALL` and the calendar connection: bookings.
- `whatsapp_numbers` and the WhatsApp AI switch: chat replies.
- `workspaces.pipeline_rules` and `pipeline_wa_auto` rules: Pipeline calls and WhatsApp per outcome.
- `campaigns`: bulk outbound.
- The `TEST_CALLS` and `OUTBOUND` server flags.

**No page shows, per employee, what it may do, whether the integration behind it works (Vobiz, WhatsApp,
Calendar, Sheets), and when it last ran or failed.** The records for that already exist (`outbound_calls`,
`whatsapp_messages`, `pipeline_events`, `activity_log`, `wallet_alerts`). → Phase 3.

## 7. Business isolation

- Every workspace table has row-level security; production was checked on 29 Dec. The only tables without it
  are global: `users`, `sessions`, `otp_challenges` and `schema_migrations`.
- Every dashboard query runs inside `db.workspace(...)`, which sets the workspace.
- The agent reads through `voice_agent/agent_db.py` with its own role.
- Phase 5 adds a cross-business test for every new table.

## 8. Karthik 2.0: the parts that describe the system, not the call

Condensed Karthik 2.0 keeps the caller-facing parts (1-15, 18, 21, 24, 27, 28). The other parts describe what Callvilo
does around the call:

| Karthik 2.0 part | What exists | Gap → phase |
|---|---|---|
| 16 Student lifecycle | Pipeline segments and stages (P1-P6, migrations 0049-0070), Enrolled only by the team | Names differ slightly from the brief's list → Phase 4 (labels per industry) |
| 17 College lifecycle | HOD segments, meeting bookings (0073: requested / proposed / booked / completed / cancelled) | "Proposal / Discussion" and "Partnership confirmed" stages → Phase 4 |
| 19 Follow-ups and cancellation | `pipeline_calls` rules (short call back, interest follow-up, resume chase, batch and meeting reminders, feedback), each with a switch; to-dos close when superseded | Shown per employee → Phase 3 |
| 20 Enrolment | Mark enrolled + batch, batch reminder, feedback call | Done |
| 22 Post-call record | Call outcomes (0072), details, summary, intent, interest, next step, recording, transcript | Done |
| 23 Human tasks | `pipeline_tasks` with owner team or ai, due dates and results | Priority and assignee → Phase 3 |
| 25 Confirm only after success | WhatsApp statuses (sent is not delivered), bookings by the team only, the AI's "we will send" rule | Done |
| 26 Prompt management in the dashboard | Train page with save history (Pipeline) | Drafts, publish confirm, preview, restore, runtime sync → Phase 1 |

## Questions for the owner before Phase 1

1. **Greeting a returning caller by name:** keep it (friendly, usually right), or for every business greet without a
   name until the caller confirms who they are (Karthik 2.0, Part 3.3)?
2. **Business instructions:** one text for the whole business, shared by all its employees, plus each employee's own,
   or only per employee as today?
