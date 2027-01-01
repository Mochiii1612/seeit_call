-- Hand-run rollback of migration 0082 (action_runs, Phase 2b of the runtime and tools work).
-- NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/); run it only if the table must go,
-- as the database owner role. Switching the flags off is enough to stop everything the feature does:
--     ./deploy.sh action-tracking off     (the agent collects and writes no action runs; the rest is as before)
--     ./deploy.sh search-validation off   (the web search request is read the old way)
-- The table is additive and harmless when unused, so this file is optional. Dropping it loses only the history of
-- what actions did: no call, transcript, lead, charge or setting depends on it (nothing references action_runs).
BEGIN;
DROP TABLE IF EXISTS action_runs;
-- Forget the migration, so the next deploy applies it again (31 Dec 2026: this used to be a manual step).
DELETE FROM schema_migrations WHERE name = '0082_action_runs.sql';
COMMIT;
