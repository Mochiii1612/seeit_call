-- Separate first-call scripts (P5, 28 Dec 2026, the owner: "for students, and for college HODs or placement
-- officers, the outbound calling should be different"): one for students and one for college contacts, the college
-- one adapting to the contact's role (pipeline_people.role, migrations/0062). The business edits both on the Train
-- page; they apply from the next call (read when a call is answered; no publish), and an empty one means Callvilo's
-- wording (voice_agent/outbound.py FIRST_CALL_SCRIPTS).
--
--   workspaces.pipeline_scripts   {"student": text, "college": text}
--   outbound_answered()           pipeline_person also carries role, source, students_count and the script.

ALTER TABLE workspaces ADD COLUMN pipeline_scripts jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(pipeline_scripts) = 'object' AND length(pipeline_scripts::text) <= 12000);

CREATE OR REPLACE FUNCTION outbound_answered(p_id uuid, p_call_uuid text)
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
               'timing', b.timing, 'mode', b.mode, 'role', p.role, 'source', p.source,
               'students_count', coalesce(p.fields->>'students_count', ''),
               'script', coalesce(w.pipeline_scripts->>(CASE WHEN p.kind = 'hod' THEN 'college' ELSE 'student' END), ''))
           END
    FROM answered a
    LEFT JOIN leads l ON l.id = a.lead_id
    LEFT JOIN calls c ON c.id = a.consent_call_id
    LEFT JOIN campaigns g ON g.id = a.campaign_id
    LEFT JOIN campaign_contacts k ON k.id = a.contact_id
    LEFT JOIN pipeline_tasks t ON t.id = a.pipeline_task_id
    LEFT JOIN pipeline_people p ON p.id = t.person_id
    LEFT JOIN pipeline_batches b ON b.id = p.batch_id
    LEFT JOIN workspaces w ON w.id = a.workspace_id
$$;
REVOKE ALL ON FUNCTION outbound_answered(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbound_answered(uuid, text) TO callvilo_agent;
