# Task runs (Phase 2c-2, Stages A, B, C1, C2 and C3, the Phase 2c-3 read model and the Phase 2d page, 30-31 Dec 2026)

`task_runs` is a business's record of the **attempts** the background workers made for it: the dialer placing a call, the low-credit
email going out, the Calendar adding an event. Stage A is the table and the recorder that fills it; **Stage B hooks the dialer**; **Stage C1
hooks the low-credit email**; **C2 hooks the Calendar worker** (the 120-second loop); **C3 adds the Calendar connect route's first sync and finishes Stage C**. It only records: nothing about any worker changes.

| Part | Where | Switch |
|---|---|---|
| The table, `prune_task_runs()` | `dashboard/migrations/0085_task_runs.sql` | rollback: `docs/TASK_RUNS_ROLLBACK.sql` |
| The recorder | `dashboard/task_runs.py` | `TASK_RUNS=1` (dashboard.env), `./deploy.sh task-runs on\|off\|status` |
| Retention | the daily block of the notices loop in `dashboard/web.py` | the same |

## What a row is, and is not

One row per attempt that has **finished**: Vobiz said yes or no, the mailer took the message or refused it, Google accepted the event
or did not. A claim, a schedule or a pass under way is not an attempt, and nothing is written while one is.

It records *attempts*, not what became of the business operation. Whether the call was answered, the email read, or the event stayed
in the calendar is the domain's own record (`outbound_calls`, `calls`, `pipeline_call_outcomes`, `leads`, `calendar_connections`),
which remains the source of truth and is never copied. A row says: which capability, about which row (an id, no foreign key, so history
outlives it), which try, when it was **due** (`scheduled_for`, so a late attempt shows) and when it **ran**, how it ended (status
`succeeded`, `failed`, `timed_out`, `skipped`, `cancelled` and, if not a success, a category from a closed list) and a short sentence built
from fixed words.

Never stored: phone numbers, email addresses, provider messages, event ids, an exception's text (only its class name, if a plain
identifier). The recorder cleans every sentence, and the table's CHECKs refuse a seven-digit run, `@`, `://` and secret-looking words.

## Who can see and write what

- Row-level security is **forced**; the policies admit only the current workspace. A business reads only its own rows.
- The dashboard role has **INSERT and SELECT** and nothing else; the agent role has **no grant**; nobody has UPDATE, DELETE or TRUNCATE.
- **Platform-only history cannot be stored**: `workspace_id` is not null and `capability_id` must be one of six (`worker.dialer`,
  `schedule.callback_at_agreed_time`, `schedule.visit_reminder`, `schedule.pipeline_follow_ups`, `worker.low_credit_emails`,
  `worker.google_calendar`). The wallets, the loss guard, retention, routing and the rest have no way in.
- A row is unique per (workspace, capability, dedupe key); the same attempt written twice is a no-op.

## How it is written, and what a failure costs

A worker (from Stage B on) appends each finished attempt to a list in memory, and hands the list to the recorder after its pass.
The recorder takes it without waiting, and writes it **after** the pass, by one short-lived task at a time: one transaction per
workspace, each insert in its own savepoint (a row the table refuses costs only itself), the whole batch under 1.5 s. A batch that fails
(a slow, locked or missing table, no database) is **dropped and counted, not retried**. After three failed batches in a row, attempts are
dropped and counted for 60 s, then one batch is tried again; a success closes the breaker. The buffer holds at most 500. Failures are
logged by class name only. An idle pass writes nothing. Flag off: no recorder, no list, no task, the table untouched.

## Retention

`prune_task_runs()` deletes rows **finished more than 90 days ago**, in every workspace, and nothing else. It takes no argument, so nothing
can ask it to delete more; it pins its search path and names every object with its schema. The dashboard calls it once a day, inside the
daily block of the notices loop, **in a section of its own**: if the table or the function is missing or the statement fails, the daily
pruning of old notices and call-back rows and the rest of the pass are untouched, and nothing is retried before the next day. (The notices
loop runs when credits are on, or email and an alert address are set up, as it does in production.)

## The dialer (Stage B)

`dial_once` (`dashboard/dialer.py`) takes an optional `attempts` list (the dashboard's loop passes `task_runs.collector()`, which is `None`
when `TASK_RUNS` is off, and `dial_once` then does exactly what it always did). **The attempt is noted the moment Vobiz has answered, or
not**: `note_attempt` runs right after `calls.make_call` returns or raises, **before** any bookkeeping of the queue row, so the record exists
even if that bookkeeping then fails. A claim is not an attempt (at the moment of the request the row is only `calling`, try 1) and is never noted. The loop hands the
list over after the pass (`task_runs.submit`), also when the pass failed part-way; a pass cancelled by a shutdown writes nothing.

| What happened at Vobiz | The attempt | The queue row (unchanged, the source of truth) |
|---|---|---|
| accepted the call | `succeeded`, "Vobiz accepted the call (try N)" | `calling`, with Vobiz's request id, until the hang-up callback or the agent ends it |
| refused, ours to fix (balance, rate, keys, number) | `failed` / `refused`, "back in the queue, the try does not count", the reason in our words | `queued`, the try given back |
| refused for good | `failed` / `refused`, "given up", the HTTP code | `gave_up` |
| no answer, or a 5xx | `failed` / `unclear`, "may have gone out, so it is not sent again" | left `calling`, never resent |
| an unexpected error | `failed` / `internal_error`, the class name only (and the error goes on exactly as before) | as before |
| mock mode, a wallet-held pass, a cancelled pass | **nothing** | as before |

What became of the call (answered, busy, no answer, the outcome) is **not** copied: it stays in `outbound_calls`, `calls` and
`pipeline_call_outcomes`. A call refused and given back and tried again is **two** attempts (the queue's try count goes back to 0, so the
key is the pass's time, not the try number): `try:{queue id}:{the pass's time in microseconds}`.

An attempt is recorded under the rule that scheduled it: a call-back as `schedule.callback_at_agreed_time`, a visit reminder as
`schedule.visit_reminder`, a Pipeline call as `schedule.pipeline_follow_ups`, a campaign call as `worker.dialer`, with `scheduled_for` the
time it was due. These are read from the queue row **by the recorder after the pass** (`resolve`), so the dialer reads nothing extra while
it places calls; a queue row already pruned leaves the attempt under `worker.dialer` with no due time.

## The low-credit email (Stage C1)

`credits.send_alerts` takes an optional `attempts` list (the dashboard's loop passes `task_runs.collector()`, `None` with the flag off, and
`send_alerts` then does exactly what it always did). **The attempt is noted right after the mailer has answered**, not when the alert is
claimed: the claim is `credit_alerts`, written first and never given back (a failed send is **not** retried and the owner is not warned
again that day; that existing behaviour is untouched, and a failed attempt here is its only visible trace).

Only a mailer that really sends is recorded (**SMTP**). The print sender (a log line) and the disabled one (which never claims) are not.

| What the relay did | The attempt |
|---|---|
| accepted the message | `succeeded`, "the mail relay accepted it". Accepted, **not** delivered or read. |
| said no (refused recipient or sender, bad login, a 4xx/5xx reply to a command) | `failed` / `refused`: definitely not accepted |
| never reached (connection refused, unknown host, a certificate that does not verify, no STARTTLS so nothing sent in the clear) | `failed` / `send_failed`: definitely not sent |
| **every timeout**, a connection that ended or was reset, any other network error | `failed` / `unclear`: **the relay may have accepted it** |
| the address is not an address (refused before any connection) | `failed` / `no_recipient` |
| the owner has no email address (claimed, nothing to send to) | `skipped` / `no_recipient` |
| any other error of ours | `failed` / `internal_error`, the class name only |

All timeouts are uncertain on purpose: a timeout while connecting cannot be told from one after the message was sent, and reporting a
message as definitely failed when the relay accepted it would mislead. No stage tracking was added to the mailer. The classifier is
`dashboard/attempt_outcomes.py` (`classify_mail`); it never uses an exception's text, only its class and our own sentences, so no address,
relay reply or password can be stored. One attempt per claim, so the key is the claim's own: `credit:{threshold in paise}:{India day}`.
Under the capability `worker.low_credit_emails`, subject kind `credit_alert`, try 1, no due time (a claim is not a schedule).

## The Google Calendar worker (Stage C2)

`gcal.sync_one` and `gcal.sync_all` take an optional `attempts` list (the loop passes `task_runs.collector()`, `None` with the flag off; the
function then does exactly what it always did) and hand it over after the pass. Two kinds of attempt, kept apart:

**Event adds** (subject kind `lead`, try = the lead's own try number out of 3). Noted the moment Google has answered or not, before the lead
row is updated, so a failed local update still leaves the record of what Google did. The event id is fixed ("cv" + lead id) and HTTP 409
is "already there", both unchanged: an add whose answer was lost is found again by the next try.

| What happened | The attempt |
|---|---|
| Google gave the event id (new, or 409 because it was already there) | `succeeded`, "Google has the event"; says so when the calendar had been deleted and was made again first |
| Google refused access (401 UNAUTHENTICATED, 403 PERMISSION_DENIED); the connection is marked broken as before and the pass stops | `failed` / `token_revoked` |
| no answer (any network error or timeout): the event may or may not exist | `failed` / `unclear` |
| an answer that is an error (400, 500, quota, a second 404...) | `failed` / `provider_error`; the third says the lead is given up |
| any other error of ours | `failed` / `internal_error`, the class name only; re-raised exactly as before |

**Read failures** (refreshing access, reading the busy times), at most **one row per workspace, step and kind of failure per hour**: key
`read:{step}:{kind}:{hour}`. Different failures in the same hour are different rows, so one never hides another; the same one again is
neither handed over nor written. Revoked access is `failed` / `token_revoked`; no answer is `timed_out` / `timeout`; an error answer is
`failed` / `provider_error`; subject kind `workspace`, no try number. A good read is never recorded (`synced_at` is its record).

`Unreachable` is a new subclass of `CalendarError`, raised for a network error with the **same message** as before, so every existing
handler catches it as it did; it only lets the recorder tell "no answer" from "an error answer". Not recorded because nothing ran: a saved
connection that cannot be read (marked broken, Google not asked), a connection that is not connected, leads a revoked pass never reached.
Event keys: `event:{lead}:{the pass's time in microseconds}`. Capability `worker.google_calendar`. The connect route's own sync is described below.

## The Calendar connect route (Stage C3)

`/settings/calendar/callback` runs `gcal.sync_one` once, right after `gcal.connect` has made the connection, so calls can offer free times at
once. That is the same function the 120-second loop runs, so it is tracked by the same code: the route only **makes a collector**
(`task_runs.collector()`, `None` with the flag off) **before** the sync, passes it as `attempts=`, and **submits it after** the sync's
`try/except`, so what `sync_one` noted is handed over also when it raised (the route's own handling, a log line and a redirect to "connected",
is unchanged). The route records nothing at its own level, and `connect()` is **not** an attempt (the OAuth exchange, the calendar made and the
saved connection are in `activity_log`). A callback that fails before the sync (cancelled, wrong state, unticked boxes, `connect()` raising)
never reaches it, so nothing is noted: no operation of the worker ran. Keys, outcomes and categories are those of Stage C2; with
a lead dated after the connection the callback can note one event add, and with a failing read one read row.

## Stage C at a glance

| Hook | Capability | Subject | Key | Noted |
|---|---|---|---|---|
| low-credit email (SMTP only) | `worker.low_credit_emails` | `credit_alert` | `credit:{threshold in paise}:{India day}` | right after the mailer answered |
| Calendar event add (loop and connect route) | `worker.google_calendar` | `lead` | `event:{lead}:{pass time in µs}` | right after Google answered or did not |
| Calendar read failure (loop and connect route) | `worker.google_calendar` | `workspace` | `read:{step}:{kind}:{hour}` | on the failure, once an hour per step and kind |

Outcomes: `succeeded`; `failed` / `refused` (the relay said no), `send_failed` (never reached), `provider_error` (an error answer),
`token_revoked` (access refused), `no_recipient`, `internal_error` (class name only); `failed` / `unclear` (no answer: it may have gone through);
`timed_out` / `timeout` (a Calendar read with no answer); `skipped` / `no_recipient`. Nothing a provider or an exception said is stored.

## Duplicates and failure isolation

- **The database decides.** `unique (workspace, capability, dedupe_key)` is the one protection that holds across instances and restarts: the
  second copy of a row is counted as a duplicate, never an error. The same list handed over twice, by one instance or two, is one row.
- **Every real attempt has its own key.** Event adds and dialer calls use the pass's time in microseconds, so two real attempts at the same
  lead (a try that was uncertain, then found with HTTP 409; the loop and the connect route at the same moment) are two rows, both true.
- **Reads are bounded twice**: a process-wide set stops a repeat of the same failure in the same hour being handed over at all, and the
  key keeps the table to one row an hour per workspace, step and kind of failure (different failures never hide one another).
- **A tracking failure is the recorder's, never the worker's.** A hook that raises is not possible to reach the worker (the list is only
  appended to); the write happens after the pass in a short-lived task with its own timeout (1.5 s), a failed batch is dropped and counted, three
  failures in a row stop recording for 60 s, the buffer holds 500. A locked, missing or slow table, or a hand-over made while the circuit is open,
  leaves the sync, the email, the call and the redirect exactly as they were.

## Reading the history (Phase 2c-3)

`dashboard/task_history.py` is the one way to read what the workers attempted for a business. It is a read model over `task_runs`: no
table, index or migration was added (the existing `(workspace, finished_at)`, `(workspace, capability, finished_at)` and subject
indexes serve it), it writes nothing, and **no screen uses it yet** (Phase 2d). The domain records (`outbound_calls`, `calls`,
`credit_alerts`, `leads`, `calendar_connections`) stay the source of truth for what became of each operation; this is an observability layer.

| Call | Gives |
|---|---|
| `history(db, workspace_id, capabilities=, statuses=, categories=, subject_kind=, subject_id=, uncertain=, since=, until=, newest_first=, limit=, cursor=)` | a `Page`: `items` (`TaskEvent`), `next_cursor`, `ok`, `reason` |
| `get(db, workspace_id, run_id)` | a `Page` of one attempt, or none |
| `counts(db, workspace_id, since=, until=)` | attempts by capability and status, and how many were uncertain (one query) |
| `capabilities()` | the six hooked capabilities with the registry's own words on what each records |

A `TaskEvent` carries the attempt's id; a task identity `{capability}/{subject kind}/{subject id or workspace}` (the same for every try at
one lead or call); the capability's registry name; subject kind and id; try; `scheduled_for`, `started_at`, `finished_at` (timezone-aware UTC),
`duration_ms` and `late_s` (how long after it was due it finished); the table's own `status` and `error_category`, passed on untouched;
`uncertain` (the table's `unclear`, as a flag to filter on); and the two short sentences. No workspace id, no dedupe key.

- **Tenant.** The workspace is the caller's session argument, never a filter, a cursor or a row; every read runs in `db.workspace(...)`,
  so row security and the query's own `workspace_id` both apply. Another business's subject id, run id or cursor finds nothing.
- **Order and pages.** Newest first by `(finished_at, id)` (oldest first on request); an opaque keyset cursor over the same pair, so a page
  never repeats or skips a row when attempts arrive between pages. Default 50, at most 200. One query a page (limit + 1 rows), one for counts.
- **Never raises.** A locked, slow or missing table gives `ok=False, reason="unavailable"` within 2 s (class name logged, never the text);
  an unknown capability, status or category, a bad cursor, a naive datetime or a limit that is not a number gives `reason="bad_request"`
  without touching the database; no rows is an ordinary empty page.
- **Safe to show.** The table refuses numbers, addresses, URLs and secret-looking words; the reader cleans the two sentences again, so one
  the rules would refuse is shown empty. Only capabilities in `task_runs.HOOKED` are read.

## The Task history page (Phase 2d)

`/tasks` ("Task history", under Workspace in the menu) shows a business what its background helpers did and whether each is healthy. It is
`dashboard/task_view.py` (the presentation: status rules, explanations in a business's words, filters) and `templates/tasks.html`. It reads
two things that already exist and adds no table, function or migration: the attempts through `task_history` (the one read model, nothing
parallel), and `worker_status()` (migration 0083, which already decides which workers matter to a workspace and leaves the platform's own out).

- **Who and when.** The page exists only while `TASK_RUNS` or `TASK_OBSERVE` is on (both off: 404 and no menu link, the dashboard as it
  was). Only an owner or a manager may open it (a viewer gets a 403 that says so, and no link). The workspace is the signed-in session's:
  nothing in the address (a `workspace=` parameter, a cursor, a subject id) can name another.
- **Which helpers.** Only those in `task_view.SERVICES`, each a worker `worker_status()` can return for a workspace: calls we place (the
  dialler's four rules together), low-credit emails, Google Calendar, WhatsApp replies and lead notes, the Pipeline and its team updates,
  number rent reminders and number release. A worker not on that list is never shown, whatever the database returns; the platform's own
  workers (wallets, loss guard, retention, routing, agent rent, number watch) are not. The history lists the three that record attempts.
- **Status rules** (a state is claimed only when the records show it). **Failed**: the helper's own runs are failing, or its last 3 attempts
  in the last 24 hours did not go through. **Stale**: it has not finished a run for three of its own intervals (at least two minutes), or was
  shut down. **Degraded**: its latest attempt in the last 24 hours did not go through or could not be confirmed. **Healthy**: it is running
  and none of that applies. **Unknown**: everything else, including no live checks yet (`TASK_OBSERVE` off) with nothing wrong in the attempts, and a status that
  could not be read. Checked in that order (Failed, Stale, Degraded, Healthy). Attempts older than a day stop counting against a helper (a helper
  with nothing to do records nothing, so an old failure would last for ever); the history still lists them. "Needs reconnecting" stops counting once the
  calendar has been reconnected since. Skipped and stopped attempts count neither way. Stale uses the worker's own recorded interval: there is no other
  scheduling information, so no helper is called overdue by a schedule we do not have.
- **Overview** columns: status and why, last activity (the latest attempt, or when the helper last checked, for those with no attempts to show),
  the last time it went through, and the problems in the last 7 days with the latest one in words. What is not recorded says "Not recorded".
- **History**: newest first, 25 a page, filtered by helper, outcome (went through, did not go through, not confirmed, skipped) and the
  business's own dates; the Older link carries an opaque cursor. Empty, "nothing matches", loading (the list dims while a filter or Older is
  loading) and "can't be read right now" (a locked or missing table: the page still opens) are all shown.
- **Words.** Every sentence comes from the helper, the status and the category, never from a stored sentence, a provider's reply or an
  exception: an email the server accepted says "accepted... delivery is not confirmed"; an uncertain outcome says "could not confirm" and never
  that it succeeded; a refused calendar says to reconnect it, with a link; a try that was the last says Callvilo has stopped trying. No address, number,
  id, key, link or credential is printed.

## Known gaps (accepted)

- The 20-minute SQL sweep that gives up a call-back whose try never finished is a database-side event with no Python hook: it leaves its
  result on `outbound_calls`, not a row here.
- An attempt in flight when the dashboard is stopped is not recorded (a cancelled pass writes nothing).
- A failed batch of rows is lost, not retried (a database that is down is down for the worker's own work too).
- Every unclear Calendar or SMTP outcome is only "unclear": no stage tracking, so it is not known whether the event or the message got through.
- The hourly read set is per process: two dashboard instances may each hand one over, and the table's key keeps one row.
- Not tracked at all: rent reminders, the daily summary email, a Calendar connection that cannot be read (nothing ran), and the Phase 2c-3 history view (not built).

## Rollout (each step the owner's to approve)

Migrate and deploy; `./deploy.sh task-runs on` (restarts the dashboard alone); nothing is recorded until the hooks of Stages B and C are deployed. `status` is
read-only. Off again at any moment with `./deploy.sh task-runs off`. To remove the table: `docs/TASK_RUNS_ROLLBACK.sql` (touches nothing
else: not `worker_state`, not the Phase 1 or Phase 2b tables).
