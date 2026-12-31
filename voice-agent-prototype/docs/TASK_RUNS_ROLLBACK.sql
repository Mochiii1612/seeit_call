-- Hand-run rollback of migration 0085 (task_runs, Phase 2c-2 Stage A).
-- NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/); run it only if the table must go, as the database
-- owner role. Switching the flag off is enough to stop everything the feature does:
--     ./deploy.sh task-runs off     (the dashboard stops recording attempts and stops pruning the table; nothing else changes)
-- The table is additive and harmless when unused, so this file is optional. It drops ONLY task_runs and prune_task_runs():
-- worker_state and its functions (0083, 0084), the Phase 1 runtime tables and functions, and action_runs (Phase 2b) are not touched.
-- Dropping the table loses only the history of attempts: no worker reads it and nothing references it. A dashboard still running
-- with TASK_RUNS on will find its writes refused, log that (the exception's class only), stop trying for a minute at a time and carry
-- on; its daily prune of old notices and call-back rows is unaffected (the task_runs prune is a section of its own).
BEGIN;
DROP FUNCTION IF EXISTS prune_task_runs();
DROP TABLE IF EXISTS task_runs;
-- schema_migrations still lists 0085: delete that row too if the migration is to be applied again later.
-- DELETE FROM schema_migrations WHERE name = '0085_task_runs.sql';
COMMIT;
