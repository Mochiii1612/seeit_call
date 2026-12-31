-- Automation Centre, S2 step 1 (31 Dec 2026): the question "may this to-do be made for this person now?", answered by the database, and
-- the mapping of a to-do's kind to the automation it belongs to. Specification: docs/AUTOMATION_CENTRE_PHASE2_FINAL_SPEC.md (section 5:
-- pipeline_automation_admits; section 8.5: enrolment and the writers' pre-check). It adds two functions and nothing else: no table, no
-- column, no trigger, no grant on a table. NOTHING CALLS EITHER YET. The writers' pre-check, the enrolment trigger, the queue's member_id
-- and the outcome copy are later S2 steps; the dialer, the claim, the hold functions and the WhatsApp sender are not touched.
--
--   pipeline_automation_for_kind(kind)   the automation a to-do's kind belongs to, or NULL:
--                                          the eight call kinds map to the automation of the same name (first_call, short_callback,
--                                          interest_followup, resume_chase, batch_reminder, feedback, meeting_reminder, agreed_callback);
--                                          wa_batch_reminder -> batch_reminder and wa_meeting_reminder -> meeting_reminder (the WhatsApp
--                                          reminders belong to their reminder call's automation);
--                                          anything else (the post-call WhatsApps send_brochure, ask_resume and the rest, the team's
--                                          to-dos, any unknown or empty kind) -> NULL. The post-call WhatsApps get their participant from
--                                          the call that led to them (stage S4), not from their kind.
--   pipeline_automation_admits(ws, kind, person)   '' (admit) or one stable reason, for the session's workspace:
--
--        ''                    admit. In LEGACY mode (workspaces.automations_on = false) always: this function has no opinion there, for any
--                              kind and any person, and reads nothing else. In MANAGED mode: the automation is running or paused and the
--                              person has no participant row in its live run yet, or their latest episode in it is active (a paused
--                              automation still admits: the to-do is made and held by the gate of a later stage, not refused)
--        'unsupported_kind'    managed: the kind belongs to no automation (including NULL and the empty kind)
--        'unknown_person'      managed: no such person in this workspace (including NULL, and a person of another workspace)
--        'unmanaged'           managed, and the record is missing or does not agree with itself: no row for the automation, the workspace
--                              row itself missing, an automation that is running or paused whose run is missing, ended or of another
--                              automation, or a stopped automation that still has a live run. Never a silent "yes": the same cases the
--                              health check (pipeline_automations_health) counts
--        'automation_stopped'  managed: the automation is stopped (no live run)
--        'member_inactive'     managed: the person's latest episode in the live run is completed, exhausted, removed or stopped; only an
--                              explicit re-enrolment (pipeline_member_reenrol) or a new run lets them in again
--
-- The reasons are fixed words for the application to turn into the team's own sentences. The function only reads: no lock is taken and
-- nothing is written (a pre-check is advisory; the enrolment trigger of the next step is the authority), so it never waits for the
-- claim's control lock. It works for the session's workspace alone (app_workspace(), set from the signed-in session or by the rule
-- engine, never by the caller): another workspace's id, or no workspace, is refused with 42501. It needs no signed-in user, because the
-- rule engine asks without one. SECURITY DEFINER with a pinned search_path and every object schema-named, as 0086-0089.
--
-- Grants: the dashboard role may run pipeline_automation_admits and nothing else; the agent role and PUBLIC may run neither; the mapping
-- function is closed to everyone but the owner (admits runs it as the owner). Depends on 0089 (its tables); needs nothing from 0088.
-- Additive only. Hand-run rollback: docs/AUTOMATION_ADMITS_ROLLBACK.sql (run it BEFORE docs/AUTOMATION_CENTRE_ROLLBACK.sql when both are
-- wanted; either order succeeds, the functions only read the 0089 tables when called).

CREATE FUNCTION pipeline_automation_for_kind(p_kind text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE p_kind
        WHEN 'first_call'          THEN 'first_call'
        WHEN 'short_callback'      THEN 'short_callback'
        WHEN 'interest_followup'   THEN 'interest_followup'
        WHEN 'resume_chase'        THEN 'resume_chase'
        WHEN 'batch_reminder'      THEN 'batch_reminder'
        WHEN 'feedback'            THEN 'feedback'
        WHEN 'meeting_reminder'    THEN 'meeting_reminder'
        WHEN 'agreed_callback'     THEN 'agreed_callback'
        WHEN 'wa_batch_reminder'   THEN 'batch_reminder'
        WHEN 'wa_meeting_reminder' THEN 'meeting_reminder'
    END
$$;
REVOKE ALL ON FUNCTION pipeline_automation_for_kind(text) FROM PUBLIC;

CREATE FUNCTION pipeline_automation_admits(p_ws uuid, p_kind text, p_person uuid) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws      uuid := public.app_workspace();
    managed boolean;
    k       text;
    a       record;
    r       record;
    latest  text;
BEGIN
    IF ws IS NULL OR p_ws IS DISTINCT FROM ws THEN
        RAISE EXCEPTION 'pipeline_automation_admits needs its own workspace' USING ERRCODE = '42501';
    END IF;
    SELECT w.automations_on INTO managed FROM public.workspaces w WHERE w.id = ws;
    IF NOT FOUND THEN
        RETURN 'unmanaged';                               -- the workspace's own row is missing: not a state to say yes in
    END IF;
    IF NOT managed THEN
        RETURN '';                                        -- legacy mode: no opinion, exactly as before automations existed
    END IF;

    k := public.pipeline_automation_for_kind(p_kind);
    IF k IS NULL THEN
        RETURN 'unsupported_kind';
    END IF;
    IF p_person IS NULL OR NOT EXISTS (SELECT 1 FROM public.pipeline_people p WHERE p.workspace_id = ws AND p.id = p_person) THEN
        RETURN 'unknown_person';
    END IF;

    SELECT x.state, x.run_id INTO a FROM public.pipeline_automations x WHERE x.workspace_id = ws AND x.key = k;
    IF NOT FOUND THEN
        RETURN 'unmanaged';
    END IF;
    IF a.state = 'stopped' THEN
        IF EXISTS (SELECT 1 FROM public.pipeline_automation_runs y
                    WHERE y.workspace_id = ws AND y.automation_key = k AND y.state IN ('running', 'paused')) THEN
            RETURN 'unmanaged';                           -- stopped, yet a run is live: the record disagrees with itself
        END IF;
        RETURN 'automation_stopped';
    END IF;
    SELECT y.state, y.automation_key INTO r FROM public.pipeline_automation_runs y WHERE y.workspace_id = ws AND y.id = a.run_id;
    IF NOT FOUND OR r.state IS DISTINCT FROM a.state OR r.automation_key IS DISTINCT FROM k THEN
        RETURN 'unmanaged';                               -- running or paused with no run, an ended run, or another automation's run
    END IF;

    -- The person's latest episode in THIS run decides; an earlier run's participants do not count, and neither do other automations'.
    SELECT m.status INTO latest FROM public.pipeline_automation_members m
     WHERE m.workspace_id = ws AND m.run_id = a.run_id AND m.person_id = p_person
     ORDER BY m.episode DESC LIMIT 1;
    IF latest IS NULL OR latest = 'active' THEN
        RETURN '';
    END IF;
    RETURN 'member_inactive';
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_admits(uuid, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_automation_admits(uuid, text, uuid) TO callvilo_dashboard;
