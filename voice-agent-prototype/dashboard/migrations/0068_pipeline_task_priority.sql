-- A to-do's priority and the reason it is there (29 Dec 2026, the lifecycle plan's part 4). Until now the priority
-- came from the due time only; now what was said counts too: a fee question, someone the team needs to talk to,
-- a caller who sounded ready (interest level "hot") is high; a cold one low (dashboard/pipeline.py TaskPlan).
--   priority  'high', 'medium', 'low', or '' (from the due time, as before)
--   reason    why it is there, in a few words ("Asked about the fee", "Interest: hot")
-- An overdue to-do is high whatever was set. Row-level security is unchanged.
ALTER TABLE pipeline_tasks ADD COLUMN priority text NOT NULL DEFAULT '' CHECK (priority IN ('', 'high', 'medium', 'low')),
    ADD COLUMN reason text NOT NULL DEFAULT '' CHECK (length(reason) <= 300);
