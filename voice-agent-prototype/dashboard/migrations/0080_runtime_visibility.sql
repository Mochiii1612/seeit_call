-- Runtime visibility (30 Dec 2026, Phase 1 of the runtime and tools work; voice_agent/runtime_report.py,
-- dashboard/runtime.py). What the phone agent says it is running, and which version of each employee it serves.
--
--   agent_instances   one row per agent process start: when it was last heard from, whether it stopped cleanly,
--                     and an allow-listed, size-limited description of its configuration. It holds NO workspace
--                     or employee ids and NO secrets. Nobody can read or write the table: the agent calls
--                     runtime_heartbeat() / runtime_stopped(), the dashboard calls runtime_platform() and
--                     runtime_instances(). Row-level security is on, forced, with a policy for the owner role
--                     only (the functions' role), as a second wall.
--   agent_serving     which version of which employee an instance serves (tenant data: row-level security like
--                     calls). The database itself ties a row to an employee of ITS workspace and to a version of
--                     THAT employee (composite foreign keys), and to a real instance.
--
-- A business sees an instance only through runtime_instances(employee), which returns the instances that serve
-- that employee of the current workspace; it can never list the others. runtime_platform() returns the platform's
-- configuration (one object, no instance id, no count) for the model and flag rows.
--
-- Additive only (the agent keeps running while a push migrates). Hand-run rollback: docs/RUNTIME_ROLLBACK.sql.

-- A version row must be named by (workspace, employee, id) so agent_serving can point at it with all three.
ALTER TABLE employee_versions
    ADD CONSTRAINT employee_versions_owner_key UNIQUE (workspace_id, employee_id, id);

CREATE TABLE agent_instances (
    instance_id uuid PRIMARY KEY,                       -- made when the agent process starts
    host        text NOT NULL DEFAULT '' CHECK (host ~ '^[A-Za-z0-9._-]{0,120}$'),
    pid         integer CHECK (pid BETWEEN 1 AND 4194304),
    build       text NOT NULL DEFAULT '' CHECK (build ~ '^[A-Za-z0-9._+-]{0,40}$'),
    started_at  timestamptz NOT NULL,
    first_seen  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),     -- the DATABASE's clock at the last successful report
    stopped_at  timestamptz,                            -- a clean shutdown; a report after it clears it
    beats       bigint NOT NULL DEFAULT 1,
    config      jsonb NOT NULL DEFAULT '{}' CHECK (octet_length(config::text) <= 8192)
);
CREATE INDEX agent_instances_seen ON agent_instances (last_seen DESC);
ALTER TABLE agent_instances ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_instances FORCE ROW LEVEL SECURITY;
-- The one policy is for the owner role, which the SECURITY DEFINER functions below run as (as owner_routes does for
-- phone_numbers); no other role has a policy or a grant, so the agent and the dashboard cannot touch the table.
CREATE POLICY instances_owner ON agent_instances FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

-- ------------------------------------------------------------------ what a report may hold

-- The configuration is a JSON object whose top-level names are the ones below, at most three levels deep, with
-- short lowercase names everywhere, no arrays, and strings of at most 120 characters that look like neither a
-- secret nor an address. The agent checks the same before it sends (voice_agent/runtime_report.py); this is the
-- database's own refusal, so a changed or broken agent still cannot store anything else.
CREATE FUNCTION runtime_config_ok(cfg jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    top text;
    bad boolean;
BEGIN
    IF cfg IS NULL OR jsonb_typeof(cfg) <> 'object' OR octet_length(cfg::text) > 8192 THEN
        RETURN false;
    END IF;
    FOR top IN SELECT jsonb_object_keys(cfg) LOOP
        IF top <> ALL (ARRAY['v', 'llm', 'post_call', 'goals', 'stt', 'tts', 'telephony', 'search', 'calls',
                             'flags', 'db']) THEN
            RETURN false;
        END IF;
    END LOOP;
    WITH RECURSIVE t(key, val, depth) AS (
        SELECT e.key, e.value, 1 FROM jsonb_each(cfg) e
        UNION ALL
        SELECT e.key, e.value, t.depth + 1 FROM t, jsonb_each(t.val) e
         WHERE jsonb_typeof(t.val) = 'object' AND t.depth < 6
    )
    SELECT bool_or(
               key !~ '^[a-z0-9_]{1,40}$'
            OR depth > 3
            OR jsonb_typeof(val) = 'array'
            OR (jsonb_typeof(val) = 'string' AND (
                    length(val #>> '{}') > 120
                 OR (val #>> '{}') ~* '(://|\msk-|gsk_|bearer\M|passw|secret|token|api.?key|postgres|@[a-z0-9-]+\.)'))
            OR (jsonb_typeof(val) = 'number' AND abs((val #>> '{}')::numeric) > 1000000000))
      INTO bad FROM t;
    RETURN NOT coalesce(bad, false);
END $$;

-- ------------------------------------------------------------------ the agent's two calls

CREATE FUNCTION runtime_heartbeat(p_instance uuid, p_host text, p_pid integer, p_build text,
                                  p_started timestamptz, p_config jsonb) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF p_instance IS NULL OR p_started IS NULL OR p_started > now() + interval '1 hour'
       OR p_started < now() - interval '366 days' THEN
        RAISE EXCEPTION 'runtime report refused: instance or start time' USING ERRCODE = '22023';
    END IF;
    IF NOT runtime_config_ok(p_config) THEN
        RAISE EXCEPTION 'runtime report refused: configuration not allowed' USING ERRCODE = '22023';
    END IF;
    -- Old instances go (and with them their serving rows); a flood of new ones is refused.
    DELETE FROM agent_instances WHERE last_seen < now() - interval '7 days' AND instance_id <> p_instance;
    IF NOT EXISTS (SELECT 1 FROM agent_instances WHERE instance_id = p_instance)
       AND (SELECT count(*) FROM agent_instances) >= 500 THEN
        RAISE EXCEPTION 'runtime report refused: too many instances' USING ERRCODE = '22023';
    END IF;
    INSERT INTO agent_instances (instance_id, host, pid, build, started_at, config)
    VALUES (p_instance, p_host, p_pid, p_build, p_started, p_config)
    ON CONFLICT (instance_id) DO UPDATE
       SET last_seen = now(), beats = agent_instances.beats + 1, config = EXCLUDED.config,
           build = EXCLUDED.build, stopped_at = NULL
     WHERE agent_instances.last_seen <= now() - interval '10 seconds';   -- a runaway caller writes at most every 10 s
END $$;

CREATE FUNCTION runtime_stopped(p_instance uuid) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    UPDATE agent_instances SET stopped_at = now() WHERE instance_id = p_instance AND stopped_at IS NULL
$$;

REVOKE ALL ON FUNCTION runtime_heartbeat(uuid, text, integer, text, timestamptz, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION runtime_stopped(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_heartbeat(uuid, text, integer, text, timestamptz, jsonb) TO callvilo_agent;
GRANT EXECUTE ON FUNCTION runtime_stopped(uuid) TO callvilo_agent;

-- ------------------------------------------------------------------ which version an instance serves

CREATE TABLE agent_serving (
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    instance_id   uuid NOT NULL REFERENCES agent_instances ON DELETE CASCADE,
    version_id    uuid NOT NULL,
    loaded_at     timestamptz NOT NULL DEFAULT now(),   -- when this instance began serving this version
    confirmed_at  timestamptz NOT NULL DEFAULT now(),   -- the last time it looked and found it still serving it
    PRIMARY KEY (instance_id, employee_id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE,
    -- the version must be one of THIS employee's, in THIS workspace: the database refuses anything else
    FOREIGN KEY (workspace_id, employee_id, version_id)
        REFERENCES employee_versions (workspace_id, employee_id, id) ON DELETE CASCADE
);
CREATE INDEX agent_serving_employee ON agent_serving (workspace_id, employee_id);
ALTER TABLE agent_serving ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_serving FORCE ROW LEVEL SECURITY;
CREATE POLICY serving_read ON agent_serving FOR SELECT USING (workspace_id = app_workspace());
CREATE POLICY serving_add ON agent_serving FOR INSERT WITH CHECK (workspace_id = app_workspace());
CREATE POLICY serving_set ON agent_serving FOR UPDATE USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
GRANT SELECT, INSERT, UPDATE ON agent_serving TO callvilo_agent;

-- ------------------------------------------------------------------ what the dashboard may read

-- The instances that serve THIS employee of the current workspace (app.workspace_id set by the dashboard's
-- workspace transaction), with what each serves and the database's clock, so freshness never depends on the
-- clocks of two machines. No host, no pid. Empty outside a workspace transaction.
CREATE FUNCTION runtime_instances(p_employee uuid)
RETURNS TABLE (instance_id uuid, build text, started_at timestamptz, last_seen timestamptz, stopped_at timestamptz,
               config jsonb, version_id uuid, loaded_at timestamptz, confirmed_at timestamptz, db_now timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT i.instance_id, i.build, i.started_at, i.last_seen, i.stopped_at, i.config,
           s.version_id, s.loaded_at, s.confirmed_at, now()
      FROM agent_serving s
      JOIN agent_instances i ON i.instance_id = s.instance_id
     WHERE app_workspace() IS NOT NULL AND s.workspace_id = app_workspace() AND s.employee_id = p_employee
     ORDER BY i.started_at
$$;

-- The platform's configuration for the model and flag rows: ONE object (the most recently heard, a running one
-- preferred), when the newest report came, and whether any instance is fresh. No instance id, no count: a
-- business learns nothing about how many agents there are or which serve others. Only inside a workspace.
CREATE FUNCTION runtime_platform(p_fresh_s integer)
RETURNS TABLE (config jsonb, newest_seen timestamptz, any_fresh boolean, db_now timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT (SELECT i.config FROM agent_instances i
             ORDER BY (i.stopped_at IS NULL) DESC, i.last_seen DESC LIMIT 1),
           (SELECT max(i.last_seen) FROM agent_instances i),
           EXISTS (SELECT 1 FROM agent_instances i WHERE i.stopped_at IS NULL
                      AND i.last_seen > now() - make_interval(secs => greatest(p_fresh_s, 1))),
           now()
     WHERE app_workspace() IS NOT NULL
$$;

REVOKE ALL ON FUNCTION runtime_instances(uuid), runtime_platform(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_instances(uuid), runtime_platform(integer) TO callvilo_dashboard;
