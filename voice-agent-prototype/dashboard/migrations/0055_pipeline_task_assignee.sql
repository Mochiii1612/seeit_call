-- Who on the team a Pipeline to-do is for (27 Dec 2026, the Pipeline redesign, phase 4; approved by the owner).
--   pipeline_tasks.assignee   a member of the workspace, or nobody (anyone on the team can do it); only the team's
--                             to-dos have one, the AI's never. The dashboard checks the person is a member when
--                             assigning; someone who later leaves keeps their name on what was theirs.

ALTER TABLE pipeline_tasks ADD COLUMN assignee uuid REFERENCES users ON DELETE SET NULL,
    ADD CONSTRAINT pipeline_tasks_assignee_team CHECK (assignee IS NULL OR owner = 'team');
CREATE INDEX pipeline_tasks_open_by_assignee ON pipeline_tasks (workspace_id, assignee) WHERE status = 'open';
