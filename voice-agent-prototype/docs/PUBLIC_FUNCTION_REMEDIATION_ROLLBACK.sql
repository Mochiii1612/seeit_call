-- Hand-run rollback of migrations/0092_public_function_execute.sql: puts PUBLIC's EXECUTE back on the eleven functions, removes the one explicit
-- grant it added, restores the default for new functions, and forgets the migration so the next deploy applies it again. It must run FIRST when
-- more than one migration is rolled back (it is the newest). Changes no table, row or function body. Safe to run twice.
-- Run as a superuser:  psql -v ON_ERROR_STOP=1 -d callvilo -f docs/PUBLIC_FUNCTION_REMEDIATION_ROLLBACK.sql
BEGIN;
SET ROLE callvilo_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE callvilo_owner GRANT EXECUTE ON FUNCTIONS TO PUBLIC;
GRANT EXECUTE ON FUNCTION
    activity_log_frozen(), usage_log_frozen(), touch_employee(), touch_updated_at(), pipeline_people_side(), pipeline_people_steps(),
    rent_paid_restarts(), pipeline_step_lists(), campaign_optouts(uuid, timestamptz), app_user(), app_workspace()
TO PUBLIC;
REVOKE EXECUTE ON FUNCTION pipeline_step_lists() FROM callvilo_dashboard;
DELETE FROM schema_migrations WHERE name = '0092_public_function_execute.sql';
RESET ROLE;
COMMIT;
