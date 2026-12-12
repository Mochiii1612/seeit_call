-- 0020, hire flow v2: the owner describes the business, the assistant drafts the employee,
-- and the owner checks every fact beside the words it came from (dashboard/drafting.py).
--
--   employees.hire_flow       1: the template flow (business, review); 2: describe, drafting,
--                             review. Kept, so a draft started in one flow finishes in it.
--   employees.hire_step       also 'drafting': the website being read and the draft written
--   employees.draft_error     why the last draft could not be made, shown on the drafting page
--   employees.draft_started_at
--                             when it began, so a draft lost to a restart is reported, not
--                             waited on for ever
--   employees.unknown_action  asked something its facts don't answer: 'confirm' (the team
--                             confirms on the callback: every employee until now) or
--                             'message' (also make sure the caller's name and a callback time
--                             are taken, even if they only wanted information)
--   knowledge_sources.kind    also 'owner': the owner's own description, a source like a website
--   knowledge_sources.passages
--                             the text read ([{"text", "source"}]), so a fact's quote and numbers
--                             can be checked against it, now and when the draft is redone
--   knowledge_sources.title   the business's name as its website gives it (knowledge.site_title),
--                             for a draft redone after the site was read
--   facts.source_kind         where a fact came from: owner, website, file, answer (the owner's
--                             answer to a "needs your answer" question), manual, or '' (before)
--   facts.source_quote        the words in the source the fact was drawn from, shown beside it
--   facts.edited              the owner changed a drafted fact's words
--   fact_gaps                 what callers will ask that nothing the owner gave answers: shown
--                             as "Needs your answer", never filled in by the assistant
--
-- Only adds (two checks widened): the agent reads facts' and employees' other columns as before,
-- and every employee that exists stays as it was (hire_flow 1, unknown_action 'confirm').

ALTER TABLE employees DROP CONSTRAINT employees_hire_step_check;
ALTER TABLE employees ADD CONSTRAINT employees_hire_step_check
    CHECK (hire_step IN ('business', 'drafting', 'review', 'done'));

ALTER TABLE employees
    ADD COLUMN hire_flow         smallint NOT NULL DEFAULT 1 CHECK (hire_flow IN (1, 2)),
    ADD COLUMN draft_error       text NOT NULL DEFAULT '' CHECK (length(draft_error) <= 300),
    ADD COLUMN draft_started_at  timestamptz,
    ADD COLUMN unknown_action    text NOT NULL DEFAULT 'confirm' CHECK (unknown_action IN ('confirm', 'message'));

ALTER TABLE knowledge_sources DROP CONSTRAINT knowledge_sources_kind_check;
ALTER TABLE knowledge_sources ADD CONSTRAINT knowledge_sources_kind_check
    CHECK (kind IN ('website', 'file', 'manual', 'owner'));
ALTER TABLE knowledge_sources
    ADD COLUMN passages  jsonb NOT NULL DEFAULT '[]' CHECK (octet_length(passages::text) <= 400000),
    ADD COLUMN title     text NOT NULL DEFAULT '' CHECK (length(title) <= 80);

ALTER TABLE facts
    ADD COLUMN source_kind   text NOT NULL DEFAULT '' CHECK (source_kind IN ('', 'owner', 'website', 'file', 'answer', 'manual')),
    ADD COLUMN source_quote  text NOT NULL DEFAULT '' CHECK (length(source_quote) <= 600),
    ADD COLUMN edited        boolean NOT NULL DEFAULT false;

CREATE TABLE fact_gaps (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    topic         text NOT NULL DEFAULT 'other' CHECK (length(topic) <= 20),
    question      text NOT NULL CHECK (length(question) BETWEEN 1 AND 200),
    status        text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'skipped')),
    fact_id       uuid,
    position      integer NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, fact_id) REFERENCES facts (workspace_id, id) ON DELETE SET NULL (fact_id)
);
CREATE INDEX fact_gaps_employee ON fact_gaps (employee_id, position);

ALTER TABLE fact_gaps ENABLE ROW LEVEL SECURITY;
ALTER TABLE fact_gaps FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON fact_gaps USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
GRANT SELECT, INSERT, UPDATE, DELETE ON fact_gaps TO callvilo_dashboard;
