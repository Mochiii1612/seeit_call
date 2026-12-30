# Action tracking (Phase 2b of the runtime and tools work, 30 Dec 2026)

`action_runs` records what the phone agent's actions **actually did**, one row per finished action. It only watches:
nothing in it decides, retries, blocks or repeats a business operation. The dashboard's history view is Phase 2d; the
workers and scheduled actions are Phase 2c.

| Part | Where | Switch |
|---|---|---|
| The table | `dashboard/migrations/0082_action_runs.sql` | rollback: `docs/ACTION_RUNS_ROLLBACK.sql` |
| Noting finished actions during a call (memory only) | `voice_agent/action_tracking.py` `Tracker`, hooks in `exotel_app.py` | `ACTION_TRACKING=1`, `./deploy.sh action-tracking on\|off` (needs `CALLS_TO_PG=1`) |
| Writing them, after the call's record committed | `voice_agent/call_records.py` `write_action_runs`, `CallWriter.track` | the same switch |
| Refusing a malformed `web_search` request | `voice_agent/search.py` `check_request`, used in `LoopbackCall.search_and_answer` | `SEARCH_VALIDATION` (on unless off), `./deploy.sh search-validation on\|off` |

## What is tracked (8 capabilities, all checked against `voice_agent/capabilities` when the agent starts)

`model.web_search`, `agent.goals_refresh`, `agent.provider_failure_exit`, `agent.busy_no_credit`, `agent.closed_line`,
`postcall.extract_details`, `postcall.recordings`, `postcall.call_record`.

Statuses are the five that describe a **completed** outcome: `succeeded`, `failed`, `timed_out`, `skipped`,
`cancelled`. A run that did not succeed carries a category from a closed list. A provider failure is `failed` /
`provider_error`; `succeeded` is only written when the operation really completed.

## What is never stored

The search query, snippets, transcripts, caller numbers, emails, addresses, keys, a provider's own message, an
exception's text (only its class name, if it is a plain identifier). Summaries are built from counts, timings and
fixed words. Two walls: the agent cleans every sentence (`action_tracking.clean`), and the table's CHECK constraints
refuse a digit run of 7 or more, `@`, `://` and secret-looking words.

## How it is written, and what a failure costs

During the call a finished action is one list append (at most 25 a call). After the call's own record has committed,
`CallWriter` writes the runs in a **second transaction** on its own connection, under a 2 s limit. If that fails it is
logged (the exception's class only) and counted; nothing is retried and the call, transcript, lead and charge are
untouched. A repeat of the call's write finds the call already there and writes no runs, and the table's
`UNIQUE (workspace_id, capability_id, dedupe_key)` makes a repeat of a run a no-op.

Tracking is optional and never takes precedence over a call record. It runs in the writer's one worker, so
`CallWriter.track` guards itself (reliability fix after the Phase 2b review):

- **Queue pressure:** while more than 5 records are waiting, tracking is skipped for the record (counted as
  `skipped_queue`), so a backlog is never made longer by it.
- **Circuit breaker:** after 3 failures in a row (`failed`), tracking stops for 60 s (every record skipped, counted as
  `skipped_breaker`). After the pause ONE attempt is made: success closes the breaker, failure reopens it for another 60 s.
- Cost of a locked or slow `action_runs` table to the call records: at most 3 x 2 s once, then one 2 s attempt a minute,
  instead of 2 s for every record. Measured: 4 records a second for 45 s with tracking hung lost 51 call records before the
  guard and none after (`phase2_evidence`, not in the repository).
- `CallWriter.track_stats()` returns written / failed / skipped_queue / skipped_breaker / breaker_open. Skipped runs are not
  retried: they are observational history, and a call record is not.

Not recorded: a step that fails by raising (it stops the call's teardown as it always did), and a call record the
database itself refused (there is nothing to write the run to; the log has it).

## Retention

A run lives as long as its call. Every run has a `call_id` with `ON DELETE CASCADE`, so the daily 90-day prune
(`prune_call_data`) and the 7-day browser-test-call prune remove their runs through the foreign key (referential
actions are not subject to row-level security). No delete privilege, no prune function. The dashboard role can only
SELECT, the agent role only INSERT; nobody is granted UPDATE or DELETE. Source-of-truth records (the call, the lead,
the credit ledger, the activity log) are never touched by tracking.

## Rollout (each step the owner's to approve)

Migrate and deploy; `./deploy.sh action-tracking on` (restarts the agent when quiet); compare `./deploy.sh latency`
before and after. Off again at any moment with `./deploy.sh action-tracking off`.
