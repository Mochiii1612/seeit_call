-- Hand-run rollback of migrations/0091_dialer_claim.sql (S3a-2). NOT applied by dashboard/migrate.py (it lives outside dashboard/migrations/).
-- Run it as a superuser or callvilo_owner:   psql -d callvilo -f docs/DIALER_CLAIM_ROLLBACK.sql
-- It puts back claim_due_callbacks exactly as migrations/0088_dialer_safety.sql made it (the body below is that file's, word for word; the
-- signature, SECURITY DEFINER and search_path are the same, and CREATE OR REPLACE keeps the grants) and forgets migration 0091. It changes no
-- table, column, index or grant and deletes no data. Safe to run twice. The claim it restores asks pipeline_call_hold about every queued
-- Pipeline call again, so a claim is slower (about 92 ms instead of about 40 ms for 1,800 queued calls) but is the one 0088 shipped.
-- ORDER: run this BEFORE docs/DIALER_SAFETY_ROLLBACK.sql when both are wanted (run after it, this file now REFUSES, see the guard below; that one restores the 0052 claim, which does not call
-- pipeline_call_hold, and drops the function; run after it, this file would put back a claim that needs the dropped function). It is
-- independent of docs/AUTOMATION_ADMITS_ROLLBACK.sql and docs/AUTOMATION_CENTRE_ROLLBACK.sql, which touch other objects, in either order.
BEGIN;
-- ORDER GUARD (31 Dec 2026): the claim below is 0088's, which asks pipeline_call_hold about queued calls. If docs/DIALER_SAFETY_ROLLBACK.sql has already
-- dropped that function, this file would put back a claim that fails on every call (42883) and so places no calls. It raises (55000) and changes
-- NOTHING instead. (After the dialer-safety rollback there is nothing of 0091 left to undo: that file replaced the claim and forgot 0091.)
-- Run with  psql -v ON_ERROR_STOP=1 -d callvilo -f <this file>.  Expert override: SET callvilo.rollback_override = 'on';  (tests only).
DO $guard$
BEGIN
    IF coalesce(current_setting('callvilo.rollback_override', true), '') <> 'on'
       AND to_regprocedure('public.pipeline_call_hold(uuid, uuid)') IS NULL THEN
        RAISE EXCEPTION 'cannot roll back 0091: pipeline_call_hold (0088) is gone, so 0088''s claim cannot be put back; docs/DIALER_SAFETY_ROLLBACK.sql already replaced the claim and forgot 0091'
              USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
END $guard$;
SET ROLE callvilo_owner;

CREATE OR REPLACE FUNCTION claim_due_callbacks(p_now timestamptz, p_max_live integer, p_min_balance bigint,
                                               p_check_balance boolean)
RETURNS TABLE (id uuid, workspace_id uuid, employee_id uuid, to_number text, from_number text, attempts smallint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    slots integer;
    chosen uuid[] := '{}';
    seen uuid[] := '{}';
    c record;
BEGIN
    IF p_now IS NULL OR p_max_live IS NULL OR p_max_live < 1 THEN
        RAISE EXCEPTION 'claim_due_callbacks needs a time and at least one line';
    END IF;
    PERFORM pipeline_control_lock();  -- one claim at a time, and never alongside a Pause, Stop or rule switch
    -- A Pipeline call whose to-do is closed or whose run is stopped is not made.
    UPDATE outbound_calls o SET status = 'cancelled', closed_at = p_now,
           result = CASE pipeline_call_hold(o.workspace_id, o.pipeline_task_id) WHEN 'stopped' THEN 'Stopped'
                    ELSE 'The to-do was closed' END
    WHERE o.status = 'queued' AND o.purpose = 'pipeline'
      AND pipeline_call_hold(o.workspace_id, o.pipeline_task_id) IN ('gone', 'no_contact', 'stopped');
    -- Held (paused or switched off) Pipeline calls wait; they are not given up for being late.
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now,
           result = 'Not reached within 3 days of the time they asked for'
    WHERE o.status = 'queued' AND o.purpose <> 'campaign' AND o.due_at < p_now - interval '3 days'
      AND (o.purpose <> 'pipeline' OR pipeline_call_hold(o.workspace_id, o.pipeline_task_id) = '');
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now,
           result = 'Not reached while their enquiry was recent (7 days)'
    WHERE o.status = 'queued' AND o.purpose = 'campaign' AND o.call_by <= p_now;
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now, result = 'Not reached in time'
    WHERE o.status = 'queued' AND o.purpose = 'pipeline' AND o.call_by <= p_now;
    -- A retry queued after its campaign was stopped (the try was under way), or whose campaign is gone.
    UPDATE outbound_calls o SET status = 'cancelled', closed_at = p_now, result = 'The campaign was stopped'
    WHERE o.status = 'queued' AND o.purpose = 'campaign'
      AND NOT EXISTS (SELECT 1 FROM campaigns g WHERE g.id = o.campaign_id AND g.status IN ('running', 'paused'));
    -- A try whose end never came (no hang-up callback, no record): 20 minutes is twice the longest call.
    PERFORM queue_retry_or_give_up(o.id, 'The last try did not finish')
    FROM outbound_calls o WHERE o.status = 'calling' AND o.last_try_at < p_now - interval '20 minutes';
    -- Credit (CREDITS=1): a running campaign the business's balance can't cover one more call of
    -- (its reserve) is paused, and the pause logged; the owner resumes it after adding credit.
    IF p_check_balance THEN
        WITH short AS (
            UPDATE campaigns g SET status = 'paused', paused_reason = 'credit'
            WHERE g.status = 'running' AND g.reserve_paise > 0
              AND EXISTS (SELECT 1 FROM outbound_calls o WHERE o.campaign_id = g.id AND o.status = 'queued')
              AND (SELECT coalesce(sum(l.amount_paise), 0) FROM credit_ledger l
                   WHERE l.workspace_id = g.workspace_id) < g.reserve_paise
            RETURNING g.workspace_id, g.name, g.reserve_paise)
        INSERT INTO activity_log (workspace_id, actor, action, target, after)
        SELECT s.workspace_id, 'Callvilo', 'campaign.paused', s.name,
               'Out of credit (a call can cost up to ₹' || to_char(s.reserve_paise / 100.0, 'FM999999990.00') || ')'
        FROM short s;
    END IF;
    -- Opt-outs: 5 people reached by a business's campaign calls asked not to be called within 10 days
    -- (since its owner last reviewed them): every running campaign of that business is paused.
    WITH over AS (
        UPDATE campaigns g SET status = 'paused', paused_reason = 'optouts'
        WHERE g.status = 'running' AND campaign_optouts(g.workspace_id, p_now) >= 5
        RETURNING g.workspace_id, g.name)
    INSERT INTO activity_log (workspace_id, actor, action, target, after)
    SELECT o.workspace_id, 'Callvilo', 'campaign.paused', o.name, '5 people asked not to be called in 10 days'
    FROM over o;
    UPDATE campaigns g SET status = 'finished', finished_at = p_now
    WHERE g.status = 'running'
      AND NOT EXISTS (SELECT 1 FROM outbound_calls o WHERE o.campaign_id = g.id AND o.status IN ('queued', 'calling'));

    slots := p_max_live - (SELECT count(*) FROM outbound_calls o WHERE o.status = 'calling');
    IF slots <= 0 THEN
        RETURN;
    END IF;
    FOR c IN
        SELECT o.id, o.workspace_id, line.e164, o.purpose, o.pipeline_task_id
        FROM outbound_calls o
        JOIN callout_settings s ON s.workspace_id = o.workspace_id
                               AND CASE o.purpose WHEN 'reminder' THEN s.reminders_on
                                                  WHEN 'campaign' THEN EXISTS (
                                                      SELECT 1 FROM campaigns g
                                                      WHERE g.id = o.campaign_id AND g.status = 'running')
                                                  WHEN 'pipeline' THEN true
                                                  ELSE s.callbacks_on END
        JOIN workspaces w ON w.id = o.workspace_id AND w.status = 'active'
        JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id AND e.status = 'live'
        CROSS JOIN LATERAL (SELECT p.e164 FROM phone_numbers p
                            WHERE p.workspace_id = o.workspace_id AND p.employee_id = o.employee_id
                              AND p.status = 'active' AND p.rent_stopped_at IS NULL
                            ORDER BY p.created_at LIMIT 1) line
        WHERE o.status = 'queued' AND o.due_at <= p_now AND o.attempts < s.max_attempts
          AND (o.call_by IS NULL OR o.call_by > p_now)
          AND (o.purpose <> 'pipeline' OR (w.pipeline AND o.to_number = ANY (w.pilot_numbers)
                                           AND pipeline_call_hold(o.workspace_id, o.pipeline_task_id) = ''))
          AND (o.last_try_at IS NULL OR o.last_try_at + make_interval(mins => s.retry_gap_min) <= p_now)
          AND extract(isodow FROM p_now AT TIME ZONE w.timezone)::smallint = ANY (s.days)
          AND (p_now AT TIME ZONE w.timezone)::time BETWEEN s.from_time AND s.to_time
          AND NOT EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = o.workspace_id AND d.number = o.to_number)
          AND NOT EXISTS (SELECT 1 FROM outbound_calls b WHERE b.workspace_id = o.workspace_id AND b.status = 'calling')
          AND (NOT p_check_balance OR (SELECT coalesce(sum(l.amount_paise), 0) FROM credit_ledger l
                                       WHERE l.workspace_id = o.workspace_id)
                                      >= greatest(p_min_balance, coalesce((SELECT g.reserve_paise FROM campaigns g
                                                                           WHERE g.id = o.campaign_id), 0)))
        ORDER BY (o.purpose = 'campaign'), o.due_at, o.created_at
        FOR UPDATE OF o SKIP LOCKED
    LOOP
        CONTINUE WHEN c.workspace_id = ANY (seen);  -- one call at a time per business
        -- The to-do as it is now, held until this claim commits: one being closed is passed over.
        IF c.purpose = 'pipeline' THEN
            PERFORM 1 FROM pipeline_tasks t WHERE t.id = c.pipeline_task_id AND t.status = 'open'
            FOR SHARE SKIP LOCKED;
            CONTINUE WHEN NOT FOUND;
        END IF;
        seen := seen || c.workspace_id;
        UPDATE outbound_calls o SET status = 'calling', attempts = o.attempts + 1, last_try_at = p_now,
               from_number = c.e164, provider_call_id = '', answered_at = NULL, result = ''
        WHERE o.id = c.id;
        chosen := chosen || c.id;
        EXIT WHEN cardinality(chosen) >= slots;
    END LOOP;
    RETURN QUERY SELECT o.id, o.workspace_id, o.employee_id, o.to_number, o.from_number, o.attempts
                 FROM outbound_calls o WHERE o.id = ANY (chosen) ORDER BY o.due_at;
END $$;

DELETE FROM schema_migrations WHERE name = '0091_dialer_claim.sql';
RESET ROLE;
COMMIT;
