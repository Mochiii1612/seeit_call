# Worker observation (Phase 2c-1 of the runtime and tools work, 30 Dec 2026)

Is each background loop alive, and is it doing its work? `worker_state` answers that for the dashboard's loops and the
phone agent's. It only watches: no loop's interval, claim, retry, lease, scheduling or transaction changes, and nothing
is added to a business operation. What each pass *did* (a call placed, an email sent) is Phase 2c-2, not this.

| Part | Where | Switch |
|---|---|---|
| The table, `worker_beat()`, `worker_status()`, `worker_health()` | `dashboard/migrations/0083_worker_state.sql`; the two functions replaced by `0084_worker_state_instances.sql` | rollback of 0084 alone: `docs/WORKER_STATE_0084_ROLLBACK.sql`; of everything: `docs/TASK_OBSERVE_ROLLBACK.sql` |
| The watch and the batching | `voice_agent/task_observe.py` | `TASK_OBSERVE=1` (dashboard.env and agent-db.env), `./deploy.sh task-observe on\|off` |
| The wraps | `dashboard/web.py` (10 loops, the Pipeline's 7 steps, number resume, recordings retention), `voice_agent/routing.py`, `credits.py`, `call_records.py`, `recording_store.py`, `exotel_app.py` | the same |
| The operator's view | `./deploy.sh workers` | read-only |

## Alive is not healthy

| Column | Meaning |
|---|---|
| `last_pass_at` | the last time a pass **finished**, succeeded or not: the loop is alive |
| `last_ok_at` | the last time a pass finished **without an error**: it is doing its work |
| `last_fail_at` | the last time a pass failed |
| `stopped_at` | a clean shutdown: covers passes up to the stopping instance's own last one, never moves back |
| `consecutive_failures` | passes that failed since the last good one, **of the last reporter** (for the operator; it no longer decides) |

`worker_health()` reads only the four times, which can only move forward (migration 0084), with grace = three of the worker's own
intervals, at least two minutes: **running** (some pass finished without an error within the grace), **failing** (passes are
finishing, but none has been good for the grace; a worker that runs once: its last pass failed), **stale** (no pass has finished
for the grace), **stopped**, **unknown** (never reported; a worker that has never had a good pass gets the grace from its first
report). A loop that is alive and failing is `failing`, not healthy; a loop that has stopped passing is `stale` however its last
pass went. A worker that fails everywhere is called failing after the grace (two minutes or more), not after three passes.
"Failed pass" means the pass raised, or handled an error itself and said so (`w.failed()`); a pass that swallows errors
per item and returns is still a good pass (item-level failures are Phase 2c-2).

## More than one instance (migration 0084)

The deployment runs one dashboard process and one agent process, started only by their systemd units, so each worker has one
reporter, and a restart is sequential (the old process writes its stop row and exits before the new one starts). The table still
holds up when two instances report the same worker (a hand-started duplicate, a restart whose old process is slow to go, one day a
scale-out), with ONE row per worker and no instance id:

- the status does not depend on which instance reported last, or on the order batches arrive in: it is read from times that only
  move forward. One instance succeeding while another fails reads as **running**; a business is never shown a flicker
- a stop row carries the stopping instance's own last-pass age: the worker is marked stopped only up to that moment, so a pass
  from any other instance, whenever it arrives, keeps it running. A stop row without that age, out of range, or for a key that has
  no row yet (an instance reports before it stops) takes nothing
- counts are deltas, exact under concurrent writers; the error name is that of the newest failure; the interval and the duration
  are the newest pass's
- a batch takes its rows in one fixed order (worker, step), so concurrent writers never deadlock
- **not visible**: a dead or failing instance next to a healthy one (nothing says there are two). If a second instance is ever run
  on purpose, per-instance rows with this same aggregation are the next step

Rollback of 0084 alone, leaving 0083 and everything before it: `docs/WORKER_STATE_0084_ROLLBACK.sql`.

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
