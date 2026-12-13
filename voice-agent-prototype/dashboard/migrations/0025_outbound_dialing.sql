-- Phase 9c: placing the queued callbacks (OUTBOUND in the dashboard: off, mock or live).
--
-- A queued call (migrations/0024) goes:  queued -> calling -> done | queued again | gave_up
--
--   claim_due_callbacks(...)   the dialer's look, every half minute: first gives up calls not reached
--                              within 3 days of being due and frees tries that never finished; then
--                              claims the calls due now, inside their business's hours and days, after
--                              the gap since the last try, with tries left, not on the do-not-call list,
--                              from a live employee with an active number whose rent is paid, with
--                              enough credit (when checked), one call at a time per business and at
--                              most p_max_live at once in all. Claimed calls are 'calling', their try
--                              counted. Returns them, with the number to call from.
--   outbound_placed(id, uuid)  Vobiz took the call: its request id, to find it again.
--   outbound_not_placed(...)   Vobiz did not take it: back in the queue (the try not counted, the next in 5 minutes) or given up.
--   outbound_answered(id, uuid)  the agent, when Vobiz says the call was answered: marks it, and returns
--                              what the AI needs to know (who, when and why they asked, their name).
--   outbound_finished(...)     the agent, with the call's record: done if the person spoke, else a try
--                              used ("answered, but nobody spoke": a voicemail, a silent line).
--   outbound_hangup(id)        the dashboard, when Vobiz says the call ended: if it was never answered,
--                              a try used ("no answer"), queued again or given up after the last.
--
-- queue_callback (0024) is replaced to add one rule: at most 3 callbacks to one number in 7 days, so a
-- caller who keeps saying "call me later" is not called forever.
--
-- The dashboard calls only the functions; the agent only outbound_answered and outbound_finished.
-- Only adds (and replaces queue_callback's body).

ALTER TABLE outbound_calls
    ADD COLUMN from_number       text NOT NULL DEFAULT '',
    ADD COLUMN provider_call_id  text NOT NULL DEFAULT '' CHECK (length(provider_call_id) <= 100),
    ADD COLUMN answered_at       timestamptz,
    ADD COLUMN result_call_id    uuid REFERENCES calls ON DELETE SET NULL;

CREATE FUNCTION queue_retry_or_give_up(p_id uuid, p_why text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    tries smallint;
    allowed smallint;
BEGIN
    SELECT o.attempts, coalesce(s.max_attempts, 3) INTO tries, allowed
    FROM outbound_calls o LEFT JOIN callout_settings s ON s.workspace_id = o.workspace_id
    WHERE o.id = p_id AND o.status = 'calling';
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF tries >= allowed THEN
        UPDATE outbound_calls SET status = 'gave_up', closed_at = now(),
               result = left(p_why || ' after ' || tries || CASE WHEN tries = 1 THEN ' try' ELSE ' tries' END, 200)
        WHERE id = p_id;
        RETURN 'gave_up';
    END IF;
    UPDATE outbound_calls SET status = 'queued', result = left(p_why, 200) WHERE id = p_id;
    RETURN 'queued';
END $$;
REVOKE ALL ON FUNCTION queue_retry_or_give_up(uuid, text) FROM PUBLIC;

CREATE FUNCTION claim_due_callbacks(p_now timestamptz, p_max_live integer, p_min_balance bigint,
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
        JOIN callout_settings s ON s.workspace_id = o.workspace_id AND s.callbacks_on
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

CREATE FUNCTION outbound_placed(p_id uuid, p_request_uuid text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ WITH done AS (UPDATE outbound_calls SET provider_call_id = left(coalesce(p_request_uuid, ''), 100)
                    WHERE id = p_id AND status = 'calling' RETURNING 1)
      SELECT EXISTS (SELECT 1 FROM done) $$;

CREATE FUNCTION outbound_not_placed(p_id uuid, p_why text, p_retry boolean)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF p_retry THEN  -- not the person's doing: the try does not count, and the next comes in 5 minutes
        UPDATE outbound_calls o SET status = 'queued', attempts = greatest(o.attempts - 1, 0), result = left(p_why, 200),
               last_try_at = now() + interval '5 minutes'
                             - make_interval(mins => coalesce((SELECT s.retry_gap_min FROM callout_settings s
                                                               WHERE s.workspace_id = o.workspace_id), 0))
        WHERE o.id = p_id AND o.status = 'calling';
        RETURN CASE WHEN FOUND THEN 'queued' END;
    END IF;
    UPDATE outbound_calls SET status = 'gave_up', closed_at = now(), result = left(p_why, 200)
    WHERE id = p_id AND status = 'calling';
    RETURN CASE WHEN FOUND THEN 'gave_up' END;
END $$;

CREATE FUNCTION outbound_hangup(p_id uuid)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM outbound_calls WHERE id = p_id AND status = 'calling' AND answered_at IS NULL) THEN
        RETURN NULL;  -- answered: the agent's record closes it; or already closed
    END IF;
    RETURN queue_retry_or_give_up(p_id, 'No answer');
END $$;

CREATE FUNCTION outbound_answered(p_id uuid, p_call_uuid text)
RETURNS TABLE (workspace_id uuid, employee_id uuid, to_number text, from_number text, purpose text,
               consent_at timestamptz, consent_said text, name text, summary text, language text)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH answered AS (
        UPDATE outbound_calls o SET answered_at = now(),
               provider_call_id = CASE WHEN o.provider_call_id = '' THEN left(coalesce(p_call_uuid, ''), 100)
                                       ELSE o.provider_call_id END
        WHERE o.id = p_id AND o.status = 'calling' AND o.answered_at IS NULL
        RETURNING o.*)
    SELECT a.workspace_id, a.employee_id, a.to_number, a.from_number, a.purpose, a.consent_at, a.consent_said,
           coalesce(l.fields->>'name', ''), coalesce(c.summary, ''), coalesce(c.language, '')
    FROM answered a
    LEFT JOIN leads l ON l.id = a.lead_id
    LEFT JOIN calls c ON c.id = a.consent_call_id
$$;

CREATE FUNCTION outbound_finished(p_id uuid, p_call_id uuid, p_reached boolean, p_note text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    called_back uuid;
BEGIN
    IF p_reached THEN
        UPDATE outbound_calls SET status = 'done', closed_at = now(), result_call_id = p_call_id,
               result = left(coalesce(nullif(p_note, ''), 'Talked to them'), 200)
        WHERE id = p_id AND status = 'calling' RETURNING lead_id INTO called_back;
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        -- The lead they asked on is dealt with: the AI called them back (the call has its own lead).
        UPDATE leads SET done = true, done_at = now() WHERE id = called_back AND NOT done;
        RETURN 'done';
    END IF;
    UPDATE outbound_calls SET result_call_id = p_call_id WHERE id = p_id AND status = 'calling';
    RETURN queue_retry_or_give_up(p_id, 'Answered, but nobody spoke');
END $$;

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
    -- At most 3 callbacks to one number in 7 days (Phase 9c).
    IF (SELECT count(*) FROM outbound_calls o WHERE o.workspace_id = NEW.workspace_id
          AND o.to_number = NEW.caller_number AND o.created_at > now() - interval '7 days') >= 3 THEN
        RETURN NULL;
    END IF;
    INSERT INTO outbound_calls (workspace_id, lead_id, employee_id, to_number, purpose, due_at,
                                consent_call_id, consent_at, consent_said)
    VALUES (NEW.workspace_id, NEW.id, NEW.employee_id, NEW.caller_number, 'callback',
            coalesce(NEW.callback_at, now()), NEW.call_id, coalesce(started, now()), said)
    ON CONFLICT DO NOTHING;  -- one already being called: that call is the callback
    RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION claim_due_callbacks(timestamptz, integer, bigint, boolean), outbound_placed(uuid, text),
    outbound_not_placed(uuid, text, boolean), outbound_hangup(uuid), outbound_answered(uuid, text),
    outbound_finished(uuid, uuid, boolean, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_due_callbacks(timestamptz, integer, bigint, boolean), outbound_placed(uuid, text),
    outbound_not_placed(uuid, text, boolean), outbound_hangup(uuid) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION outbound_answered(uuid, text), outbound_finished(uuid, uuid, boolean, text) TO callvilo_agent;
