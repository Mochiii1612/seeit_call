-- Details an employee notes from the call but never asks for (29 Dec 2026, the lifecycle plan's part 3): a
-- caller's objections, how interested they sounded, the next step agreed and why the team needs to talk to them.
-- compose.task leaves them out of "the details to collect" and the per-turn checklist (voice_agent/goals.py)
-- never lists them as still needed; the notes after the call fill them in like any other. Row-level security
-- (workspace_isolation) still applies.
ALTER TABLE employee_fields ADD COLUMN noted boolean NOT NULL DEFAULT false;
ALTER TABLE employee_fields ADD CONSTRAINT employee_fields_noted_not_required CHECK (NOT (noted AND required));
