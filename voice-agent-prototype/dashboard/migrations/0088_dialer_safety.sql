-- Dialer safety (31 Dec 2026): a queued Pipeline call, or a waiting Pipeline WhatsApp, is checked against what it came
-- from before it goes out. Until now the dialer looked only at the queue row, so a rule switched off, a to-do ticked
-- off, or a run paused or stopped while the call was ringing still led to a call.
--
--   pipeline_call_hold(ws, task)     why a Pipeline call may not be placed now ('' = it may):
--                                    'gone' (the to-do is closed or deleted), 'no_contact', 'stopped' (its run),
--                                    'paused' (its run), 'rule_off'
--   pipeline_message_hold(ws, task)  the same for a WhatsApp to-do ('', 'stopped', 'paused', 'rule_off')
--   pipeline_control_lock()          one transaction-level lock shared by the claim and by Pause, Stop, Resume and the
--                                    rule switches: a change that has committed is seen by every later claim, and two
--                                    claims never run at once (one business, one call)
--   outbound_release_held(id)        asked by the dialer just before it places a claimed call: held meanwhile, the
--                                    claim is undone (the try does not count)
--   pipeline_tasks.from_run_id       the calling run whose call opened this WhatsApp to-do
--
-- claim_due_callbacks (0052), queue_retry_or_give_up (0036) and pipeline_due_messages (0059) are replaced. Campaign,
-- callback and reminder rows are claimed and retried exactly as before. Only adds a column and replaces functions;
-- docs/DIALER_SAFETY_ROLLBACK.sql puts the old functions back.

ALTER TABLE pipeline_tasks ADD COLUMN from_run_id uuid REFERENCES pipeline_runs ON DELETE SET NULL;

-- WhatsApps waiting now that a run's first call led to.
UPDATE pipeline_tasks w SET from_run_id = f.run_id
  FROM pipeline_tasks f JOIN pipeline_runs r ON r.id = f.run_id
 WHERE w.status = 'open' AND w.owner = 'ai'
   AND w.kind IN ('send_brochure', 'ask_resume', 'send_college_brochure', 'send_course', 'send_timings', 'send_course_list')
   AND f.workspace_id = w.workspace_id AND f.person_id = w.person_id AND f.kind = 'first_call'
   AND r.workspace_id = w.workspace_id AND r.state IN ('running', 'paused') AND w.created_at >= r.started_at;

CREATE FUNCTION pipeline_control_lock() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT pg_advisory_xact_lock(7316101) $$;

CREATE FUNCTION pipeline_call_hold(p_ws uuid, p_task uuid) RETURNS text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    t record;
BEGIN
    SELECT k.kind, k.status, k.owner, p.no_contact, r.state AS run_state, w.pipeline_rules AS rules INTO t
    FROM pipeline_tasks k
    JOIN pipeline_people p ON p.id = k.person_id AND p.workspace_id = k.workspace_id
    JOIN workspaces w ON w.id = k.workspace_id
    LEFT JOIN pipeline_runs r ON r.id = k.run_id AND r.workspace_id = k.workspace_id
    WHERE k.id = p_task AND k.workspace_id = p_ws;
    IF NOT FOUND OR t.status <> 'open' OR t.owner <> 'ai' THEN
        RETURN 'gone';
    ELSIF t.no_contact THEN
        RETURN 'no_contact';
    ELSIF t.run_state = 'stopped' THEN
        RETURN 'stopped';
    ELSIF t.run_state = 'paused' THEN
        RETURN 'paused';
    ELSIF t.rules ->> t.kind = 'false' THEN
        RETURN 'rule_off';
    END IF;
    RETURN '';
END $$;

CREATE FUNCTION pipeline_message_hold(p_ws uuid, p_task uuid) RETURNS text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    t record;
BEGIN
    IF app_workspace() IS NOT NULL AND p_ws IS DISTINCT FROM app_workspace() THEN
        RAISE EXCEPTION 'pipeline_message_hold needs its own workspace';
    END IF;
    SELECT k.kind, r.state AS run_state, w.pipeline_rules AS rules INTO t
    FROM pipeline_tasks k
    JOIN workspaces w ON w.id = k.workspace_id
    LEFT JOIN pipeline_runs r ON r.id = k.from_run_id AND r.workspace_id = k.workspace_id
    WHERE k.id = p_task AND k.workspace_id = p_ws;
    IF NOT FOUND THEN
        RETURN '';
    ELSIF t.run_state = 'stopped' THEN
        RETURN 'stopped';
    ELSIF t.run_state = 'paused' THEN
        RETURN 'paused';
    ELSIF t.rules ->> (CASE t.kind WHEN 'ask_resume' THEN 'resume_chase'
                                   WHEN 'wa_batch_reminder' THEN 'batch_reminder'
                                   WHEN 'wa_meeting_reminder' THEN 'meeting_reminder' END) = 'false' THEN
        RETURN 'rule_off';
    END IF;
    RETURN '';
END $$;

-- A call that did not reach them: tried again, unless what it came from has ended.
CREATE OR REPLACE FUNCTION queue_retry_or_give_up(p_id uuid, p_why text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    tries smallint;
    allowed smallint;
    test boolean;
    why_purpose text;
    ws uuid;
    task uuid;
    hold text := '';
BEGIN
    SELECT o.attempts, coalesce(s.max_attempts, 3), o.consent_said LIKE 'Test call%', o.purpose, o.workspace_id,
           o.pipeline_task_id INTO tries, allowed, test, why_purpose, ws, task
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
    IF why_purpose = 'pipeline' THEN
        hold := pipeline_call_hold(ws, task);
    END IF;
    IF hold IN ('gone', 'no_contact', 'stopped') THEN
        UPDATE outbound_calls SET status = 'cancelled', closed_at = now(),
               result = CASE hold WHEN 'stopped' THEN 'Stopped'
                                  WHEN 'no_contact' THEN 'They asked not to be contacted'
                                  ELSE 'The to-do was closed' END
        WHERE id = p_id;
        RETURN 'cancelled';
    END IF;
    UPDATE outbound_calls SET status = 'queued', result = left(p_why, 200),
           -- a paused run's calls wait far ahead, as Pause leaves the ones already queued (dashboard/pipeline_live.py)
           due_at = CASE WHEN hold = 'paused' THEN now() + interval '36500 days' ELSE due_at END
    WHERE id = p_id;
    RETURN 'queued';
END $$;
REVOKE ALL ON FUNCTION queue_retry_or_give_up(uuid, text) FROM PUBLIC;

CREATE FUNCTION outbound_release_held(p_id uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    c record;
    hold text;
BEGIN
    PERFORM pipeline_control_lock();
    SELECT o.workspace_id, o.pipeline_task_id INTO c FROM outbound_calls o
    WHERE o.id = p_id AND o.status = 'calling' AND o.purpose = 'pipeline' AND o.answered_at IS NULL
      AND o.provider_call_id = '';
    IF NOT FOUND THEN
        RETURN '';
    END IF;
    hold := pipeline_call_hold(c.workspace_id, c.pipeline_task_id);
    IF hold = '' THEN
        RETURN '';
    END IF;
    UPDATE outbound_calls o SET
           status = CASE WHEN hold IN ('gone', 'no_contact', 'stopped') THEN 'cancelled' ELSE 'queued' END,
           closed_at = CASE WHEN hold IN ('gone', 'no_contact', 'stopped') THEN now() END,
           attempts = greatest(o.attempts - 1, 0),
           last_try_at = CASE WHEN o.attempts <= 1 THEN NULL ELSE o.last_try_at END,
           due_at = CASE WHEN hold = 'paused' THEN now() + interval '36500 days' ELSE o.due_at END,
           result = CASE WHEN hold = 'stopped' THEN 'Stopped' WHEN hold IN ('gone', 'no_contact') THEN 'The to-do was closed'
                         ELSE o.result END
    WHERE o.id = p_id;
    RETURN hold;
END $$;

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

-- A held message is not due (and does not fill the queue); a stopped run's is handed over, to be cancelled.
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
      AND pipeline_message_hold(t.workspace_id, t.id) IN ('', 'stopped')
    ORDER BY coalesce(t.due_at, t.created_at)
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;
REVOKE ALL ON FUNCTION pipeline_due_messages(timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_messages(timestamptz, integer) TO callvilo_dashboard;

REVOKE ALL ON FUNCTION pipeline_control_lock(), pipeline_call_hold(uuid, uuid), pipeline_message_hold(uuid, uuid),
    outbound_release_held(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_control_lock(), pipeline_message_hold(uuid, uuid), outbound_release_held(uuid)
    TO callvilo_dashboard;
