-- Languages and wrong numbers on every call (28 Dec 2026, the owner's rules for all AI employees).
--
--   do_not_call.source 'wrong_number'   someone an outbound call reached who said it was a wrong number, or wasn't
--                              who we meant to call: never called again (exotel_app, voice_agent/call_records.py). Not
--                              'caller': campaign_optouts (0034) counts only people who asked not to be called, so wrong
--                              numbers in a list don't pause a campaign.
--   pipeline_queue_call (0052) is replaced: it also queues 'agreed_callback', the AI's call back at the time someone
--                              asked for when it wasn't a good time (dashboard/pipeline.py). Nothing else changes.
--
-- Widens do_not_call's source check; otherwise only replaces a function.

ALTER TABLE do_not_call DROP CONSTRAINT do_not_call_source_check;
ALTER TABLE do_not_call ADD CONSTRAINT do_not_call_source_check CHECK (source IN ('caller', 'team', 'wrong_number'));

CREATE OR REPLACE FUNCTION pipeline_queue_call(p_ws uuid, p_task uuid, p_employee uuid, p_due timestamptz,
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
                     'meeting_reminder', 'agreed_callback')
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
