-- Test calls from a campaign's page (15 Dec 2026): real calls to the first few people on its list, with
-- its script, placed by the dashboard one at a time without the dialer (OUTBOUND) or charges (CREDITS).
-- Only for workspaces we switch on (./deploy.sh campaign-tests <workspace id> on|off): the calls cost us
-- Vobiz and AI minutes, and nobody is charged for them.
--
--   workspaces.campaign_tests       whether the workspace has the test-call button (off by default; only
--                                   the command changes it, never the dashboard's own code).
--   place_campaign_test(ws, id, contact)   a campaign call row already 'calling', on its last try (unanswered,
--                                   it is closed, never tried again), for a contact of a campaign of the
--                                   caller's own workspace; its consent says it is a test, so Conversations
--                                   labels it a test call. Refused when the workspace isn't switched on, the
--                                   contact is left out or on the do-not-call list, the campaign's employee
--                                   isn't live or has no working number, a call is already being made for
--                                   the business, or it has made 20 test calls in the last 24 hours.
--                                   Returns the row's id and the numbers it is from and to.
--
-- Only adds.

ALTER TABLE workspaces ADD COLUMN campaign_tests boolean NOT NULL DEFAULT false;

CREATE FUNCTION place_campaign_test(p_ws uuid, p_campaign uuid, p_contact uuid)
RETURNS TABLE (id uuid, from_number text, to_number text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    g record;
    k record;
    line text;
    made uuid;
BEGIN
    IF ws IS NULL OR p_ws IS DISTINCT FROM ws OR NOT EXISTS (SELECT 1 FROM workspaces w WHERE w.id = ws AND w.status = 'active' AND w.campaign_tests) THEN
        RAISE EXCEPTION 'Test calls aren''t switched on for this workspace.';
    END IF;
    SELECT * INTO g FROM campaigns c WHERE c.id = p_campaign AND c.workspace_id = ws;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'That campaign doesn''t exist.';
    END IF;
    SELECT * INTO k FROM campaign_contacts c WHERE c.id = p_contact AND c.campaign_id = g.id AND c.skipped = '';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'That contact isn''t on the list.';
    END IF;
    IF EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = ws AND d.number = k.number) THEN
        RAISE EXCEPTION 'That number is on the do-not-call list.';
    END IF;
    SELECT p.e164 INTO line FROM phone_numbers p
    JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id AND e.status = 'live'
    WHERE p.workspace_id = ws AND p.employee_id = g.employee_id AND p.status = 'active' AND p.rent_stopped_at IS NULL
    ORDER BY p.created_at LIMIT 1;
    IF line IS NULL THEN
        RAISE EXCEPTION 'The campaign''s AI employee isn''t live or has no working number.';
    END IF;
    IF EXISTS (SELECT 1 FROM outbound_calls o WHERE o.workspace_id = ws AND o.status = 'calling') THEN
        RAISE EXCEPTION 'A call is already being made for this business.';
    END IF;
    IF (SELECT count(*) FROM outbound_calls o WHERE o.workspace_id = ws AND o.purpose = 'campaign'
          AND o.consent_said LIKE 'Test call%' AND o.created_at > now() - interval '24 hours') >= 20 THEN
        RAISE EXCEPTION 'That''s 20 test calls in the last 24 hours, the most there can be.';
    END IF;
    INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts, last_try_at,
                                consent_at, consent_said, from_number, campaign_id, contact_id)
    VALUES (ws, g.employee_id, k.number, 'campaign', 'calling', now(),
            (SELECT coalesce(max(s.max_attempts), 3) FROM callout_settings s WHERE s.workspace_id = ws),
            now(), g.declared_at, 'Test call from the campaign''s page', line, g.id, k.id)
    ON CONFLICT DO NOTHING
    RETURNING outbound_calls.id INTO made;
    IF made IS NULL THEN
        RAISE EXCEPTION 'That number is already waiting in a running campaign.';
    END IF;
    RETURN QUERY SELECT made, line, k.number;
END $$;
REVOKE ALL ON FUNCTION place_campaign_test(uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION place_campaign_test(uuid, uuid, uuid) TO callvilo_dashboard;
