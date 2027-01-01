-- Hand-run rollback of migration 0083 (worker_state, Phase 2c-1 of the runtime and tools work).
-- NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/); run it only if the table must go, as the
-- database owner role. Switching the flag off is enough to stop everything the feature does:
--     ./deploy.sh task-observe off     (the dashboard and the agent stop noting their loops' passes; nothing else changes)
-- The table is additive and harmless when unused, so this file is optional. Dropping it loses only the loops' liveness
-- history: nothing references it, and no loop reads it. A process still running with TASK_OBSERVE on will find its writes
-- refused, log that (the exception's class only), stop trying for a minute at a time and carry on; its loops are unaffected.
BEGIN;
DROP FUNCTION IF EXISTS worker_status();
DROP FUNCTION IF EXISTS worker_beat(jsonb);
DROP FUNCTION IF EXISTS worker_health(integer, timestamptz, timestamptz, timestamptz, integer, timestamptz, timestamptz, timestamptz);
DROP TABLE IF EXISTS worker_state;
-- Forget 0083, and 0084 with it: 0084 only replaced two of the functions dropped above, so after this file there is nothing of 0084 left, and
-- the next deploy must apply both (31 Dec 2026: these used to be manual steps; docs/WORKER_STATE_0084_ROLLBACK.sql now refuses to run after this one).
DELETE FROM schema_migrations WHERE name IN ('0083_worker_state.sql', '0084_worker_state_instances.sql');
COMMIT;
