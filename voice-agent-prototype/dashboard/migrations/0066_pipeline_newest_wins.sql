-- When and by whom a person's list was last changed (29 Dec 2026, the lifecycle plan's part 2: "newest decision
-- wins"). A call that started before the team moved someone is still put on their timeline, but it no longer moves
-- them (dashboard/pipeline.py sort_call); automatic steps never move anyone down a list (pipeline.onward).
--   segment_at   when the list last changed (set here whenever segment changes)
--   segment_by   'ai' for an automatic step, 'team' for the team's own move (pipeline.act marks it after the change)
-- Row-level security is unchanged.

ALTER TABLE pipeline_people ADD COLUMN segment_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN segment_by text NOT NULL DEFAULT 'ai' CHECK (segment_by IN ('ai', 'team'));
UPDATE pipeline_people SET segment_at = updated_at;

CREATE OR REPLACE FUNCTION pipeline_people_side() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'hod' THEN
        IF NEW.segment = 'new' THEN NEW.segment := 'college_new'; END IF;
        IF NEW.contact_type NOT IN ('college', 'partner_college') THEN NEW.contact_type := 'college'; END IF;
    ELSE
        IF NEW.segment = 'college_new' THEN NEW.segment := 'new'; END IF;
        IF NEW.contact_type IN ('college', 'partner_college') THEN NEW.contact_type := 'student'; END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.segment IS DISTINCT FROM OLD.segment THEN
        NEW.segment_at := now();
        NEW.segment_by := 'ai';
    END IF;
    RETURN NEW;
END $$;
