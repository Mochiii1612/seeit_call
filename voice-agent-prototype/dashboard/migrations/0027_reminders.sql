-- Phase 9d: a reminder call the day before a booked visit (purpose 'reminder' in outbound_calls).
--
--   callout_settings.reminders_on / reminders_since   the business's own switch, apart from callbacks:
--                              only bookings made after it was turned on get a reminder.
--   outbound_calls.appointment_at   the visit a reminder is for (NULL for a callback).
--
--   queue_reminders(p_now)     the dialer's, every half minute before it claims: first gives up the
--                              reminders not made before the visit's day came; then queues one for each
--                              booking whose visit is tomorrow (the business's time zone), made at least a
--                              day ahead, the number's latest lead (a later call may have changed it), not
--                              marked done, not on the do-not-call list. Returns how many it queued.
--
-- claim_due_callbacks, outbound_answered and outbound_finished (0025) are replaced:
--   - a reminder is claimed when reminders are on, a callback when callbacks are on;
--   - outbound_answered also returns appointment_at (dropped and made again: its columns change);
--   - a reminder that reached them leaves the booking open (the visit is still to come); a callback
--     marks the lead it was asked on done, as before.
--
-- queue_callback's 3-in-7-days cap now counts callbacks only.
--
-- Widens outbound_calls' purpose check; otherwise only adds.

ALTER TABLE callout_settings
    ADD COLUMN reminders_on     boolean NOT NULL DEFAULT false,
    ADD COLUMN reminders_since  timestamptz,
    ADD CONSTRAINT callout_settings_reminders_since CHECK (reminders_on = (reminders_since IS NOT NULL));

ALTER TABLE outbound_calls ADD COLUMN appointment_at timestamptz;
ALTER TABLE outbound_calls DROP CONSTRAINT outbound_calls_purpose_check;
ALTER TABLE outbound_calls
    ADD CONSTRAINT outbound_calls_purpose_check CHECK (purpose IN ('callback', 'reminder')),
    ADD CONSTRAINT outbound_calls_reminder_has_visit CHECK ((purpose = 'reminder') = (appointment_at IS NOT NULL));

CREATE FUNCTION queue_reminders(p_now timestamptz)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    added integer;
BEGIN
    IF p_now IS NULL THEN
        RAISE EXCEPTION 'queue_reminders needs a time';
    END IF;
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now,
           result = 'Not reached before the day of the visit'
    FROM workspaces w
    WHERE w.id = o.workspace_id AND o.purpose = 'reminder' AND o.status = 'queued'
      AND (o.appointment_at AT TIME ZONE w.timezone)::date <= (p_now AT TIME ZONE w.timezone)::date;

    INSERT INTO outbound_calls (workspace_id, lead_id, employee_id, to_number, purpose, due_at, appointment_at,
                                consent_call_id, consent_at, consent_said)
    SELECT b.workspace_id, b.id, b.employee_id, b.caller_number, 'reminder', p_now, b.callback_at,
           b.call_id, coalesce(c.started_at, b.created_at), left(coalesce(b.fields->>'callback_time', ''), 200)
    FROM (SELECT DISTINCT ON (l.workspace_id, l.caller_number) l.*
          FROM leads l
          JOIN callout_settings s ON s.workspace_id = l.workspace_id AND s.reminders_on
          WHERE l.created_at > p_now - interval '15 days'
          ORDER BY l.workspace_id, l.caller_number, l.created_at DESC) b
    JOIN callout_settings s ON s.workspace_id = b.workspace_id
    JOIN workspaces w ON w.id = b.workspace_id AND w.status = 'active'
    LEFT JOIN calls c ON c.id = b.call_id
    WHERE b.outcome = 'booked' AND NOT b.done AND b.call_id IS NOT NULL AND b.callback_at IS NOT NULL
      AND b.caller_number ~ '^\+[1-9][0-9]{7,14}$'
      AND b.created_at >= s.reminders_since
      AND b.callback_at - b.created_at >= interval '1 day'
      AND (b.callback_at AT TIME ZONE w.timezone)::date = (p_now AT TIME ZONE w.timezone)::date + 1
      AND NOT EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = b.workspace_id AND d.number = b.caller_number)
    ON CONFLICT DO NOTHING;  -- one reminder per booking, one waiting per number
    GET DIAGNOSTICS added = ROW_COUNT;
    RETURN added;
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
    UPDATE outbound_calls o SET status = 'gave_up', closed_at = p_now,
           result = 'Not reached within 3 days of the time they asked for'
    WHERE o.status = 'queued' AND o.due_at < p_now - interval '3 days';
    -- A try whose end never came (no hang-up callback, no record): 20 minutes is twice the longest call.
    PERFORM queue_retry_or_give_up(o.id, 'The last try did not finish')
    FROM outbound_calls o WHERE o.status = 'calling' AND o.last_try_at < p_now - interval '20 minutes';

    slots := p_max_live - (SELECT count(*) FROM outbound_calls o WHERE o.status = 'calling');
    IF slots <= 0 THEN
        RETURN;
    END IF;
    FOR c IN
        SELECT o.id, o.workspace_id, line.e164
        FROM outbound_calls o
        JOIN callout_settings s ON s.workspace_id = o.workspace_id
                               AND CASE o.purpose WHEN 'reminder' THEN s.reminders_on ELSE s.callbacks_on END
        JOIN workspaces w ON w.id = o.workspace_id AND w.status = 'active'
        JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id AND e.status = 'live'
        CROSS JOIN LATERAL (SELECT p.e164 FROM phone_numbers p
                            WHERE p.workspace_id = o.workspace_id AND p.employee_id = o.employee_id
                              AND p.status = 'active' AND p.rent_stopped_at IS NULL
                            ORDER BY p.created_at LIMIT 1) line
        WHERE o.status = 'queued' AND o.due_at <= p_now AND o.attempts < s.max_attempts
          AND (o.last_try_at IS NULL OR o.last_try_at + make_interval(mins => s.retry_gap_min) <= p_now)
          AND extract(isodow FROM p_now AT TIME ZONE w.timezone)::smallint = ANY (s.days)
          AND (p_now AT TIME ZONE w.timezone)::time BETWEEN s.from_time AND s.to_time
          AND NOT EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = o.workspace_id AND d.number = o.to_number)
          AND NOT EXISTS (SELECT 1 FROM outbound_calls b WHERE b.workspace_id = o.workspace_id AND b.status = 'calling')
          AND (NOT p_check_balance OR (SELECT coalesce(sum(l.amount_paise), 0) FROM credit_ledger l
                                       WHERE l.workspace_id = o.workspace_id) >= p_min_balance)
        ORDER BY o.due_at, o.created_at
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
               appointment_at timestamptz)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH answered AS (
        UPDATE outbound_calls o SET answered_at = now(),
               provider_call_id = CASE WHEN o.provider_call_id = '' THEN left(coalesce(p_call_uuid, ''), 100)
                                       ELSE o.provider_call_id END
        WHERE o.id = p_id AND o.status = 'calling' AND o.answered_at IS NULL
        RETURNING o.*)
    SELECT a.workspace_id, a.employee_id, a.to_number, a.from_number, a.purpose, a.consent_at, a.consent_said,
           coalesce(l.fields->>'name', ''), coalesce(c.summary, ''), coalesce(c.language, ''), a.appointment_at
    FROM answered a
    LEFT JOIN leads l ON l.id = a.lead_id
    LEFT JOIN calls c ON c.id = a.consent_call_id
$$;

CREATE OR REPLACE FUNCTION outbound_finished(p_id uuid, p_call_id uuid, p_reached boolean, p_note text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    called_back uuid;
    why text;
BEGIN
    IF p_reached THEN
        UPDATE outbound_calls SET status = 'done', closed_at = now(), result_call_id = p_call_id,
               result = left(coalesce(nullif(p_note, ''), 'Talked to them'), 200)
        WHERE id = p_id AND status = 'calling' RETURNING lead_id, purpose INTO called_back, why;
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        -- A callback deals with the lead they asked on (the call has its own lead). A reminder does
        -- not: the visit is still to come.
        IF why = 'callback' THEN
            UPDATE leads SET done = true, done_at = now() WHERE id = called_back AND NOT done;
        END IF;
        RETURN 'done';
    END IF;
    UPDATE outbound_calls SET result_call_id = p_call_id WHERE id = p_id AND status = 'calling';
    RETURN queue_retry_or_give_up(p_id, 'Answered, but nobody spoke');
END $$;

-- The 3-in-7-days cap (0025) counts callbacks only, not reminders.
CREATE OR REPLACE FUNCTION queue_callback()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    started timestamptz;
    said text := left(coalesce(NEW.fields->>'callback_time', ''), 200);
BEGIN
    IF NEW.outcome <> 'call_back' OR NEW.call_id IS NULL OR NEW.done
       OR NEW.caller_number !~ '^\+[1-9][0-9]{7,14}$' THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM callout_settings s WHERE s.workspace_id = NEW.workspace_id AND s.callbacks_on) THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = NEW.workspace_id AND d.number = NEW.caller_number) THEN
        RETURN NULL;
    END IF;
    SELECT c.started_at INTO started FROM calls c WHERE c.id = NEW.call_id;
    UPDATE outbound_calls SET lead_id = NEW.id, employee_id = NEW.employee_id,
           due_at = coalesce(NEW.callback_at, now()), consent_call_id = NEW.call_id,
           consent_at = coalesce(started, now()), consent_said = said
    WHERE workspace_id = NEW.workspace_id AND to_number = NEW.caller_number AND purpose = 'callback'
      AND status = 'queued';
    IF FOUND THEN
        RETURN NULL;
    END IF;
    -- At most 3 callbacks to one number in 7 days (Phase 9c); reminders (9d) don't count.
    IF (SELECT count(*) FROM outbound_calls o WHERE o.workspace_id = NEW.workspace_id
          AND o.to_number = NEW.caller_number AND o.purpose = 'callback'
          AND o.created_at > now() - interval '7 days') >= 3 THEN
        RETURN NULL;
    END IF;
    INSERT INTO outbound_calls (workspace_id, lead_id, employee_id, to_number, purpose, due_at,
                                consent_call_id, consent_at, consent_said)
    VALUES (NEW.workspace_id, NEW.id, NEW.employee_id, NEW.caller_number, 'callback',
            coalesce(NEW.callback_at, now()), NEW.call_id, coalesce(started, now()), said)
    ON CONFLICT DO NOTHING;  -- one already being called: that call is the callback
    RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION queue_reminders(timestamptz), outbound_answered(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION queue_reminders(timestamptz) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION outbound_answered(uuid, text) TO callvilo_agent;
