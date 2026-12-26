-- The Pipeline, part 4 (26 Dec 2026, the MayInKrish pilot): the AI's follow-up calls, placed by the dialer like
-- callbacks, reminders and campaign calls (dashboard/pipeline_calls.py).
--
--   outbound_calls.purpose 'pipeline'   a call for one of the AI's Pipeline to-dos (pipeline_task_id), its step
--                              (pipeline_step: first_call, short_callback, interest_followup, resume_chase,
--                              batch_reminder, feedback, meeting_reminder, the to-do's kind). Its consent is the
--                              person's last call with us, or the team adding them (consent_said says which).
--   workspaces.pipeline_rules  the rules switched off ({"feedback": false}); a rule not named is on.
--   pipeline_people.meeting_at / brochure_sent_at / resume_asked_at   when the HOD's meeting is, when the brochure
--                              last went on WhatsApp, and when they were asked for their resume: the rules' clocks.
--   pipeline_tasks.ref         what a rule's to-do is for (a batch, a meeting time, a test), so that each rule
--                              calls once for it.
--
--   pipeline_queue_call(ws, task, employee, due, call_by)   the dashboard queues one AI to-do's call, in its own
--                              workspace (ws must be app_workspace()), only for an open AI call to-do of a Pipeline workspace,
--                              to one of its pilot numbers, not on the do-not-call list, not asked to stop, by one of
--                              its employees. Returns the queue row, or NULL (a call already waiting for that number).
--   pipeline_rule_workspaces() the workspaces whose rules are run: the Pipeline on, active.
--
-- claim_due_callbacks (0034) is replaced: a Pipeline call is claimed only while its workspace's Pipeline is on and
-- its number is one of the pilot numbers, and is given up when its call_by has passed (a reminder after the day it
-- was for); everything else is as it was. outbound_answered (0032) also returns the Pipeline step and what the AI
-- needs to know about the person (dropped and made again: its columns change). pipeline_due_messages (0051) also
-- returns the two WhatsApp reminders' to-dos.
--
-- Widens outbound_calls' purpose check; otherwise only adds.

ALTER TABLE workspaces ADD COLUMN pipeline_rules jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(pipeline_rules) = 'object');

ALTER TABLE pipeline_people
    ADD COLUMN meeting_at       timestamptz,
    ADD COLUMN brochure_sent_at timestamptz,
    ADD COLUMN resume_asked_at  timestamptz;

ALTER TABLE pipeline_tasks ADD COLUMN ref text NOT NULL DEFAULT '' CHECK (length(ref) <= 80);
CREATE INDEX pipeline_tasks_rule ON pipeline_tasks (person_id, kind, ref);

ALTER TABLE outbound_calls
    ADD COLUMN pipeline_task_id uuid REFERENCES pipeline_tasks ON DELETE SET NULL,
    ADD COLUMN pipeline_step    text NOT NULL DEFAULT '' CHECK (length(pipeline_step) <= 40);
ALTER TABLE outbound_calls DROP CONSTRAINT outbound_calls_purpose_check;
ALTER TABLE outbound_calls
    ADD CONSTRAINT outbound_calls_purpose_check CHECK (purpose IN ('callback', 'reminder', 'campaign', 'pipeline')),
    ADD CONSTRAINT outbound_calls_pipeline_step CHECK ((purpose = 'pipeline') = (pipeline_step <> ''));
CREATE UNIQUE INDEX outbound_calls_pipeline_task ON outbound_calls (pipeline_task_id) WHERE pipeline_task_id IS NOT NULL;

CREATE FUNCTION pipeline_rule_workspaces()
RETURNS TABLE (workspace_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT w.id FROM workspaces w WHERE w.pipeline AND w.status = 'active' ORDER BY w.created_at
$$;
REVOKE ALL ON FUNCTION pipeline_rule_workspaces() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_rule_workspaces() TO callvilo_dashboard;

CREATE FUNCTION pipeline_queue_call(p_ws uuid, p_task uuid, p_employee uuid, p_due timestamptz,
                                    p_call_by timestamptz)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    t record;
    last record;
    made uuid;
BEGIN
    IF ws IS NULL OR p_ws IS DISTINCT FROM ws THEN
        RAISE EXCEPTION 'pipeline_queue_call needs its own workspace';
    END IF;
    SELECT k.id, k.kind, k.title, p.phone, p.no_contact, p.id AS person_id INTO t
    FROM pipeline_tasks k
    JOIN pipeline_people p ON p.id = k.person_id AND p.workspace_id = k.workspace_id
    JOIN workspaces w ON w.id = k.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE k.id = p_task AND k.workspace_id = ws AND k.status = 'open' AND k.owner = 'ai'
      AND k.kind IN ('first_call', 'short_callback', 'interest_followup', 'resume_chase', 'batch_reminder', 'feedback',
                     'meeting_reminder')
      AND p.phone = ANY (w.pilot_numbers) AND NOT p.no_contact
      AND NOT EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = ws AND d.number = p.phone);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'not a call the Pipeline may queue';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM employees e WHERE e.workspace_id = ws AND e.id = p_employee) THEN
        RAISE EXCEPTION 'not an employee of this workspace';
    END IF;
    SELECT c.id, c.started_at INTO last FROM calls c
    WHERE c.workspace_id = ws AND (c.from_number = t.phone OR c.to_number = t.phone)
    ORDER BY c.started_at DESC LIMIT 1;
    INSERT INTO callout_settings (workspace_id) VALUES (ws) ON CONFLICT DO NOTHING;
    INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, pipeline_step, pipeline_task_id, due_at,
                                call_by, consent_call_id, consent_at, consent_said)
    VALUES (ws, p_employee, t.phone, 'pipeline', t.kind, t.id, coalesce(p_due, now()), p_call_by, last.id,
            coalesce(last.started_at, now()),
            left(CASE WHEN last.id IS NULL THEN 'Added to the Pipeline by the team' ELSE 'Their last call with us' END
                 || ': ' || t.title, 200))
    ON CONFLICT DO NOTHING
    RETURNING id INTO made;
    RETURN made;
END $$;
REVOKE ALL ON FUNCTION pipeline_queue_call(uuid, uuid, uuid, timestamptz, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_queue_call(uuid, uuid, uuid, timestamptz, timestamptz) TO callvilo_dashboard;

DROP FUNCTION pipeline_due_messages(timestamptz, integer);
CREATE FUNCTION pipeline_due_messages(p_now timestamptz, p_limit integer)
RETURNS TABLE (workspace_id uuid, task_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.workspace_id, t.id FROM pipeline_tasks t
    JOIN workspaces w ON w.id = t.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE t.status = 'open' AND t.owner = 'ai'
      AND t.kind IN ('send_brochure', 'ask_resume', 'send_college_brochure', 'wa_batch_reminder', 'wa_meeting_reminder')
      AND coalesce(t.due_at, t.created_at) <= p_now
    ORDER BY coalesce(t.due_at, t.created_at)
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;
REVOKE ALL ON FUNCTION pipeline_due_messages(timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_messages(timestamptz, integer) TO callvilo_dashboard;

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

DROP FUNCTION outbound_answered(uuid, text);
CREATE FUNCTION outbound_answered(p_id uuid, p_call_uuid text)
RETURNS TABLE (workspace_id uuid, employee_id uuid, to_number text, from_number text, purpose text,
               consent_at timestamptz, consent_said text, name text, summary text, language text,
               appointment_at timestamptz, campaign_kind text, campaign_script jsonb, contact_related_on date,
               contact_fields jsonb, pipeline_step text, pipeline_person jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH answered AS (
        UPDATE outbound_calls o SET answered_at = now(),
               provider_call_id = CASE WHEN o.provider_call_id = '' THEN left(coalesce(p_call_uuid, ''), 100)
                                       ELSE o.provider_call_id END
        WHERE o.id = p_id AND o.status = 'calling' AND o.answered_at IS NULL
        RETURNING o.*)
    SELECT a.workspace_id, a.employee_id, a.to_number, a.from_number, a.purpose, a.consent_at, a.consent_said,
           coalesce(k.name, l.fields->>'name', nullif(p.name, ''), ''),
           CASE WHEN a.purpose = 'pipeline' THEN coalesce(p.summary, '') ELSE coalesce(c.summary, '') END,
           coalesce(c.language, ''), a.appointment_at,
           g.kind, g.script, k.related_on, k.fields, a.pipeline_step,
           CASE WHEN p.id IS NULL THEN NULL ELSE jsonb_build_object(
               'kind', p.kind, 'segment', p.segment, 'college', p.college, 'branch', p.branch,
               'interest', p.interest, 'meeting_at', p.meeting_at, 'course', b.course, 'starts_on', b.starts_on,
               'timing', b.timing, 'mode', b.mode) END
    FROM answered a
    LEFT JOIN leads l ON l.id = a.lead_id
    LEFT JOIN calls c ON c.id = a.consent_call_id
    LEFT JOIN campaigns g ON g.id = a.campaign_id
    LEFT JOIN campaign_contacts k ON k.id = a.contact_id
    LEFT JOIN pipeline_tasks t ON t.id = a.pipeline_task_id
    LEFT JOIN pipeline_people p ON p.id = t.person_id
    LEFT JOIN pipeline_batches b ON b.id = p.batch_id
$$;
REVOKE ALL ON FUNCTION outbound_answered(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbound_answered(uuid, text) TO callvilo_agent;
