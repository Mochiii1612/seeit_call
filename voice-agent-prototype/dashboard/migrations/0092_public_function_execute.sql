-- Least-privilege EXECUTE on the eleven functions that PostgreSQL's default let every role run (1 Jan 2027). Reviewed in
-- docs/PUBLIC_FUNCTION_SECURITY_AUDIT.md: all eleven are SECURITY INVOKER (none runs with anyone else's rights) and none lets one business
-- see another's data through today's roles; this removes the leftover default so a role added later (a reporting role, Supabase's anon and
-- authenticated) gets nothing it was not given. No table, row or function body changes; no restart; an ACL change only.
-- Rollback: docs/PUBLIC_FUNCTION_REMEDIATION_ROLLBACK.sql (restores PUBLIC's right and forgets this migration).
--
-- Order matters: the one function the application calls AS the dashboard role without an explicit grant (pipeline_step_lists, called from
-- dashboard/pipeline.py) is granted FIRST; only then is PUBLIC's right removed. Everything else the roles need they already hold explicitly
-- (0001: app_workspace, app_user to the dashboard and agent roles; 0034: campaign_optouts to the dashboard role); trigger functions need
-- no EXECUTE right to fire (PostgreSQL checks it when the trigger is created, not when it fires; tested).

GRANT EXECUTE ON FUNCTION pipeline_step_lists() TO callvilo_dashboard;

REVOKE EXECUTE ON FUNCTION
    activity_log_frozen(), usage_log_frozen(),                         -- trigger functions (append-only guards)
    touch_employee(), touch_updated_at(),                              -- trigger functions (updated_at)
    pipeline_people_side(), pipeline_people_steps(),                   -- trigger functions (the Pipeline's list rules)
    rent_paid_restarts(),                                              -- trigger function (number rent)
    pipeline_step_lists(),                                             -- a constant (which lists each automatic step is for)
    campaign_optouts(uuid, timestamptz),                               -- counts a workspace's recent opt-outs (RLS-limited)
    app_user(), app_workspace()                                        -- read the session's user / workspace setting
FROM PUBLIC;

-- Functions the owner role makes from now on are not executable by PUBLIC unless a migration grants them (every function since 0086 already
-- says REVOKE ALL ... FROM PUBLIC by hand; this makes the safe thing the default, and a function that forgot fails loudly in the tests).
ALTER DEFAULT PRIVILEGES FOR ROLE callvilo_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
