-- The Pipeline's lifecycle lists (29 Dec 2026, the owner's "Karthik 2.0" plan, part 1). Students and colleges each
-- get their own lifecycle, and everyone gets a contact type (who they are: a student, a job seeker, a parent ...).
--
--   students:  new, contact_attempted, interested, decision_pending, resume_pending, resume_received, qualified,
--              enrolled, not_interested, lost (and wrong_number)
--   colleges:  college_new, college_contacted, college_interested, requirement_identified, meeting_proposed,
--              meeting_booked, meeting_completed, proposal, partnership_confirmed, college_not_interested,
--              follow_up_later
--
-- The people already on the lists move to the list that means the same (dashboard/pipeline.py SEGMENTS):
--   call_again -> contact_attempted (a college's: college_contacted), waiting_reply -> decision_pending,
--   no_response -> lost (a college's: follow_up_later), no -> not_interested (a college's: college_not_interested),
--   hod_yes -> college_interested, hod_meeting -> meeting_booked, hod_no -> college_not_interested,
--   a college's new -> college_new. interested, resume_received, enrolled and wrong_number keep their names.
-- "Call again", "Waiting for reply", "Fee enquiry", "Callback scheduled" and "WhatsApp pending" are not lists any
-- more but flags, worked out from what is open for them (pipeline.flags). Row-level security is unchanged.

ALTER TABLE pipeline_people DROP CONSTRAINT pipeline_people_segment_check;

UPDATE pipeline_people SET segment = CASE
    WHEN segment = 'call_again' THEN CASE WHEN kind = 'hod' THEN 'college_contacted' ELSE 'contact_attempted' END
    WHEN segment = 'waiting_reply' THEN CASE WHEN kind = 'hod' THEN 'college_interested' ELSE 'decision_pending' END
    WHEN segment = 'no_response' THEN CASE WHEN kind = 'hod' THEN 'follow_up_later' ELSE 'lost' END
    WHEN segment = 'no' THEN CASE WHEN kind = 'hod' THEN 'college_not_interested' ELSE 'not_interested' END
    WHEN segment = 'hod_yes' THEN CASE WHEN kind = 'hod' THEN 'college_interested' ELSE 'interested' END
    WHEN segment = 'hod_meeting' THEN CASE WHEN kind = 'hod' THEN 'meeting_booked' ELSE 'interested' END
    WHEN segment = 'hod_no' THEN CASE WHEN kind = 'hod' THEN 'college_not_interested' ELSE 'not_interested' END
    WHEN segment = 'new' AND kind = 'hod' THEN 'college_new'
    WHEN segment IN ('interested', 'resume_received', 'enrolled') AND kind = 'hod' THEN 'college_interested'
    ELSE segment END;

ALTER TABLE pipeline_people ADD CONSTRAINT pipeline_people_segment_check CHECK (segment IN (
    'new', 'contact_attempted', 'interested', 'decision_pending', 'resume_pending', 'resume_received', 'qualified',
    'enrolled', 'not_interested', 'lost', 'wrong_number',
    'college_new', 'college_contacted', 'college_interested', 'requirement_identified', 'meeting_proposed',
    'meeting_booked', 'meeting_completed', 'proposal', 'partnership_confirmed', 'college_not_interested',
    'follow_up_later'));

ALTER TABLE pipeline_people ADD COLUMN contact_type text NOT NULL DEFAULT 'student' CHECK (contact_type IN (
    'student', 'job_seeker', 'working_professional', 'parent', 'college', 'existing_student', 'partner_college',
    'general'));
UPDATE pipeline_people SET contact_type = 'college' WHERE kind = 'hod';

-- A college contact added without a list or a type (the defaults are a student's) starts on its own side, and one
-- that turns out to be the other kind moves to the matching early list. The code sets both; this keeps a new way of
-- adding people from filing a college under the students' lists.
CREATE FUNCTION pipeline_people_side() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'hod' THEN
        IF NEW.segment = 'new' THEN NEW.segment := 'college_new'; END IF;
        IF NEW.contact_type NOT IN ('college', 'partner_college') THEN NEW.contact_type := 'college'; END IF;
    ELSE
        IF NEW.segment = 'college_new' THEN NEW.segment := 'new'; END IF;
        IF NEW.contact_type IN ('college', 'partner_college') THEN NEW.contact_type := 'student'; END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER pipeline_people_side BEFORE INSERT OR UPDATE OF kind, segment, contact_type ON pipeline_people
    FOR EACH ROW EXECUTE FUNCTION pipeline_people_side();
