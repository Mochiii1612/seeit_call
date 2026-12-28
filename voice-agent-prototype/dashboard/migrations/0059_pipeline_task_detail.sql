-- The WhatsApp after a call follows what the caller asked for (28 Dec 2026, the owner): a course they named gets
-- that course's details, or its batch timings if they asked for timings; no course named, the course list.
--
--   pipeline_tasks   detail: what a to-do is about where one kind has several, the course of a "send_course" or
--                    "send_timings". One open to-do per person, kind and detail (was: per person and kind), so a
--                    student who asked about Java and Python gets a message for each.

ALTER TABLE pipeline_tasks ADD COLUMN detail text NOT NULL DEFAULT '' CHECK (length(detail) <= 120);
DROP INDEX pipeline_tasks_one_open;
CREATE UNIQUE INDEX pipeline_tasks_one_open ON pipeline_tasks (person_id, kind, detail) WHERE status = 'open';

-- The three new messages are due like the others.
CREATE OR REPLACE FUNCTION pipeline_due_messages(p_now timestamptz, p_limit integer)
RETURNS TABLE (workspace_id uuid, task_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.workspace_id, t.id FROM pipeline_tasks t
    JOIN workspaces w ON w.id = t.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE t.status = 'open' AND t.owner = 'ai'
      AND t.kind IN ('send_brochure', 'ask_resume', 'send_college_brochure', 'wa_batch_reminder', 'wa_meeting_reminder',
                     'send_course', 'send_timings', 'send_course_list')
      AND coalesce(t.due_at, t.created_at) <= p_now
    ORDER BY coalesce(t.due_at, t.created_at)
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;
REVOKE ALL ON FUNCTION pipeline_due_messages(timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_messages(timestamptz, integer) TO callvilo_dashboard;
