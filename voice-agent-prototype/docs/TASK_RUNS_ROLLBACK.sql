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
-- ORDER GUARD (31 Dec 2026): 0086 and 0087 (call deletion) put a policy, a trigger and a function on task_runs. Dropping the table first and deploying again would make a new
-- task_runs WITHOUT them (the call-deletion migrations would not run again), so a deleted call's attempts would silently keep their identifiers.
-- Roll back docs/CALL_DELETION_ROLLBACK.sql first.
-- It raises (55000) and changes NOTHING when the order is wrong. Run with  psql -v ON_ERROR_STOP=1 -d callvilo -f <this file>.
-- An expert who really means to break the order can say so first:  SET callvilo.rollback_override = 'on';  (the tests use it to
-- simulate a missing table; do not use it on production).
DO $guard$
BEGIN
    IF coalesce(current_setting('callvilo.rollback_override', true), '') <> 'on'
       AND EXISTS (SELECT 1 FROM schema_migrations WHERE name IN ('0086_call_deletion.sql', '0087_call_deletion_hardening.sql')) THEN
        RAISE EXCEPTION 'cannot roll back 0085 (task_runs) while 0086/0087 (call deletion) are applied: run docs/CALL_DELETION_ROLLBACK.sql first'
              USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
END $guard$;
DROP FUNCTION IF EXISTS prune_task_runs();
DROP TABLE IF EXISTS task_runs;
-- Forget the migration, so the next deploy applies it again (31 Dec 2026: this used to be a manual step).
DELETE FROM schema_migrations WHERE name = '0085_task_runs.sql';
COMMIT;
