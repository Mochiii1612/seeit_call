-- Hand-run rollback of migrations/0089_automation_centre.sql (Automation Centre, stage S1). NOT applied by dashboard/migrate.py (it lives
-- outside dashboard/migrations/). Run it as a superuser or callvilo_owner only if the whole feature is to be taken out:
--     psql -d callvilo -f docs/AUTOMATION_CENTRE_ROLLBACK.sql
-- It removes the four automation tables (and so every run, participant and event in them: that history cannot be brought back), the
-- functions and triggers 0089 made, workspaces.automations_on, the member_id column on pipeline_tasks, outbound_calls and
-- pipeline_call_outcomes, and pipeline_runs.automation_run_id. Nothing else is touched: the rows of those four existing tables stay as
-- they are (a member_id was NULL everywhere in S1), and the objects of 0086 (call deletion), 0087 (its hardening) and 0088 (dialer
-- safety) are not dropped, replaced or altered.
--
-- It REFUSES (and changes nothing) while any workspace is in MANAGED mode: switch those back to legacy first, as a superuser
--     UPDATE workspaces SET automations_on = false WHERE automations_on;
-- Rolling back stages that come after S1 (their own files) must be done first, in reverse order, before this one. The dialer-safety
-- rollback (docs/DIALER_SAFETY_ROLLBACK.sql) may be run before or after this file; if it is run first, the automation functions find
-- no pipeline_control_lock() and refuse to run (they fail, they do not act), which is harmless while nothing calls them.
BEGIN;
SET ROLE callvilo_owner;

DO $$
DECLARE
    managed boolean := false;
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'workspaces' AND column_name = 'automations_on') THEN
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM workspaces WHERE automations_on)' INTO managed;
    END IF;
    IF managed THEN
        RAISE EXCEPTION 'a workspace is still in managed mode: set automations_on = false for it first';
    END IF;
END $$;

DROP TRIGGER IF EXISTS workspaces_automations_guard ON workspaces;
DROP FUNCTION IF EXISTS workspaces_guard_automations();
ALTER TABLE workspaces DROP COLUMN IF EXISTS automations_on;

ALTER TABLE pipeline_runs DROP COLUMN IF EXISTS automation_run_id;
ALTER TABLE pipeline_tasks DROP COLUMN IF EXISTS member_id;
ALTER TABLE outbound_calls DROP COLUMN IF EXISTS member_id;
ALTER TABLE pipeline_call_outcomes DROP COLUMN IF EXISTS member_id;

DROP FUNCTION IF EXISTS pipeline_automation_start(text, text);
DROP FUNCTION IF EXISTS pipeline_automation_start_again(text, boolean, text);
DROP FUNCTION IF EXISTS pipeline_automation_pause(text, text);
DROP FUNCTION IF EXISTS pipeline_automation_resume(text, text);
DROP FUNCTION IF EXISTS pipeline_automation_stop(text, text);
DROP FUNCTION IF EXISTS pipeline_automation_finish(text, text);
DROP FUNCTION IF EXISTS pipeline_automation_rename(text, text, text);
DROP FUNCTION IF EXISTS pipeline_member_remove(uuid, text);
DROP FUNCTION IF EXISTS pipeline_member_reenrol(uuid);
DROP FUNCTION IF EXISTS pipeline_member_verify(uuid, boolean, text);
DROP FUNCTION IF EXISTS pipeline_member_complete(uuid, text);
DROP FUNCTION IF EXISTS pipeline_automation_blockers(text);
DROP FUNCTION IF EXISTS pipeline_automations_health(uuid);
DROP FUNCTION IF EXISTS pipeline_automation_open_run(uuid, text, uuid, text, text);
DROP FUNCTION IF EXISTS pipeline_automation_drain(uuid, uuid);
DROP FUNCTION IF EXISTS pipeline_member_enter(uuid);
DROP FUNCTION IF EXISTS pipeline_automation_enter(text);
DROP FUNCTION IF EXISTS pipeline_automation_log(uuid, text, uuid, uuid, uuid, text, text, text, integer, uuid, text, text);
DROP FUNCTION IF EXISTS pipeline_automation_actor();
DROP FUNCTION IF EXISTS pipeline_automation_keys();

ALTER TABLE IF EXISTS pipeline_automations DROP CONSTRAINT IF EXISTS pipeline_automations_run_fk;
DROP TABLE IF EXISTS pipeline_automation_events, pipeline_automation_members, pipeline_automation_runs, pipeline_automations;
DROP FUNCTION IF EXISTS pipeline_automation_events_frozen();
DROP FUNCTION IF EXISTS pipeline_automation_events_no_delete();
DROP FUNCTION IF EXISTS pipeline_automation_events_no_truncate();

DELETE FROM schema_migrations WHERE name = '0089_automation_centre.sql';
COMMIT;
