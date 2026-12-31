-- Dialer claim, S3a-2 (31 Dec 2026): claim_due_callbacks is made faster, and does the same. Migration 0088 made every claim ask
-- pipeline_call_hold about EVERY queued Pipeline call, twice (once in the cancelling UPDATE, once in the candidate query's WHERE), 3,600 calls
-- for a 1,800-call queue, and the claim went from about 36 ms to about 92 ms (same laptop, same data, alternating runs). The function is a
-- four-table join in plpgsql; the claim only needs its answer for the rows it reaches. Two changes, nothing else:
--
--   1  The cancelling UPDATE (a queued Pipeline call whose to-do is closed, whose person asked not to be contacted, or whose run is stopped)
--      first filters, by plain joins, to the rows that have NO all-clear to-do (open, the AI's, person not no_contact, run not stopped). That
--      is exactly the negation of the first three branches of pipeline_call_hold (gone, no_contact, stopped), so every row the function can
--      flag is still passed to it, and the function still decides, and words the result (a person who asked not to be contacted AND a
--      stopped run is still "closed", not "Stopped"). Rows that are all clear no longer call it. The order is forced with a CASE: as two
--      ANDed conditions Postgres ran the function first, on every row (measured: 1,240 calls for 1,200 queued calls), and saved nothing.
--   2  The candidate query no longer calls the function for every row in its WHERE. The loop calls it, for a Pipeline row, after the
--      one-call-per-business skip and before locking the to-do, and skips a held row. Held rows (paused, switched off) are skipped as they
--      were filtered before; a row is claimed under exactly the same conditions as before. The function is asked only for rows the loop
--      reaches (about one per business instead of one per queued call).
--
-- NOT changed, by construction: the signature, the grants (CREATE OR REPLACE keeps them), SECURITY DEFINER and the search_path; the
-- control lock taken first; the 3-day, 7-day and call_by give-ups (the 3-day one still asks the function, as before, for the rare rows past
-- 3 days); the stuck-call sweep; campaign credit, opt-out and finish handling; the candidate query's other conditions, ordering,
-- FOR UPDATE OF o SKIP LOCKED; the to-do FOR SHARE SKIP LOCKED; the marking of the claim; and pipeline_call_hold, pipeline_message_hold,
-- outbound_release_held, queue_retry_or_give_up and pipeline_due_messages, which are not touched. The final hold check before a call is
-- placed (outbound_release_held) and the release of the lock before the request to Vobiz are unchanged.
-- One difference a claim can see: rows skipped as held are now locked (FOR UPDATE ... SKIP LOCKED) until the claim commits, where before
-- they were filtered out unlocked. A writer of such a row waits at most one claim (~tens of ms); Pause, Stop and the rule switches already
-- wait for the same control lock. The claim never waits on a locked row (SKIP LOCKED).
-- Differential tests (test_dialer_claim.py) run this function and the 0088 one side by side on identical states and compare every row.
-- Additive: replaces one function, changes no table, column, index or grant. Hand-run rollback: docs/DIALER_CLAIM_ROLLBACK.sql
-- (puts the 0088 function back, word for word).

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
    -- (0091) Only a row with NO all-clear to-do (open, the AI's, its person reachable, its run not stopped) can be held as gone, no_contact or
    -- stopped, which is exactly what the first three branches of pipeline_call_hold say; the other rows skip the function. (A CASE, not two
    -- ANDed conditions: Postgres orders conditions by estimated cost and would run the function first, for every row, which is what this avoids.)
    UPDATE outbound_calls o SET status = 'cancelled', closed_at = p_now,
           result = CASE pipeline_call_hold(o.workspace_id, o.pipeline_task_id) WHEN 'stopped' THEN 'Stopped'
                    ELSE 'The to-do was closed' END
    WHERE o.status = 'queued' AND o.purpose = 'pipeline'
      AND CASE WHEN NOT EXISTS (SELECT 1 FROM pipeline_tasks k
                                JOIN pipeline_people pp ON pp.id = k.person_id AND pp.workspace_id = k.workspace_id
                                LEFT JOIN pipeline_runs rr ON rr.id = k.run_id AND rr.workspace_id = k.workspace_id
                                WHERE k.id = o.pipeline_task_id AND k.workspace_id = o.workspace_id
                                  AND k.status = 'open' AND k.owner = 'ai' AND NOT pp.no_contact AND coalesce(rr.state, '') <> 'stopped')
               THEN pipeline_call_hold(o.workspace_id, o.pipeline_task_id) IN ('gone', 'no_contact', 'stopped')
               ELSE false END;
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
        IF c.purpose = 'pipeline' THEN
            -- (0091) Held (paused, switched off, ...) is decided here, for the rows actually reached, not for every queued row in the query.
            CONTINUE WHEN pipeline_call_hold(c.workspace_id, c.pipeline_task_id) <> '';
            -- The to-do as it is now, held until this claim commits: one being closed is passed over.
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
