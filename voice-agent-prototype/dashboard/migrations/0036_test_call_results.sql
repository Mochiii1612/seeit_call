-- A test call that isn't answered (./deploy.sh outbound-test, or a campaign's test calls) gets one try:
-- its row is made on its last try so that it is never tried again. Its result then said "No answer after
-- 3 tries"; now it says what happened, without the tries ("No answer"). Other calls are as before.

CREATE OR REPLACE FUNCTION queue_retry_or_give_up(p_id uuid, p_why text)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    tries smallint;
    allowed smallint;
    test boolean;
BEGIN
    SELECT o.attempts, coalesce(s.max_attempts, 3), o.consent_said LIKE 'Test call%' INTO tries, allowed, test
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
    UPDATE outbound_calls SET status = 'queued', result = left(p_why, 200) WHERE id = p_id;
    RETURN 'queued';
END $$;
REVOKE ALL ON FUNCTION queue_retry_or_give_up(uuid, text) FROM PUBLIC;
