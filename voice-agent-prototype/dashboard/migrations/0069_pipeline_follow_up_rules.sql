-- Follow-up rules tied to lists, with timings the owner can change (29 Dec 2026, the lifecycle plan's part 5).
--
--   workspaces.pipeline_timings   the owner's follow-up timings from the Train page, e.g. {"interest_followup_hours":
--                                 36}; a timing not saved is Callvilo's default (dashboard/pipeline.py TIMINGS).
--   pipeline_step_lists()         each automatic step and the lists it is for (dashboard/pipeline.py STEP_LISTS;
--                                 test_pipeline_people checks the two agree): the resume reminder only on Resume
--                                 pending, the interest follow-up only on Counselling / decision pending ...
--   trigger pipeline_people_steps when someone moves to another list (by the team, a call, a WhatsApp reply or a
--                                 rule), the AI's open steps that are not for their new list are cancelled: an old
--                                 automation never overrides a newer decision. Steps not named (the first call: someone
--                                 added from a sheet may come on Interested; a call back they asked for; the WhatsApp
--                                 sends) are left alone.
--
-- Open steps already out of place are cancelled once, here. Row-level security is unchanged.

ALTER TABLE workspaces ADD COLUMN pipeline_timings jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(pipeline_timings) = 'object' AND length(pipeline_timings::text) <= 1000);

CREATE FUNCTION pipeline_step_lists() RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
  SELECT '{"short_callback": ["new", "contact_attempted", "college_new", "college_contacted"],
           "interest_followup": ["decision_pending"],
           "resume_chase": ["resume_pending"],
           "batch_reminder": ["enrolled"], "wa_batch_reminder": ["enrolled"], "feedback": ["enrolled"],
           "meeting_reminder": ["meeting_booked"], "wa_meeting_reminder": ["meeting_booked"]}'::jsonb
$$;

CREATE FUNCTION pipeline_people_steps() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pipeline_tasks t SET status = 'cancelled', done_at = now(),
           result = 'Not needed any more: they moved to another list'
     WHERE t.workspace_id = NEW.workspace_id AND t.person_id = NEW.id AND t.status = 'open' AND t.owner = 'ai'
       AND pipeline_step_lists() ? t.kind AND NOT (pipeline_step_lists() -> t.kind) ? NEW.segment;
    RETURN NULL;
END $$;

CREATE TRIGGER pipeline_people_steps AFTER UPDATE OF segment ON pipeline_people
    FOR EACH ROW WHEN (OLD.segment IS DISTINCT FROM NEW.segment) EXECUTE FUNCTION pipeline_people_steps();

UPDATE pipeline_tasks t SET status = 'cancelled', done_at = now(),
       result = 'Not needed any more: they moved to another list'
  FROM pipeline_people p
 WHERE p.id = t.person_id AND p.workspace_id = t.workspace_id AND t.status = 'open' AND t.owner = 'ai'
   AND pipeline_step_lists() ? t.kind AND NOT (pipeline_step_lists() -> t.kind) ? p.segment;
