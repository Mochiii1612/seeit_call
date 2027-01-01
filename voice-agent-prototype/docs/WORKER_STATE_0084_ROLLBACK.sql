-- Hand-run rollback of migration 0084 ONLY (worker_state_instances): puts back the two functions exactly as migration 0083 made them.
-- It touches nothing else: the table, its data, its policy, the third function (worker_status) and every grant stay, so 0083 and
-- everything before it are as they were. NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/); run it as the
-- database owner role. After it a worker with two reporting instances again reads as whichever passed last (the problem 0084 fixed),
-- and a stop row without the instance's own last-pass age is again taken as stopped now. To remove worker_state altogether use
-- docs/TASK_OBSERVE_ROLLBACK.sql, which drops the functions and the table.
-- It forgets migration 0084 itself (31 Dec 2026: this used to be a manual step). Run it BEFORE docs/TASK_OBSERVE_ROLLBACK.sql: that one
-- removes the table, and this file would then re-create two functions with nothing under them. It refuses when the table is gone.
BEGIN;
-- ORDER GUARD (31 Dec 2026): the functions below are 0083's, which need the worker_state table 0083 made.
-- It raises (55000) and changes NOTHING when the order is wrong. Run with  psql -v ON_ERROR_STOP=1 -d callvilo -f <this file>.
-- An expert who really means to break the order can say so first:  SET callvilo.rollback_override = 'on';  (the tests use it to
-- simulate a missing table; do not use it on production).
DO $guard$
BEGIN
    IF coalesce(current_setting('callvilo.rollback_override', true), '') <> 'on'
       AND to_regclass('public.worker_state') IS NULL THEN
        RAISE EXCEPTION 'cannot roll back 0084: worker_state (0083) is already gone, so 0083''s functions would be left with no table under them. Nothing of 0084 is left either (docs/TASK_OBSERVE_ROLLBACK.sql removed it)'
              USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
END $guard$;

CREATE OR REPLACE FUNCTION worker_health(p_every integer, p_pass timestamptz, p_ok timestamptz, p_fail timestamptz, p_fails integer,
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

CREATE OR REPLACE FUNCTION worker_beat(p_rows jsonb)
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

DELETE FROM schema_migrations WHERE name = '0084_worker_state_instances.sql';

COMMIT;
