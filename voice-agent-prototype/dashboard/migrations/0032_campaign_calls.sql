-- Phase 10c (15 Dec 2026): a campaign's calls, placed by the dialer like callbacks and reminders.
--
--   outbound_calls.campaign_id / contact_id   a campaign call (purpose 'campaign'): which campaign,
--                              and which line of its list. Its consent is the owner's word about the
--                              list (campaigns.declared_at, consent_said names the list's source).
--   outbound_calls.call_by     the last moment the call may be made from the business's ordinary
--                              number: an enquiry's 7 days (TRAI: a transaction's consent lasts 7
--                              days). NULL: no such limit (customers, people who opted in).
--   campaigns.started_at / started_by / finished_at
--
--   start_campaign(ws, id, user, rows)   the dashboard's Start: queues one call per row given (each a
--                              contact of this campaign that may be called from the ordinary number,
--                              with its call_by; dashboard/campaigns.py decides which), for a draft
--                              campaign of the caller's own workspace with an employee, and marks it
--                              running. A number already waiting in another campaign is not queued
--                              twice. Returns how many were queued.
--
-- claim_due_callbacks (0027) is replaced:
--   - a campaign call is claimed only while its campaign is running (pausing it holds its calls);
--   - callbacks and reminders go before campaign calls, whatever their times;
--   - a campaign call is never given up for being 3 days past due (a long list takes days), but is
--     given up when its call_by has passed, and cancelled when its campaign was stopped or deleted;
--   - a running campaign with nothing left waiting or being called is marked finished.
-- outbound_answered (0027) also returns the campaign's kind and script and the contact's row
-- (dropped and made again: its columns change).
--
-- Widens outbound_calls' purpose check; otherwise only adds.

ALTER TABLE outbound_calls
    ADD COLUMN campaign_id  uuid,
    ADD COLUMN contact_id   uuid REFERENCES campaign_contacts ON DELETE SET NULL,
    ADD COLUMN call_by      timestamptz,
    ADD CONSTRAINT outbound_calls_campaign FOREIGN KEY (workspace_id, campaign_id)
        REFERENCES campaigns (workspace_id, id) ON DELETE SET NULL (campaign_id);
ALTER TABLE outbound_calls DROP CONSTRAINT outbound_calls_purpose_check;
ALTER TABLE outbound_calls
    ADD CONSTRAINT outbound_calls_purpose_check CHECK (purpose IN ('callback', 'reminder', 'campaign'));
CREATE INDEX outbound_calls_campaign ON outbound_calls (campaign_id) WHERE campaign_id IS NOT NULL;

ALTER TABLE campaigns
    ADD COLUMN started_at   timestamptz,
    ADD COLUMN started_by   uuid REFERENCES users ON DELETE SET NULL,
    ADD COLUMN finished_at  timestamptz;

CREATE FUNCTION start_campaign(p_ws uuid, p_id uuid, p_user uuid, p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    g record;
    queued integer;
BEGIN
    IF p_ws IS DISTINCT FROM app_workspace() THEN
        RAISE EXCEPTION 'not this workspace';
    END IF;
    SELECT * INTO g FROM campaigns c WHERE c.id = p_id AND c.workspace_id = p_ws FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such campaign in this workspace';
    END IF;
    IF g.status <> 'draft' OR g.employee_id IS NULL THEN
        RAISE EXCEPTION 'only a draft campaign with an employee can start';
    END IF;
    INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, due_at, consent_at, consent_said,
                                campaign_id, contact_id, call_by)
    SELECT g.workspace_id, g.employee_id, k.number, 'campaign', now(), g.declared_at,
           left('Campaign list: ' || CASE g.list_source WHEN 'enquiries' THEN 'people who enquired'
                                                        WHEN 'customers' THEN 'current customers'
                                                        WHEN 'opted_in' THEN 'people who agreed to calls'
                                                        ELSE 'another list' END, 200),
           g.id, k.id, (r->>'call_by')::timestamptz
    FROM jsonb_array_elements(coalesce(p_rows, '[]'::jsonb)) r
    JOIN campaign_contacts k ON k.id = (r->>'contact_id')::uuid AND k.campaign_id = g.id AND k.skipped = ''
    WHERE NOT EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = g.workspace_id AND d.number = k.number)
    ORDER BY k.row_n
    ON CONFLICT DO NOTHING;  -- the same number already waiting (another campaign): called once
    GET DIAGNOSTICS queued = ROW_COUNT;
    UPDATE campaigns SET status = 'running', started_at = now(), started_by = p_user WHERE id = g.id;
    RETURN queued;
END $$;
REVOKE ALL ON FUNCTION start_campaign(uuid, uuid, uuid, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION start_campaign(uuid, uuid, uuid, jsonb) TO callvilo_dashboard;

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
                                       WHERE l.workspace_id = o.workspace_id) >= p_min_balance)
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
               contact_fields jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH answered AS (
        UPDATE outbound_calls o SET answered_at = now(),
               provider_call_id = CASE WHEN o.provider_call_id = '' THEN left(coalesce(p_call_uuid, ''), 100)
                                       ELSE o.provider_call_id END
        WHERE o.id = p_id AND o.status = 'calling' AND o.answered_at IS NULL
        RETURNING o.*)
    SELECT a.workspace_id, a.employee_id, a.to_number, a.from_number, a.purpose, a.consent_at, a.consent_said,
           coalesce(k.name, l.fields->>'name', ''), coalesce(c.summary, ''), coalesce(c.language, ''), a.appointment_at,
           g.kind, g.script, k.related_on, k.fields
    FROM answered a
    LEFT JOIN leads l ON l.id = a.lead_id
    LEFT JOIN calls c ON c.id = a.consent_call_id
    LEFT JOIN campaigns g ON g.id = a.campaign_id
    LEFT JOIN campaign_contacts k ON k.id = a.contact_id
$$;
REVOKE ALL ON FUNCTION outbound_answered(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbound_answered(uuid, text) TO callvilo_agent;
