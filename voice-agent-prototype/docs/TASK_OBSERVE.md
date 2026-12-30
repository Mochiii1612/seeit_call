# Worker observation (Phase 2c-1 of the runtime and tools work, 30 Dec 2026)

Is each background loop alive, and is it doing its work? `worker_state` answers that for the dashboard's loops and the
phone agent's. It only watches: no loop's interval, claim, retry, lease, scheduling or transaction changes, and nothing
is added to a business operation. What each pass *did* (a call placed, an email sent) is Phase 2c-2, not this.

| Part | Where | Switch |
|---|---|---|
| The table, `worker_beat()`, `worker_status()`, `worker_health()` | `dashboard/migrations/0083_worker_state.sql` | rollback: `docs/TASK_OBSERVE_ROLLBACK.sql` |
| The watch and the batching | `voice_agent/task_observe.py` | `TASK_OBSERVE=1` (dashboard.env and agent-db.env), `./deploy.sh task-observe on\|off` |
| The wraps | `dashboard/web.py` (10 loops, the Pipeline's 7 steps, number resume, recordings retention), `voice_agent/routing.py`, `credits.py`, `call_records.py`, `recording_store.py`, `exotel_app.py` | the same |
| The operator's view | `./deploy.sh workers` | read-only |

## Alive is not healthy

| Column | Meaning |
|---|---|
| `last_pass_at` | the last time a pass **finished**, succeeded or not: the loop is alive |
| `last_ok_at` | the last time a pass finished **without an error**: it is doing its work |
| `consecutive_failures` | passes that failed since the last good one |

`worker_health()` reads them: **stale** (no pass for three of its own intervals, at least two minutes), **failing** (three
failures in a row, or a failure and no good pass for three intervals; a loop that runs once fails at once), **running**,
**stopped** (clean shutdown), **unknown** (never reported). A loop that is alive and failing is `failing`, not healthy; a loop
that has stopped passing is `stale` however its last pass went.
"Failed pass" means the pass raised, or handled an error itself and said so (`w.failed()`); a pass that swallows errors
per item and returns is still a good pass (item-level failures are Phase 2c-2).

## What is watched

Everything in the registry's `worker_action` category, except three, each with its reason in `task_observe.EXCLUDED`: the Phase 1
runtime reporter (its heartbeat is `agent_instances`; no second one), the agent-serving note (not a loop) and the call-record
writer (a queue, not passes; its counts are `CallWriter.track_stats()`). The Pipeline is watched per step (`sort`, `replies`, `send`,
`templates`, `calls`, `sheet`, `daily`; the team updates under their own id), so the step that fails is named. Which loop is where in
the source is `task_observe.LOCATIONS`, and `test_task_observe.py` fails if a watch is missing.

## Who sees what

- The table is **closed**: forced row-level security, one policy for the owner role, no grant to the dashboard or the agent. It holds
  no workspace id, no host, no process id, no message: counts, times, and the class name of the last error (never its message).
- The processes write through `worker_beat()` only. The process written for is the connecting **role's** (dashboard role: dashboard
  workers; agent role: `worker.agent_*` only), never the caller's say-so. A bad row is skipped, never the batch.
- A business reads `worker_status()` only: for the workers that matter to *its* workspace (the dialer when it has call-back settings,
  WhatsApp when it has a number, Calendar when connected, the Pipeline, rent notices when it has numbers, low-credit emails), one of
  `running`, `failing`, `stale` or `unknown`, and how long since a pass and a good pass. Never counts, errors, instances, or another
  workspace. Wallets, the loss guard, retention, routing, agent rent and the number watch are **platform-only**: in nobody's answer.
  The operator sees all of it with `./deploy.sh workers`.

## What it costs, and what a failure costs

A pass is two assignments and a clock read (about 2.6 microseconds measured; 0.4 with the flag off). Nothing is written on an
idle pass. What was seen goes in **one batch at most every 30 s** (sooner, but not more often than every 5 s, when a loop first
reports, first fails, turns failing or recovers), by one short-lived task, one at a time, under 1.5 s; a worker never waits for it.
After three failed batches in a row writing stops for 60 s and one try decides (as `CallWriter.track`). Failed batches are logged
by class name only; the numbers stay in memory (a fixed-size record a worker) and go with the next one. Counts are deltas, times are
ages, so two instances or a restart never overwrite each other and clocks never matter. A clean shutdown marks each loop stopped.

## Rollout (each step the owner's to approve)

Migrate and deploy; `./deploy.sh task-observe on` (restarts the dashboard, and the agent when quiet); `./deploy.sh workers` to read
it; compare `./deploy.sh latency` before and after. Off again at any moment with `./deploy.sh task-observe off`.
