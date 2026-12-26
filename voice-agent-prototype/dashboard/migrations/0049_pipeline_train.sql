-- The Pipeline, part 1 (25 Dec 2026, the MayInKrish pilot): "Train the AI" (dashboard/pipeline_train.py).
--
--   workspaces.pipeline     whether the workspace has the Pipeline section (off by default; switched on by us
--                           with ./deploy.sh pipeline on|off, never by the dashboard's own code).
--   employees.instructions  the owner's own words for the AI, pasted or typed in one large box: they go into the
--                           prompt as its "# Business" section when the employee is published (dashboard/compose.py).
--   employee_instructions   each saved version of those words, newest last, so an earlier one can be put back.
--   pipeline_batches        the courses and batches the AI speaks of: start date, days and timing, mode, seats.
--                           They go into the prompt as its "# Batches" section at publish; a batch whose start date
--                           has passed is said to be closed (the agent knows today's date).

ALTER TABLE workspaces ADD COLUMN pipeline boolean NOT NULL DEFAULT false;

ALTER TABLE employees ADD COLUMN instructions text NOT NULL DEFAULT '' CHECK (length(instructions) <= 15000);

CREATE TABLE employee_instructions (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    employee_id   uuid NOT NULL,
    text          text NOT NULL CHECK (length(text) <= 15000),
    saved_by      uuid REFERENCES users ON DELETE SET NULL,
    saved_at      timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX employee_instructions_by_employee ON employee_instructions (workspace_id, employee_id, saved_at);

CREATE TABLE pipeline_batches (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    course        text NOT NULL CHECK (length(course) BETWEEN 1 AND 80),
    starts_on     date NOT NULL,
    timing        text NOT NULL DEFAULT '' CHECK (length(timing) <= 80),
    mode          text NOT NULL DEFAULT 'offline' CHECK (mode IN ('offline', 'online', 'both')),
    seats_total   integer NOT NULL DEFAULT 0 CHECK (seats_total BETWEEN 0 AND 10000),
    seats_left    integer NOT NULL DEFAULT 0 CHECK (seats_left BETWEEN 0 AND 10000),
    note          text NOT NULL DEFAULT '' CHECK (length(note) <= 200),
    sample        boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK (seats_left <= seats_total)
);
CREATE INDEX pipeline_batches_by_workspace ON pipeline_batches (workspace_id, starts_on);

ALTER TABLE employee_instructions ENABLE ROW LEVEL SECURITY;
ALTER TABLE employee_instructions FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON employee_instructions USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON employee_instructions FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT ON employee_instructions TO callvilo_dashboard;

ALTER TABLE pipeline_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_batches FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_batches USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_batches FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_batches TO callvilo_dashboard;
