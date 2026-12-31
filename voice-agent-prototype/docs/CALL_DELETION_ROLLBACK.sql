-- Hand-run rollback of migrations/0086_call_deletion.sql and 0087_call_deletion_hardening.sql (call deletion). Run as callvilo_owner (or a
-- superuser) only if the whole feature is to be taken out. It removes the deletion functions, the guards and the two tables; it does NOT bring
-- back anything a deletion already deleted (nothing can), and it removes the tombstones, so a call that was deleted could be written again by
-- the phone agent if it retried: do this only when no deletion has been made, or accept that. Nothing else in the database is touched; the
-- four columns it added to leads and the policies it added to task_runs and pipeline_events go too.
BEGIN;
DROP TRIGGER IF EXISTS calls_no_resurrection ON calls;
DROP TRIGGER IF EXISTS leads_provenance ON leads;
DROP TRIGGER IF EXISTS leads_call_derived ON leads;
DROP TRIGGER IF EXISTS task_runs_anonymise_only ON task_runs;
DROP FUNCTION IF EXISTS delete_call(uuid);
DROP FUNCTION IF EXISTS call_deletion_status(uuid);
DROP FUNCTION IF EXISTS call_deletion_retry(uuid);
DROP FUNCTION IF EXISTS call_cleanup_claim(text, integer);
DROP FUNCTION IF EXISTS call_cleanup_report(uuid, text, boolean, text);
DROP FUNCTION IF EXISTS call_cleanup_rollup(text, text, text, text, integer);
DROP FUNCTION IF EXISTS call_cleanup_rollup(text, text, text, integer);
DROP FUNCTION IF EXISTS calls_refuse_tombstoned();
DROP FUNCTION IF EXISTS leads_note_provenance();
DROP FUNCTION IF EXISTS leads_note_call_derived();
DROP FUNCTION IF EXISTS task_runs_limit_update();
DROP POLICY IF EXISTS task_runs_owner_anonymise ON task_runs;
DROP POLICY IF EXISTS owner_call_deletion ON pipeline_events;
DROP TABLE IF EXISTS call_cleanups;
DROP TABLE IF EXISTS call_tombstones;
ALTER TABLE leads DROP COLUMN IF EXISTS team_fields, DROP COLUMN IF EXISTS outcome_by_team, DROP COLUMN IF EXISTS callback_by_team, DROP COLUMN IF EXISTS call_derived;
DELETE FROM schema_migrations WHERE name IN ('0086_call_deletion.sql', '0087_call_deletion_hardening.sql');
COMMIT;
