-- Phase 10e (15 Dec 2026): a business's campaigns pause when the people they reach ask not to be called.
--
-- TRAI bars a sender after 5 complaints in 10 days. Complaints go to TRAI (1909, the DND app) and we
-- never see them; the nearest we see is people asking us not to call them (do_not_call, source
-- 'caller', from the call they said it on). So at 5 of those from a business's campaign calls in 10
-- days, its running campaigns pause, before complaints add up.
--
--   campaign_optouts(ws, now)   how many people reached by the workspace's campaign calls asked not
--                               to be called in the 10 days before `now`, counting only since its
--                               owner last confirmed reviewing them (callout_settings.optouts_reviewed_at).
--   campaigns.paused_reason     adds 'optouts'.
--   callout_settings.optouts_reviewed_at   when the owner last ticked that they reviewed the scripts
--                               and lists (to resume or start while at the limit): the count starts again.
--
-- claim_due_callbacks (0033) is replaced: at 5, every running campaign of that business is paused and
-- the pause logged as Callvilo. The 140-number part of 10e waits for Vobiz's answers.
--
-- Widens campaigns' paused_reason check; otherwise only adds.

ALTER TABLE campaigns DROP CONSTRAINT campaigns_paused_reason_check;
ALTER TABLE campaigns ADD CONSTRAINT campaigns_paused_reason_check
    CHECK (paused_reason IN ('', 'owner', 'credit', 'optouts'));
ALTER TABLE callout_settings ADD COLUMN optouts_reviewed_at timestamptz;

CREATE FUNCTION campaign_optouts(p_ws uuid, p_now timestamptz)
RETURNS integer
LANGUAGE sql STABLE SET search_path = public, pg_temp
AS $$
    SELECT count(*)::integer
    FROM do_not_call d
    WHERE d.workspace_id = p_ws AND d.source = 'caller'
      AND d.added_at > greatest(p_now - interval '10 days',
                                coalesce((SELECT s.optouts_reviewed_at FROM callout_settings s
                                          WHERE s.workspace_id = p_ws), '-infinity'))
      AND d.added_at <= p_now
      AND EXISTS (SELECT 1 FROM outbound_calls o
                  WHERE o.workspace_id = p_ws AND o.purpose = 'campaign' AND o.result_call_id = d.call_id)
$$;
GRANT EXECUTE ON FUNCTION campaign_optouts(uuid, timestamptz) TO callvilo_dashboard;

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
                                                  ELSE s.callbacks_on END
        JOIN workspaces w ON w.id = o.workspace_id AND w.status = 'active'
        JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id AND e.status = 'live'
        CROSS JOIN LATERAL (SELECT p.e164 FROM phone_numbers p
                            WHERE p.workspace_id = o.workspace_id AND p.employee_id = o.employee_id
                              AND p.status = 'active' AND p.rent_stopped_at IS NULL
                            ORDER BY p.created_at LIMIT 1) line
        WHERE o.status = 'queued' AND o.due_at <= p_now AND o.attempts < s.max_attempts
          AND (o.call_by IS NULL OR o.call_by > p_now)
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
