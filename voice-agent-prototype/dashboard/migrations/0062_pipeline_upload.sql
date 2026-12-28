-- Lists from Excel (28 Dec 2026, the owner: "a basic format of the Excel for students, and for college HODs or
-- placement officers; downloadable; they fill it and upload it; then outbound calling"): the People page offers a
-- Students sheet and a Colleges sheet to download, takes each back in its own box, and keeps who came from a sheet
-- waiting until the team presses Start calling (dashboard/pipeline_upload.py). Each upload is kept as a record.
--
--   pipeline_people.source 'upload'; ready_to_call: from a sheet, not called yet (Start calling opens the first call);
--   role: a college contact's role (hod / placement_officer / principal), '' for a student or one not given.
--   pipeline_uploads: who uploaded which sheet, when, and what came of it.

ALTER TABLE pipeline_people DROP CONSTRAINT pipeline_people_source_check;
ALTER TABLE pipeline_people
    ADD CONSTRAINT pipeline_people_source_check CHECK (source IN ('call', 'team', 'upload')),
    ADD COLUMN ready_to_call boolean NOT NULL DEFAULT false,
    ADD COLUMN role text NOT NULL DEFAULT '' CHECK (role IN ('', 'hod', 'placement_officer', 'principal'));
CREATE INDEX pipeline_people_ready ON pipeline_people (workspace_id, kind) WHERE ready_to_call;

CREATE TABLE pipeline_uploads (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    sheet         text NOT NULL CHECK (sheet IN ('students', 'colleges')),
    filename      text NOT NULL DEFAULT '' CHECK (length(filename) <= 160),
    rows          integer NOT NULL DEFAULT 0,
    added         integer NOT NULL DEFAULT 0,
    skipped       jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(skipped) = 'array'),
    uploaded_by   uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX pipeline_uploads_by_ws ON pipeline_uploads (workspace_id, created_at DESC);
ALTER TABLE pipeline_uploads ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_uploads FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_uploads USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_uploads FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_uploads TO callvilo_dashboard;
