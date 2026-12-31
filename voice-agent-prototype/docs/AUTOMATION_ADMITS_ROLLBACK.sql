-- Hand-run rollback of migrations/0090_automation_admits.sql (Automation Centre, S2 step 1). NOT applied by dashboard/migrate.py (it lives
-- outside dashboard/migrations/). Run it as a superuser or callvilo_owner:
--     psql -d callvilo -f docs/AUTOMATION_ADMITS_ROLLBACK.sql
-- It drops exactly the two functions 0090 made and forgets the migration. It touches no table, column, trigger or grant, and nothing of
-- 0086-0089 (S1's tables, functions and rollback are not altered). Nothing calls either function in this step, so nothing breaks; if a
-- later S2 step that calls them has been applied, roll that step back first. Safe to run twice. Either order with
-- docs/AUTOMATION_CENTRE_ROLLBACK.sql works; when both are wanted run this one first.
BEGIN;
SET ROLE callvilo_owner;
DROP FUNCTION IF EXISTS pipeline_automation_admits(uuid, text, uuid);
DROP FUNCTION IF EXISTS pipeline_automation_for_kind(text);
DELETE FROM schema_migrations WHERE name = '0090_automation_admits.sql';
COMMIT;
