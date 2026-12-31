# Call deletion (Phase 2: the backend, 31 Dec 2026)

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
| `leads` | **kept**; see below |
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

### The lead

A lead's details have no per-field source, so migration 0086 starts noting one (a trigger; no behaviour changes): which detail keys, and
whether the outcome or the call-back time, a **person in the dashboard** changed. On deletion the lead stays (its number, owner, done state), what
a person set stays, and **what only the call put there goes**: the other details, the outcome, the call-back time, the link. A lead from a
WhatsApp chat is the chat's and is only unlinked. **Limit:** a lead edited by a person *before* 0086 was applied is not recognised as edited
(nothing recorded it), so its details are treated as the call's.

## What a transaction cannot reach: the outbox and its two workers

| Step | Who | What |
|---|---|---|
| `storage` | the dashboard (`process_storage`) | deletes the recording from Supabase Storage, **checks it is gone** (a delete that answers "ok" and leaves the files fails the step), drops the dashboard's cache |
| `agent` | the phone agent (`call_cleanup`) | removes the recording's four files (the timeline first) while holding the uploader's lock, removes the call from its own history (`data/calls.db`) and live view, then deletes the Supabase copy again and checks, so the uploader cannot put it back |
| `calendar` | **no worker yet** | recorded as pending when the lead has a Google Calendar event (its description holds the call's summary); until a worker exists the deletion is never reported complete |

Each step is claimed for five minutes (a lease), done, and reported. A failure is tried again after 30 s, 60 s, 2 min ... and after six tries
the step is `failed` until `retry()` puts it back. Only a class name is kept of an error. Every step is safe to repeat.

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
- **The Google Calendar event** and **the Pipeline's Google Sheet** are not cleaned yet (the calendar step has no worker; the sheet is
  rewritten from the database on its next sync). Until then the deletion is not reported complete when an event exists.
- The agent must be running (with `CALL_DELETION=1`) for its step: until it does the deletion stays "in progress", honestly.
- Per-call log files under `logs/` (latency figures, no transcript) are not removed.
- Tombstones are kept indefinitely (an identifier and a date); a prune is not built.
- No bulk deletion: not introduced until single deletion is verified.
