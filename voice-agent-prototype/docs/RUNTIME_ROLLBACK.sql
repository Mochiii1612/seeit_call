-- Hand-run rollback of migrations 0080 and 0081 (runtime visibility, Phase 1 of the runtime and tools work, and its
-- security follow-up: 0081 only replaced functions, so dropping them below removes both).
-- NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/); run it only if the tables must go,
-- as the database owner role. Switching the two flags off is enough to stop everything the feature does:
--     ./deploy.sh runtime-report off      (the agent stops reporting and stops noting the version it serves)
--     ./deploy.sh runtime-tab off         (the Runtime tab and runtime.json disappear)
-- The tables are additive and harmless when unused, so this file is optional.
--
-- Order matters: the functions use the tables, and agent_serving points at agent_instances.
BEGIN;
DROP FUNCTION IF EXISTS runtime_instances(uuid);
DROP FUNCTION IF EXISTS runtime_platform(integer);
DROP FUNCTION IF EXISTS runtime_heartbeat(uuid, text, integer, text, timestamptz, jsonb);
DROP FUNCTION IF EXISTS runtime_stopped(uuid);
DROP TABLE IF EXISTS agent_serving;
DROP TABLE IF EXISTS agent_instances;
DROP FUNCTION IF EXISTS runtime_config_ok(jsonb);
ALTER TABLE employee_versions DROP CONSTRAINT IF EXISTS employee_versions_owner_key;
-- Forget both migrations, so the next deploy applies them again (31 Dec 2026: this used to be a manual step).
DELETE FROM schema_migrations WHERE name IN ('0080_runtime_visibility.sql', '0081_runtime_hardening.sql');
COMMIT;
