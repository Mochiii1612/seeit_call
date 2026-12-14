-- One test callback, placed by hand (./deploy.sh outbound-test, dashboard/outbound_test.py): a real call
-- from one of our numbers to a number the operator types (their own phone), through the same agent
-- path as a queued callback (voice_agent/outbound.py), without turning OUTBOUND or CREDITS on.
--
--   place_test_call(p_from, p_to)   a callback row already 'calling', on its last try, for the number p_from's
--                                   workspace and live employee; its consent says it is a test. Refused
--                                   if p_from has no live employee, p_to is not a phone number or is on
--                                   that workspace's do-not-call list, or a call is already being made
--                                   there. The hang-up callback and the agent's record close it as usual.
--   outbound_test_row(p_id)         that row's status, when it was answered, and its result: for the
--                                   command to follow the call.
--
-- Only adds.

CREATE FUNCTION place_test_call(p_from text, p_to text)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid;
    emp uuid;
    made uuid;
BEGIN
    IF p_to IS NULL OR p_to !~ '^\+[1-9][0-9]{7,14}$' THEN
        RAISE EXCEPTION 'not a phone number to call';
    END IF;
    SELECT p.workspace_id, p.employee_id INTO ws, emp
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id AND w.status = 'active'
    JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id AND e.status = 'live'
    WHERE p.e164 = p_from AND p.status = 'active' AND p.rent_stopped_at IS NULL;
    IF ws IS NULL THEN
        RAISE EXCEPTION 'that number is not ours, not active, or has no live employee';
    END IF;
    IF EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = ws AND d.number = p_to) THEN
        RAISE EXCEPTION 'that number is on the do-not-call list';
    END IF;
    IF EXISTS (SELECT 1 FROM outbound_calls o WHERE o.workspace_id = ws AND o.status = 'calling') THEN
        RAISE EXCEPTION 'a call is already being made for that business';
    END IF;
    UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), result = 'Replaced by a test call'
    WHERE workspace_id = ws AND to_number = p_to AND purpose = 'callback' AND status = 'queued';
    INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts,
                                last_try_at, consent_at, consent_said, from_number)
    -- On its last try: unanswered, it is closed (gave_up), never left for the dialer to try again.
    VALUES (ws, emp, p_to, 'callback', 'calling', now(),
            (SELECT coalesce(max(s.max_attempts), 3) FROM callout_settings s WHERE s.workspace_id = ws),
            now(), now(), 'Test call (./deploy.sh outbound-test)', p_from)
    RETURNING id INTO made;
    RETURN made;
END $$;
REVOKE ALL ON FUNCTION place_test_call(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION place_test_call(text, text) TO callvilo_dashboard;

CREATE FUNCTION outbound_test_row(p_id uuid)
RETURNS TABLE (status text, answered_at timestamptz, result text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT o.status, o.answered_at, o.result FROM outbound_calls o WHERE o.id = p_id $$;
REVOKE ALL ON FUNCTION outbound_test_row(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbound_test_row(uuid) TO callvilo_dashboard;
