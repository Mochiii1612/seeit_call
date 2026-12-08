-- 0005, Phase 3: hiring an AI employee, and editing it.
--
--   employees          industry: the kind of business it is for (dashboard/catalogue.py)
--                      description: the job in the owner's own words, when they wrote one
--                      hire_step: where a draft is in the hire flow (business, review), or done
--                      proposed_steps: "change it in your words": the assistant's new call
--                      script, waiting for the owner to keep or discard it
--   knowledge_sources  pages_read, facts_found: what reading a website or a file gave
--
-- Only adds: the running agent never reads these columns. An employee that existed before
-- (moved in from its files) is done.

ALTER TABLE employees
    ADD COLUMN industry        text NOT NULL DEFAULT '' CHECK (length(industry) <= 40),
    ADD COLUMN description     text NOT NULL DEFAULT '' CHECK (length(description) <= 1000),
    ADD COLUMN hire_step       text NOT NULL DEFAULT 'done' CHECK (hire_step IN ('business', 'review', 'done')),
    ADD COLUMN proposed_steps  jsonb,
    ADD COLUMN proposal_note   text NOT NULL DEFAULT '' CHECK (length(proposal_note) <= 1000);

ALTER TABLE knowledge_sources
    ADD COLUMN pages_read   integer NOT NULL DEFAULT 0 CHECK (pages_read >= 0),
    ADD COLUMN facts_found  integer NOT NULL DEFAULT 0 CHECK (facts_found >= 0);

CREATE INDEX facts_employee_order ON facts (employee_id, position);
