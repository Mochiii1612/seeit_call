-- Phase 2c-1 hardening: worker_state when MORE THAN ONE instance reports the same worker (a hand-started duplicate, a restart whose
-- old process is still shutting down, or a scale-out one day). Migration 0083 kept ONE row per (process, worker, step) and let
-- the instance that passed last say how the worker stood, so two reporters made the status flip between running and failing on
-- every batch, a clean stop of one made the other look stopped, and two batches whose rows came in opposite orders could
-- deadlock. Nothing changes in the table (no new column, no new row per instance, no instance id): only the two functions.
--
--   worker_health   reads only times that can move forward and nothing else: last_pass_at, last_ok_at, last_fail_at, stopped_at.
--                   So it does not depend on which instance wrote last, or in what order batches arrived.
--                     running  some pass finished WITHOUT an error within three intervals (at least two minutes)
--                     failing  passes are finishing, but none has been good for that long (a worker that runs once: its last
--                              pass failed)
--                     stale    no pass has finished for three intervals (at least two minutes)
--                     stopped  a clean shutdown, and no pass newer than the stopping instance's own last one
--                     unknown  it has never reported
--                   The failures-in-a-row count is for the operator and no longer decides: it is the last reporter's alone.
--   worker_beat     * takes the rows of a batch in ONE fixed order (worker, step; a stop row after the ordinary rows of its key), so
--                     two writers always lock the same rows in the same order: no deadlock, whatever order they send in
--                   * a stop row says when the stopping instance's OWN last pass was (pass_age_s) and marks the worker stopped
--                     only up to that moment: any later pass, from any instance, whenever it arrives, makes the worker run again.
--                     A stop row without pass_age_s is skipped (it cannot be told from an older instance's)
--                   * the error NAME is that of the newest failure, and the interval, the failures in a row and the duration are
--                     those of the newest pass, not of the latest arrival
--
-- A worker some instance of which is healthy reads as running even if another fails or has died: a dead sibling is not visible
-- to a business (nor in worker_state; one row per worker is by design). If a second instance is ever run on purpose, per-instance
-- rows with the same aggregation are the next step. Counts are unchanged (still added as deltas, exact under concurrent writes).
--
-- Additive: CREATE OR REPLACE keeps the owner, the grants and the table. Hand-run rollback to the 0083 behaviour, which leaves the
-- table and everything else in place: docs/WORKER_STATE_0084_ROLLBACK.sql (docs/TASK_OBSERVE_ROLLBACK.sql still removes it all).

CREATE OR REPLACE FUNCTION worker_health(p_every integer, p_pass timestamptz, p_ok timestamptz, p_fail timestamptz, p_fails integer,
                                         p_stopped timestamptz, p_seen timestamptz, p_now timestamptz)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN p_stopped IS NOT NULL AND (p_pass IS NULL OR p_stopped >= p_pass) THEN 'stopped'
        WHEN p_pass IS NULL THEN 'unknown'
        WHEN p_every > 0 AND p_now - p_pass > make_interval(secs => greatest(3 * p_every, 120)::double precision) THEN 'stale'
        WHEN p_every = 0 THEN CASE WHEN p_fail IS NOT NULL AND (p_ok IS NULL OR p_fail > p_ok) THEN 'failing' ELSE 'running' END
        WHEN p_ok IS NOT NULL AND p_now - p_ok <= make_interval(secs => greatest(3 * p_every, 120)::double precision) THEN 'running'
        WHEN p_ok IS NULL AND p_now - p_seen <= make_interval(secs => greatest(3 * p_every, 120)::double precision) THEN 'running'
        ELSE 'failing'
    END
$$;

CREATE OR REPLACE FUNCTION worker_beat(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    who text;
    r jsonb;
    taken integer := 0;
    wid text; stp text; every integer; fails integer; dur integer; cls text;
    pass_age numeric; ok_age numeric; fail_age numeric; stop_age numeric;
    d_pass bigint; d_fail bigint; d_items bigint;
BEGIN
    who := CASE session_user WHEN 'callvilo_dashboard' THEN 'dashboard' WHEN 'callvilo_agent' THEN 'agent' END;
    IF who IS NULL THEN
        RAISE EXCEPTION 'worker_beat: not for this role';
    END IF;
    IF p_rows IS NULL OR jsonb_typeof(p_rows) <> 'array' OR jsonb_array_length(p_rows) > 50 OR octet_length(p_rows::text) > 30000 THEN
        RAISE EXCEPTION 'worker_beat: a list of at most 50 rows';
    END IF;
    -- One fixed order for every writer: the rows are locked in this order, so two batches can never wait on each other.
    FOR r IN SELECT value FROM jsonb_array_elements(p_rows)
             ORDER BY value->>'worker', value->>'step', (value->>'stopped') IS NOT NULL LOOP
        BEGIN
            CONTINUE WHEN jsonb_typeof(r) <> 'object';
            wid := r->>'worker';
            stp := coalesce(r->>'step', '');
            CONTINUE WHEN wid IS NULL OR wid !~ '^worker\.[a-z0-9_]{1,50}$' OR stp !~ '^[a-z_]{0,30}$';
            CONTINUE WHEN (wid LIKE 'worker.agent\_%') <> (who = 'agent');
            IF coalesce((r->>'stopped')::boolean, false) THEN
                stop_age := (r->>'pass_age_s')::numeric;
                CONTINUE WHEN stop_age IS NULL OR stop_age NOT BETWEEN 0 AND 864000;
                -- stopped up to one second after the stopping instance's own last pass, and never moved back: a pass newer than
                -- that, from any instance and whenever it arrives, is newer than the stop and the worker is running again
                UPDATE public.worker_state SET stopped_at = greatest(coalesce(stopped_at, '-infinity'::timestamptz),
                                                                     now() - stop_age * interval '1 second' + interval '1 second'),
                                               updated_at = now()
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
                -- what the newest pass says (a pass from another instance that is OLDER changes none of these)
                every_s = CASE WHEN EXCLUDED.last_pass_at >= coalesce(w.last_pass_at, '-infinity') THEN EXCLUDED.every_s ELSE w.every_s END,
                consecutive_failures = CASE WHEN EXCLUDED.last_pass_at >= coalesce(w.last_pass_at, '-infinity') THEN EXCLUDED.consecutive_failures
                                            ELSE w.consecutive_failures END,
                last_duration_ms = CASE WHEN EXCLUDED.last_pass_at >= coalesce(w.last_pass_at, '-infinity') THEN EXCLUDED.last_duration_ms
                                        ELSE w.last_duration_ms END,
                -- the name of the newest failure
                last_error_class = CASE WHEN EXCLUDED.last_error_class <> '' AND EXCLUDED.last_fail_at IS NOT NULL
                                             AND (w.last_fail_at IS NULL OR EXCLUDED.last_fail_at >= w.last_fail_at)
                                        THEN EXCLUDED.last_error_class ELSE w.last_error_class END,
                -- times only move forward, so the order batches arrive in cannot matter
                last_pass_at = greatest(w.last_pass_at, EXCLUDED.last_pass_at),
                last_ok_at = greatest(w.last_ok_at, EXCLUDED.last_ok_at),
                last_fail_at = greatest(w.last_fail_at, EXCLUDED.last_fail_at),
                -- counts are added: exact however many instances write
                passes = w.passes + EXCLUDED.passes,
                failures = w.failures + EXCLUDED.failures,
                items = w.items + EXCLUDED.items,
                updated_at = now();
            taken := taken + 1;
        EXCEPTION WHEN data_exception OR check_violation THEN
            CONTINUE;  -- a malformed number or boolean, or a value the table refuses: this row only. Any other error is raised.
        END;
    END LOOP;
    RETURN taken;
END $$;
