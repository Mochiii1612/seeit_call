-- Phase 2c-1 of the runtime and tools plan: is each background worker alive, and is it doing its work?
--
-- worker_state has ONE ROW PER (process, worker, step), overwritten as the worker runs. It holds what the workers
-- themselves observe about their own passes, and nothing a business owns: no workspace id, no host, no process id, no
-- caller, no message. Liveness and execution health are kept apart:
--   last_pass_at          the last time a pass FINISHED, succeeded or not (the worker is alive)
--   last_ok_at            the last time a pass finished WITHOUT an error (the worker is doing its work)
--   consecutive_failures  passes that failed since the last good one
-- so a worker that is alive but failing every time is 'failing', not healthy, and one that has not finished a pass
-- for three of its own intervals is 'stale' however its last pass went (worker_health below).
--
-- Written by the dashboard and the phone agent through worker_beat() only, at most every 30 seconds a worker and
-- never on an idle pass of its own accord (voice_agent/task_observe.py). The table is CLOSED, as agent_instances is:
-- forced row-level security with a policy for the owner role alone, no grant to anyone. A business reads only
-- worker_status(): for the workers that matter to ITS workspace, one of running, failing, stale or unknown, with the
-- age of the last pass. Platform-only workers (wallets, the loss guard, retention, routing, ...) are not in it at all,
-- and neither are counts, error names, instances or other businesses.
--
-- Additive only (the agent keeps running while a push migrates). Hand-run rollback: docs/TASK_OBSERVE_ROLLBACK.sql.

CREATE TABLE worker_state (
    process              text NOT NULL CHECK (process IN ('dashboard', 'agent')),
    worker_id            text NOT NULL CHECK (worker_id ~ '^worker\.[a-z0-9_]{1,50}$'),   -- a capability id in voice_agent/capabilities
    step                 text NOT NULL DEFAULT '' CHECK (step ~ '^[a-z_]{0,30}$'),        -- a Pipeline step, '' for the loop itself
    every_s              integer NOT NULL CHECK (every_s BETWEEN 0 AND 604800),           -- how often a pass is due; 0: it runs once
    first_seen_at        timestamptz NOT NULL DEFAULT now(),
    last_pass_at         timestamptz,                                                     -- liveness: a pass finished
    last_ok_at           timestamptz,                                                     -- health: a pass finished without an error
    last_fail_at         timestamptz,
    consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    passes               bigint NOT NULL DEFAULT 0 CHECK (passes >= 0),
    failures             bigint NOT NULL DEFAULT 0 CHECK (failures >= 0),
    items                bigint NOT NULL DEFAULT 0 CHECK (items >= 0),                    -- what its passes did, in total (for the operator)
    last_duration_ms     integer CHECK (last_duration_ms BETWEEN 0 AND 86400000),
    last_error_class     text NOT NULL DEFAULT '' CHECK (last_error_class ~ '^([A-Za-z][A-Za-z0-9_]{0,39})?$'),  -- a class name, never a message
    stopped_at           timestamptz,                                                     -- a clean shutdown; a later pass clears it
    updated_at           timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (process, worker_id, step)
);
ALTER TABLE worker_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE worker_state FORCE ROW LEVEL SECURITY;
-- The one policy is for the owner role, which the SECURITY DEFINER functions below run as (as for agent_instances);
-- no other role has a policy or a grant, so the agent and the dashboard cannot touch the table.
CREATE POLICY worker_state_owner ON worker_state FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

-- ------------------------------------------------------------------ what a worker's numbers mean

-- stopped: shut down cleanly (and no pass since). unknown: it has never reported. stale: no pass has finished for three of
-- its own intervals (at least two minutes), so it may be stuck or gone. failing: it is alive, but its passes fail: three
-- in a row, or a failure after which it has not had a good pass for three intervals (a worker that runs once fails at
-- once). Otherwise running. Pure: it reads nothing.
CREATE FUNCTION worker_health(p_every integer, p_pass timestamptz, p_ok timestamptz, p_fail timestamptz, p_fails integer,
                              p_stopped timestamptz, p_seen timestamptz, p_now timestamptz)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN p_stopped IS NOT NULL AND (p_pass IS NULL OR p_stopped >= p_pass) THEN 'stopped'
        WHEN p_pass IS NULL THEN 'unknown'
        WHEN p_every > 0 AND p_now - p_pass > make_interval(secs => greatest(3 * p_every, 120)::double precision) THEN 'stale'
        WHEN p_fails >= 3 OR (p_every = 0 AND p_fails >= 1) THEN 'failing'
        WHEN p_every > 0 AND p_fail IS NOT NULL AND (p_ok IS NULL OR p_fail > p_ok)
             AND p_now - coalesce(p_ok, p_seen) > make_interval(secs => greatest(3 * p_every, 120)::double precision) THEN 'failing'
        ELSE 'running'
    END
$$;

-- ------------------------------------------------------------------ what the processes write

-- One call writes a batch (at most 50 rows) of what workers saw since their last call. The process is the CONNECTING ROLE's,
-- never the caller's say-so: the dashboard role writes dashboard workers, the agent role writes worker.agent_* ones, and a
-- row for the other's worker is skipped. Counts are DELTAS, added to the row, so two instances or a restart never overwrite
-- each other; times are AGES in seconds, so the clocks of two machines never matter. A malformed row is skipped, never the
-- others; returns how many were taken. A row {"worker": ..., "step": ..., "stopped": true} marks a clean shutdown.
CREATE FUNCTION worker_beat(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    who text;
    r jsonb;
    taken integer := 0;
    wid text; stp text; every integer; fails integer; dur integer; cls text;
    pass_age numeric; ok_age numeric; fail_age numeric;
    d_pass bigint; d_fail bigint; d_items bigint;
BEGIN
    who := CASE session_user WHEN 'callvilo_dashboard' THEN 'dashboard' WHEN 'callvilo_agent' THEN 'agent' END;
    IF who IS NULL THEN
        RAISE EXCEPTION 'worker_beat: not for this role';
    END IF;
    IF p_rows IS NULL OR jsonb_typeof(p_rows) <> 'array' OR jsonb_array_length(p_rows) > 50 OR octet_length(p_rows::text) > 30000 THEN
        RAISE EXCEPTION 'worker_beat: a list of at most 50 rows';
    END IF;
    FOR r IN SELECT value FROM jsonb_array_elements(p_rows) LOOP
        BEGIN
            CONTINUE WHEN jsonb_typeof(r) <> 'object';
            wid := r->>'worker';
            stp := coalesce(r->>'step', '');
            CONTINUE WHEN wid IS NULL OR wid !~ '^worker\.[a-z0-9_]{1,50}$' OR stp !~ '^[a-z_]{0,30}$';
            CONTINUE WHEN (wid LIKE 'worker.agent\_%') <> (who = 'agent');
            IF coalesce((r->>'stopped')::boolean, false) THEN
                UPDATE public.worker_state SET stopped_at = now(), updated_at = now()
                 WHERE process = who AND worker_id = wid AND step = stp;
                IF FOUND THEN taken := taken + 1; END IF;
                CONTINUE;
            END IF;
            every := (r->>'every_s')::integer;
            pass_age := (r->>'pass_age_s')::numeric;
            ok_age := (r->>'ok_age_s')::numeric;
            fail_age := (r->>'fail_age_s')::numeric;
            fails := coalesce((r->>'consecutive_failures')::integer, 0);
            d_pass := coalesce((r->>'d_passes')::bigint, 0);
            d_fail := coalesce((r->>'d_failures')::bigint, 0);
            d_items := coalesce((r->>'d_items')::bigint, 0);
            dur := (r->>'duration_ms')::integer;
            cls := coalesce(r->>'error_class', '');
            CONTINUE WHEN every IS NULL OR every NOT BETWEEN 0 AND 604800
                       OR pass_age IS NULL OR pass_age NOT BETWEEN 0 AND 864000
                       OR (ok_age IS NOT NULL AND ok_age NOT BETWEEN 0 AND 864000)
                       OR (fail_age IS NOT NULL AND fail_age NOT BETWEEN 0 AND 864000)
                       OR fails NOT BETWEEN 0 AND 1000000
                       OR d_pass NOT BETWEEN 0 AND 100000000 OR d_fail NOT BETWEEN 0 AND 100000000 OR d_items NOT BETWEEN 0 AND 1000000000
                       OR (dur IS NOT NULL AND dur NOT BETWEEN 0 AND 86400000)
                       OR cls !~ '^([A-Za-z][A-Za-z0-9_]{0,39})?$';
            INSERT INTO public.worker_state AS w (process, worker_id, step, every_s, last_pass_at, last_ok_at, last_fail_at,
                                           consecutive_failures, passes, failures, items, last_duration_ms, last_error_class)
            VALUES (who, wid, stp, every, now() - pass_age * interval '1 second',
                    now() - ok_age * interval '1 second', now() - fail_age * interval '1 second',
                    fails, d_pass, d_fail, d_items, dur, cls)
            ON CONFLICT (process, worker_id, step) DO UPDATE SET
                every_s = EXCLUDED.every_s,
                last_pass_at = greatest(w.last_pass_at, EXCLUDED.last_pass_at),
                last_ok_at = greatest(w.last_ok_at, EXCLUDED.last_ok_at),
                last_fail_at = greatest(w.last_fail_at, EXCLUDED.last_fail_at),
                -- the writer with the newest pass says how it stands now
                consecutive_failures = CASE WHEN EXCLUDED.last_pass_at >= coalesce(w.last_pass_at, '-infinity') THEN EXCLUDED.consecutive_failures
                                            ELSE w.consecutive_failures END,
                last_duration_ms = CASE WHEN EXCLUDED.last_pass_at >= coalesce(w.last_pass_at, '-infinity') THEN EXCLUDED.last_duration_ms
                                        ELSE w.last_duration_ms END,
                last_error_class = CASE WHEN EXCLUDED.last_error_class <> '' THEN EXCLUDED.last_error_class ELSE w.last_error_class END,
                passes = w.passes + EXCLUDED.passes,
                failures = w.failures + EXCLUDED.failures,
                items = w.items + EXCLUDED.items,
                stopped_at = CASE WHEN w.stopped_at IS NOT NULL AND EXCLUDED.last_pass_at > w.stopped_at THEN NULL ELSE w.stopped_at END,
                updated_at = now();
            taken := taken + 1;
        EXCEPTION WHEN data_exception OR check_violation THEN
            CONTINUE;  -- a malformed number or boolean, or a value the table refuses: this row only. Any other error is raised.
        END;
    END LOOP;
    RETURN taken;
END $$;

-- ------------------------------------------------------------------ what a business may read

-- For the workers that matter to THIS workspace only (the transaction's app.workspace_id; nothing outside one): whether each
-- is running, failing, stale or unknown, and how long ago its last pass and its last good pass were. Where a worker runs in
-- several steps (the Pipeline) the worst step speaks. Platform-only workers are not here; no counts, no error names, no
-- instance, no process. Which workers matter to a workspace is decided here, from that workspace's own settings.
CREATE FUNCTION worker_status()
RETURNS TABLE (worker_id text, state text, last_pass_age_s integer, last_ok_age_s integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH me AS (SELECT public.app_workspace() AS ws),
    relevant(worker_id) AS (
        SELECT v.worker_id
          FROM me, LATERAL (VALUES
              ('worker.dialer', EXISTS (SELECT 1 FROM public.callout_settings c WHERE c.workspace_id = me.ws)),
              ('worker.whatsapp_replies', EXISTS (SELECT 1 FROM public.whatsapp_numbers n WHERE n.workspace_id = me.ws)),
              ('worker.whatsapp_lead_notes', EXISTS (SELECT 1 FROM public.whatsapp_numbers n WHERE n.workspace_id = me.ws)),
              ('worker.pipeline', EXISTS (SELECT 1 FROM public.workspaces w WHERE w.id = me.ws AND w.pipeline)),
              ('worker.pipeline_team_updates', EXISTS (SELECT 1 FROM public.workspaces w WHERE w.id = me.ws AND w.pipeline)),
              ('worker.google_calendar', EXISTS (SELECT 1 FROM public.calendar_connections g WHERE g.workspace_id = me.ws)),
              ('worker.low_credit_emails', EXISTS (SELECT 1 FROM public.workspaces w WHERE w.id = me.ws)),
              ('worker.notices', EXISTS (SELECT 1 FROM public.phone_numbers p WHERE p.workspace_id = me.ws)),
              ('worker.auto_release', EXISTS (SELECT 1 FROM public.phone_numbers p WHERE p.workspace_id = me.ws))
          ) AS v(worker_id, ok)
         WHERE me.ws IS NOT NULL AND v.ok
    ),
    rows AS (
        SELECT r.worker_id,
               public.worker_health(s.every_s, s.last_pass_at, s.last_ok_at, s.last_fail_at, s.consecutive_failures,
                                    s.stopped_at, s.first_seen_at, now()) AS health,
               s.last_pass_at, s.last_ok_at
          FROM relevant r LEFT JOIN public.worker_state s ON s.worker_id = r.worker_id
    ),
    ranked AS (
        SELECT worker_id,
               CASE health WHEN 'failing' THEN 4 WHEN 'stale' THEN 3 WHEN 'stopped' THEN 3 WHEN 'running' THEN 1 ELSE 0 END AS rank,
               last_pass_at, last_ok_at
          FROM rows
    )
    SELECT worker_id,
           (ARRAY['unknown', 'running', 'unknown', 'stale', 'failing'])[max(rank) + 1],
           floor(extract(epoch FROM now() - max(last_pass_at)))::integer,
           floor(extract(epoch FROM now() - max(last_ok_at)))::integer
      FROM ranked
     GROUP BY worker_id
     ORDER BY worker_id
$$;

REVOKE ALL ON FUNCTION worker_health(integer, timestamptz, timestamptz, timestamptz, integer, timestamptz, timestamptz, timestamptz),
                       worker_beat(jsonb), worker_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION worker_beat(jsonb) TO callvilo_dashboard, callvilo_agent;
GRANT EXECUTE ON FUNCTION worker_status() TO callvilo_dashboard;
