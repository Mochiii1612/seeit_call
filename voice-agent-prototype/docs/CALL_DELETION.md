# Call deletion (Phase 2 backend and its hardening, 31 Dec 2026)

One authoritative way to delete ONE call, inbound or outbound, and everything that belongs to that call alone. **Nothing offers it yet**:
the buttons, the confirmation and the per-page integration are a later phase and must call `dashboard/call_deletion.delete_call()` and
nothing else. Local only; no production migration, no flag turned on.

| Part | Where |
|---|---|
| The service (authorise, delete, status, retry, the storage step) | `dashboard/call_deletion.py` |
| The transaction, the tombstone, the outbox, the guards | `dashboard/migrations/0086_call_deletion.sql` (`delete_call()`) |
| The phone agent's step (files, its own history, Supabase last) | `voice_agent/call_cleanup.py` |
| Switch | `CALL_DELETION=1` (dashboard.env, and the agent's environment); off, nothing is cleaned and nothing says it is complete |
| Rollback (by hand) | `docs/CALL_DELETION_ROLLBACK.sql` |
| Test | `test_call_deletion.py` |

## The flow

`delete_call` -> authorise (owner or manager of the signed-in session's workspace; checked in Python and again in the database, from
`memberships`) -> **one transaction** -> after the commit the dashboard's cached copy is dropped -> the two workers finish the rest.

The transaction (all or nothing; every dependency is counted afterwards and one left behind undoes it all) takes the call's row lock first,
so a second request waits and then finds it done:

| Where | What happens |
|---|---|
| `calls`, `transcript_turns`, `usage_log`, `action_runs` | deleted (the existing cascade) |
| `unanswered_questions` | deleted (the caller's question text) |
| `pipeline_events`, `pipeline_call_outcomes` | deleted (the Pipeline's timeline entry and call outcome: summary, intent, notes are only that call's) |
| `outbound_calls` (the work item) | **kept**, redacted: result text, hangup cause, carrier id, answered time, link to the call. Its status, number, rule, due time, lead, campaign contact and booking stay |
| `outbound_calls` whose permission was given on that call | **kept**; the consent conversation text and the link go; `consent_at` (when) stays |
| `task_runs` of the dialler's attempts at it | **anonymised**: identifier and key removed, status, timing, category, capability kept |
| `leads` | **kept**; see "Protected leads" below |
| `pipeline_people`, `pipeline_tasks`, `campaign_contacts` | untouched (shared state; no business decision is reversed) |
| `credit_ledger`, `call_finance` | **kept** (money is a legal record); the link to the call is cut |
| `do_not_call` | **kept** (opt-outs are evidence) |
| `call_tombstones` | the carrier's call identity is written, so a late write or a retry by the agent can never bring the call back |
| `call_cleanups` (the outbox) | one row, for what a transaction cannot reach |

### Deleting a call is not revoking consent

A do-not-call entry, the time a person gave permission (`consent_at`), and the opt-out itself are **compliance records**, not call data:
they say a person must not be called, or that they agreed to be. Deleting a call removes the *conversation* (its words, summary,
recording); it never removes the fact that someone opted out or when permission was given, and it can never put a number back on a list. Erasing
a person's consent evidence, if they ask for that, is a different request, with its own rules, and is not done by deleting a call.

### Protected leads

A lead's details have no per-field source, so deletion works on what is **known**, never on what is guessed. Migrations 0086 and 0087 start noting,
with triggers and no change to how anything works: whether the **phone agent** made the lead (`leads.call_derived`: the agent's own database role
is the only thing that writes a lead from a call, and no other role can set the mark), and which detail keys, and whether the outcome or the
call-back time, a **person in the dashboard** changed (`team_fields`, `outcome_by_team`, `callback_by_team`).

| The lead | On deleting its call |
|---|---|
| made by the phone agent after 0087, details nobody changed | the lead stays (number, owner, done state); the details, outcome and call-back time the call alone put there go |
| the same, but a person changed a detail, the outcome or the call-back time | what the person set stays; the rest goes |
| **made before 0087** (provenance unknown), made by hand, or from a WhatsApp chat | **protected**: only the link to the call is cut; every detail, the outcome and the call-back time stay |

Unknown is protected: a lead that existed before 0087 may have been edited by a person (nothing recorded it), so its manually entered information is
never removed because the history is missing. The cost is that a legacy lead can keep what the call said; a later phase can offer the owner an explicit
"also clear this lead's details" choice for it.

## What a transaction cannot reach: the outbox and its workers

| Step | Who | What |
|---|---|---|
| `storage` | the dashboard (`process_storage`) | deletes the recording from Supabase Storage, **checks it is gone** (a delete that answers "ok" and leaves the files fails the step), drops the dashboard's cache |
| `agent` | the phone agent (`call_cleanup`) | removes the recording's four files (the timeline first) while holding the uploader's lock, removes the call from its own history (`data/calls.db`) and live view, then deletes the Supabase copy again and checks, so the uploader cannot put it back |
| `calendar` | the dashboard (`process_calendar`) | see below |
| `sheet` | the dashboard (`process_sheet`) | see below |

Each step is claimed for five minutes (a lease: a worker that dies leaves it to run out and the step is claimed again), done, and reported. A failure
is tried again after 30 s, 60 s, 2 min ... and after six tries the step is `failed` until `retry()` puts it back. Only a class name is kept of an error.
Every step is safe to repeat. Which role may claim and report which step is decided by the connection's login role: the dashboard's for `storage`,
`calendar` and `sheet`, the agent's for `agent`.

### The Google Calendar event

When the lead had an event (`calendar_state = 'added'`), the transaction records which event (the lead's fixed id) and **what to do with it**, decided
on what is known: the event is **deleted** if the booking was the call's alone (the lead is call-derived and no person set the call-back time), and
**cleaned** otherwise (a person set the time, or the lead's source is unknown: protected). Cleaning rewrites only the title (from what the lead now
holds, or "Appointment") and the description (one fixed sentence); it carries no phone number, details, summary, link to the conversation or mention of
the call, and the event's time is not in the change. The worker reads the event back and the step is done only if it is gone (delete) or reads as
rewritten (clean). An event the owner already removed counts as done. A revoked or disconnected calendar, Google not answering, or a change Google
accepts and does not keep, fails the step by class name; reconnecting the calendar and asking for a retry finishes it. Only the Callvilo calendar's own
event named in the outbox is touched, never another event. After a delete the lead no longer says it has an event.

### The Pipeline's Google Sheet

The sheet is built from the database and rewritten whenever its lists change, so the call's line ("All calls") disappears on the next sync by itself.
When the deleted call had a Pipeline entry and the workspace has a sheet, the step makes that happen now **and checks it**: it reads every tab back
and compares it, cell for cell, with what the database says the sheet should hold; only a match is done. Other rows and tabs are rewritten from the
same database, so they come out as they were. A sheet that is disconnected, revoked or gone fails the step (the copy is in the owner's Drive and
cannot be reached) until it is reconnected and a retry is asked for. The person's own summary is shared Pipeline state and stays.

### Server logs, and what cannot be recalled

There are **no per-call log files**: the phone agent logs to the system journal (and to stdout on a laptop), where one line per call states the call id and the
two phone numbers and the conversation's lines are interleaved with every other call's. Journal entries cannot be edited line by line, so these are
**not** part of the cleanup and are never reported as deleted: the deletion's report says they cannot be edited call by call and rotate out on their own.
The same report always says that **WhatsApp messages already delivered cannot be recalled**. `external_report()` gives, for any deletion: Callvilo,
recordings, calendar, sheet (each deleted, pending, failed or not applicable) and these two (always "cannot recall"), built only from the steps that
have actually been checked.

## The states

| State | Meaning |
|---|---|
| Deletion requested | the request has not committed (never stored: the request and the database deletion commit together) |
| Database records deleted | committed; no step has started |
| External cleanup in progress | a step is under way or waiting to be tried again |
| Cleanup failed: needs a retry | a step gave up |
| **Fully deleted** | **every** step has said it is done (or was not needed). Only now |

## Security

`delete_call()` and its helpers are `SECURITY DEFINER` (run as `callvilo_owner`, which has the row-level-security policies), pin
`search_path`, schema-name every object and may be executed by the dashboard role only (the agent role can run the claim and report helpers for
its own step, nothing else; the role decides which step, the caller cannot choose). The workspace is the session's (`app_workspace()`, set by the
dashboard from the signed-in session): another workspace's call is "not found", a user who is not an owner or manager of it is refused. The new tables
are closed (forced RLS, owner policy only, no grant). The agent refuses a recording name that is not one provider folder and one plain file name under
its recordings folder. The activity log records who deleted a call and when, never anything of the call.

## Known limits

- **WhatsApp messages already sent** cannot be recalled and are never reported as deleted.
- **Technical server logs** (the journal) can mention a call's numbers and words until they rotate; they cannot be edited per call.
- The agent must be running (with `CALL_DELETION=1`) for its step, and the dashboard (with `CALL_DELETION=1`) for the other three: until they do the
  deletion stays "in progress", honestly.
- A calendar or sheet the owner has **disconnected** cannot be cleaned from here; the step fails (it is not hidden) until it is reconnected.
- A **legacy lead** (made before 0087) keeps whatever the call said in its details: protected on purpose, see above.
- Tombstones are kept indefinitely (an identifier and a date); a prune is not built.
- No bulk deletion: not introduced until single deletion is verified.
