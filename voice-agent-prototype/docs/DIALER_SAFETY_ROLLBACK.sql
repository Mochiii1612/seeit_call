-- Puts back what migrations/0088_dialer_safety.sql replaced: the claim (0052), the retry (0036) and the due WhatsApps
-- (0059), word for word, and drops its functions. Run it AFTER the dashboard code is back to the version before 0088
-- (which calls none of them), as a superuser: psql -d callvilo -f docs/DIALER_SAFETY_ROLLBACK.sql
-- pipeline_tasks.from_run_id (with its index and foreign key) is DROPPED (31 Dec 2026; it used to stay, which made the next deploy stop at
-- 0088 with "column already exists"). What is lost: which run a WhatsApp to-do came from. Only the new code reads it (the run's live page,
-- the WhatsApp hold), and the next deploy's migration 0088 fills it again for every open to-do of a running or paused run, which is the only
-- place it is used for a decision. With these back, a paused or stopped run's ringing call is retried and a switched-off rule still calls.
-- It also forgets migration 0091: the claim 0091 made is replaced below (by the pre-0088 one), so the next deploy must apply 0088 AND 0091.
-- Run docs/DIALER_CLAIM_ROLLBACK.sql BEFORE this file. That one now refuses to run after this one (it would put back a claim that needs
-- the functions dropped here); this file is safe whichever comes first, and safe to run twice.
BEGIN;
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
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now,
           result = 'Not reached within 3 days of the time they asked for'
    WHERE o.status = 'queued' AND o.purpose <> 'campaign' AND o.due_at < p_now - interval '3 days';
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
        SELECT o.id, o.workspace_id, line.e164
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
          AND (o.purpose <> 'pipeline' OR (w.pipeline AND o.to_number = ANY (w.pilot_numbers)))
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

CREATE OR REPLACE FUNCTION queue_retry_or_give_up(p_id uuid, p_why text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    tries smallint;
    allowed smallint;
    test boolean;
BEGIN
    SELECT o.attempts, coalesce(s.max_attempts, 3), o.consent_said LIKE 'Test call%' INTO tries, allowed, test
    FROM outbound_calls o LEFT JOIN callout_settings s ON s.workspace_id = o.workspace_id
    WHERE o.id = p_id AND o.status = 'calling';
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF tries >= allowed OR test THEN
        UPDATE outbound_calls SET status = 'gave_up', closed_at = now(),
               result = left(CASE WHEN test THEN p_why
                                  ELSE p_why || ' after ' || tries || CASE WHEN tries = 1 THEN ' try' ELSE ' tries' END
                             END, 200)
        WHERE id = p_id;
        RETURN 'gave_up';
    END IF;
    UPDATE outbound_calls SET status = 'queued', result = left(p_why, 200) WHERE id = p_id;
    RETURN 'queued';
END $$;

CREATE OR REPLACE FUNCTION pipeline_due_messages(p_now timestamptz, p_limit integer)
RETURNS TABLE (workspace_id uuid, task_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.workspace_id, t.id FROM pipeline_tasks t
    JOIN workspaces w ON w.id = t.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE t.status = 'open' AND t.owner = 'ai'
      AND t.kind IN ('send_brochure', 'ask_resume', 'send_college_brochure', 'wa_batch_reminder', 'wa_meeting_reminder',
                     'send_course', 'send_timings', 'send_course_list')
      AND coalesce(t.due_at, t.created_at) <= p_now
    ORDER BY coalesce(t.due_at, t.created_at)
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;

DROP FUNCTION IF EXISTS outbound_release_held(uuid);
DROP FUNCTION IF EXISTS pipeline_message_hold(uuid, uuid);
DROP FUNCTION IF EXISTS pipeline_call_hold(uuid, uuid);
DROP FUNCTION IF EXISTS pipeline_control_lock();
DO $notice$
DECLARE n bigint;
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'pipeline_tasks' AND column_name = 'from_run_id') THEN
        EXECUTE 'SELECT count(*) FROM public.pipeline_tasks WHERE from_run_id IS NOT NULL' INTO n;
        RAISE NOTICE 'dropping pipeline_tasks.from_run_id: % to-dos name the run they came from (they are found again for open ones by migration 0088)', n;
    END IF;
END $notice$;
ALTER TABLE pipeline_tasks DROP COLUMN IF EXISTS from_run_id;
DELETE FROM schema_migrations WHERE name IN ('0088_dialer_safety.sql', '0091_dialer_claim.sql');
RESET ROLE;
COMMIT;
