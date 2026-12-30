-- Runtime visibility, security review follow-up (30 Dec 2026; after 0080, which no server has yet).
--
-- A focused review of runtime_instances() found no way to read another business's instances or employees, and three
-- things worth tightening before any rollout:
--
--   1. Names were resolved through `public` first (search_path = public, pg_temp). The functions the dashboard reads
--      through now pin search_path to pg_catalog and name every table and function with its schema, so nothing in
--      the body can resolve to anything but what it says. (Neither login role can create objects in public or
--      temporary ones, so this was not exploitable; it removes the dependency on that.)
--   2. runtime_instances() returned instance_id. The dashboard never used it, and it is an identifier of an agent
--      process that may also serve other businesses: a caller with raw SQL could learn two businesses share one.
--      It is no longer returned.
--   3. runtime_config_ok() was executable by PUBLIC and had no pinned search_path. It only inspects the JSON it is
--      given, but it is now pinned and executable by the agent's role only (the heartbeat function runs as the owner).
--
-- Replaces functions only: no table, column or data changes. The old runtime_instances(uuid) is dropped because its
-- result type changes; nothing deployed calls it (0080 is not on any server). Rollback: docs/RUNTIME_ROLLBACK.sql.

DROP FUNCTION runtime_instances(uuid);
CREATE FUNCTION runtime_instances(p_employee uuid)
RETURNS TABLE (build text, started_at timestamptz, last_seen timestamptz, stopped_at timestamptz, config jsonb,
               version_id uuid, loaded_at timestamptz, confirmed_at timestamptz, db_now timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT i.build, i.started_at, i.last_seen, i.stopped_at, i.config,
           s.version_id, s.loaded_at, s.confirmed_at, pg_catalog.now()
      FROM public.agent_serving s
      JOIN public.agent_instances i ON i.instance_id = s.instance_id
     WHERE public.app_workspace() IS NOT NULL AND s.workspace_id = public.app_workspace()
       AND s.employee_id = p_employee
     ORDER BY i.started_at, i.first_seen
$$;
REVOKE ALL ON FUNCTION runtime_instances(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_instances(uuid) TO callvilo_dashboard;

CREATE OR REPLACE FUNCTION runtime_platform(p_fresh_s integer)
RETURNS TABLE (config jsonb, newest_seen timestamptz, any_fresh boolean, db_now timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT (SELECT i.config FROM public.agent_instances i
             ORDER BY (i.stopped_at IS NULL) DESC, i.last_seen DESC LIMIT 1),
           (SELECT max(i.last_seen) FROM public.agent_instances i),
           EXISTS (SELECT 1 FROM public.agent_instances i WHERE i.stopped_at IS NULL
                      AND i.last_seen > pg_catalog.now() - pg_catalog.make_interval(secs => greatest(p_fresh_s, 1))),
           pg_catalog.now()
     WHERE public.app_workspace() IS NOT NULL
$$;
REVOKE ALL ON FUNCTION runtime_platform(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_platform(integer) TO callvilo_dashboard;

ALTER FUNCTION runtime_config_ok(jsonb) SET search_path = pg_catalog, pg_temp;
REVOKE ALL ON FUNCTION runtime_config_ok(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_config_ok(jsonb) TO callvilo_agent;
