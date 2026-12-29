-- Calling runs (29 Dec 2026, the Live Campaign Monitor's phase 1). Start calling on a list makes a run: the
-- people it called, who started it, and its state. The Live page reads it, and Pause, Resume and Stop act on it
-- (dashboard/pipeline_live.py).
--   state      'running' (its calls go out, in calling hours, while our Vobiz wallet allows), 'paused' (nothing new
--              is queued and the queued calls wait), 'stopped' (the calls not made were cancelled and those people
--              wait for Start calling again), 'completed' (every first call came to an end)
--   people     how many first calls it opened (grows when Start calling adds people to a running run)
-- One running or paused run per list: Start calling again adds to it, never a second run.
-- pipeline_tasks.run_id: the first-call to-dos a run opened. Row-level security as on the other Pipeline tables.
CREATE TABLE pipeline_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id    uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    sheet           text NOT NULL CHECK (sheet IN ('students', 'colleges')),
    state           text NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'paused', 'stopped', 'completed')),
    employee_id     uuid REFERENCES employees ON DELETE SET NULL,
    people          integer NOT NULL DEFAULT 0 CHECK (people >= 0),
    started_by      uuid REFERENCES users ON DELETE SET NULL,
    started_by_name text NOT NULL DEFAULT '' CHECK (length(started_by_name) <= 120),
    started_at      timestamptz NOT NULL DEFAULT now(),
    paused_at       timestamptz,
    ended_at        timestamptz,
    ended_by_name   text NOT NULL DEFAULT '' CHECK (length(ended_by_name) <= 120),
    CHECK ((state IN ('stopped', 'completed')) = (ended_at IS NOT NULL)),
    CHECK ((state = 'paused') = (paused_at IS NOT NULL))
);
CREATE UNIQUE INDEX pipeline_runs_one_live ON pipeline_runs (workspace_id, sheet) WHERE state IN ('running', 'paused');
CREATE INDEX pipeline_runs_recent ON pipeline_runs (workspace_id, started_at DESC);

ALTER TABLE pipeline_tasks ADD COLUMN run_id uuid REFERENCES pipeline_runs ON DELETE SET NULL;
CREATE INDEX pipeline_tasks_run ON pipeline_tasks (run_id) WHERE run_id IS NOT NULL;

ALTER TABLE pipeline_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_runs USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_runs FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON pipeline_runs TO callvilo_dashboard;
