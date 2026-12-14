-- Phase 10d (15 Dec 2026): a campaign's calls only while its business's credit covers them.
--
--   campaigns.reserve_paise   the most one of its calls can cost: the script's longest call plus the
--                             minute's grace before the agent cuts it, at its employee's voice rate
--                             (dashboard/campaigns.py reserve_of; set on Start, on Resume and when its
--                             script is saved). 0: not known (CREDITS off), no check of its own.
--   campaigns.paused_reason   why a paused campaign is paused: 'owner' (Pause) or 'credit' (below).
--
-- claim_due_callbacks (0032) is replaced: with the credit check on (CREDITS=1), a campaign call is
-- placed only while the business's balance is at least its campaign's reserve (and the minimum every
-- call needs), and a running campaign with calls waiting that the balance can't cover is paused for
-- credit, logged in its activity as Callvilo. Resuming is the owner's, once there is credit again.
--
-- Only adds (and a policy letting the functions' owner add activity rows).

ALTER TABLE campaigns
    ADD COLUMN reserve_paise  integer NOT NULL DEFAULT 0 CHECK (reserve_paise >= 0),
    ADD COLUMN paused_reason  text NOT NULL DEFAULT '' CHECK (paused_reason IN ('', 'owner', 'credit'));
UPDATE campaigns SET paused_reason = 'owner' WHERE status = 'paused';

-- The claim (run by the dialer, in no workspace) logs a pause for credit in the campaign's own
-- workspace: the functions' owner may add a row to any workspace's activity, never read or change one.
CREATE POLICY owner_logs ON activity_log FOR INSERT TO callvilo_owner WITH CHECK (true);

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

