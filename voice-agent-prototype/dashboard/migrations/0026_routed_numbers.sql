-- The numbers the agent answers, for its router to keep warm (voice_agent/routing.py).
--
--   routed_numbers()   every active number of an active workspace: the agent looks each one up in
--                      the background, at start-up and about once a minute, so a call never waits on
--                      a cold lookup. On 14 Dec 2026 the first call after a restart took longer than the
--                      lookup's 1.5 s, and the fallback employee answered in its voice, not the
--                      business's. Like number_route (0004), it runs as the tables' owner; the agent
--                      may only call it.
--
-- Only adds.

CREATE FUNCTION routed_numbers()
RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT p.e164 FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id
    WHERE p.status = 'active' AND w.status = 'active' ORDER BY p.e164
$$;
REVOKE ALL ON FUNCTION routed_numbers() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION routed_numbers() TO callvilo_agent;
