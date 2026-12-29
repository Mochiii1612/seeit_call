-- Instructions for every AI employee (29 Dec 2026, AI Employee 2.0 phase 1; dashboard/instructions.py).
--   workspaces.instructions      the business's own instructions, shared by all its AI employees: the prompt's
--                                "# Company" section at each one's next publish (dashboard/compose.py)
--   workspaces.instructions_at   when they last changed: an employee published before it has changes waiting
--   business_instructions        every save of them, with who saved it and a short note of what changed
--   employee_instructions.summary  the same note for an employee's own instructions (migrations/0049)
--   employee_versions.loaded_at  when the phone agent first loaded the version (voice_agent/routing.py): until
--                                then the dashboard says the version is published but not yet in calls
ALTER TABLE workspaces ADD COLUMN instructions text NOT NULL DEFAULT '' CHECK (length(instructions) <= 8000);
ALTER TABLE workspaces ADD COLUMN instructions_at timestamptz;

CREATE TABLE business_instructions (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    text          text NOT NULL CHECK (length(text) <= 8000),
    summary       text NOT NULL DEFAULT '' CHECK (length(summary) <= 200),
    saved_by      uuid REFERENCES users ON DELETE SET NULL,
    saved_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX business_instructions_by_workspace ON business_instructions (workspace_id, saved_at);

ALTER TABLE employee_instructions ADD COLUMN summary text NOT NULL DEFAULT '' CHECK (length(summary) <= 200);

ALTER TABLE employee_versions ADD COLUMN loaded_at timestamptz;

ALTER TABLE business_instructions ENABLE ROW LEVEL SECURITY;
ALTER TABLE business_instructions FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON business_instructions USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON business_instructions FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT ON business_instructions TO callvilo_dashboard;

-- The agent only stamps when it loaded a version; it changes nothing else in it.
GRANT UPDATE (loaded_at) ON employee_versions TO callvilo_agent;
