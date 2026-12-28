-- A page for each course (28 Dec 2026, the owner: "if he asks about a course, send that course"): the Course
-- details and Batch timings messages' button opens /b/<token>/c-<course>, the Course list's /b/<token>/courses,
-- made from the batches; a course may have a PDF of its own (dashboard/pipeline_whatsapp.py).
--
--   pipeline_files   kind 'brochure_course': a course's PDF, `course` naming it (one per course).
--   pipeline_by_token(token): the workspace a public link belongs to (its Pipeline on, active), for the pages.

ALTER TABLE pipeline_files DROP CONSTRAINT pipeline_files_kind_check;
ALTER TABLE pipeline_files ADD CONSTRAINT pipeline_files_kind_check
    CHECK (kind IN ('brochure_students', 'brochure_colleges', 'brochure_course', 'resume', 'document'));
ALTER TABLE pipeline_files ADD COLUMN course text NOT NULL DEFAULT '' CHECK (length(course) <= 80);
ALTER TABLE pipeline_files ADD CONSTRAINT pipeline_files_course_named CHECK ((kind = 'brochure_course') = (course <> ''));
CREATE UNIQUE INDEX pipeline_files_one_per_course ON pipeline_files (workspace_id, lower(course))
    WHERE kind = 'brochure_course';

CREATE FUNCTION pipeline_by_token(p_token text)
RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT w.id FROM workspaces w WHERE w.brochure_token = p_token AND w.pipeline AND w.status = 'active'
$$;
REVOKE ALL ON FUNCTION pipeline_by_token(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_by_token(text) TO callvilo_dashboard;
