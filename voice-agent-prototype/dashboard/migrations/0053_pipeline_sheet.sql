-- The Pipeline, part 5 (26 Dec 2026, the MayInKrish pilot): the lists in a live Google Sheet (dashboard/pipeline_sheet.py).
--
--   pipeline_sheets   one per workspace: the Google account that connected, the sheet Callvilo made in its Drive
--                     (scope drive.file: Callvilo sees only the files it made), the refresh token (sealed with AES-GCM
--                     under CALLVILO_SECRET, bound to the workspace, as calendar_connections' is), whether the sheet
--                     shows full phone numbers (the owner's choice when connecting: who chose it and when), the state
--                     ('connected' / 'broken', and why), and what was last written (rows_hash: a sync writes only
--                     when the lists changed).
--
-- Only adds.

CREATE TABLE pipeline_sheets (
    workspace_id     uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
    google_email     text NOT NULL DEFAULT '' CHECK (length(google_email) <= 254),
    spreadsheet_id   text NOT NULL DEFAULT '' CHECK (length(spreadsheet_id) <= 200),
    refresh_token    bytea NOT NULL,
    full_numbers     boolean NOT NULL DEFAULT false,
    full_numbers_by  uuid REFERENCES users ON DELETE SET NULL,
    full_numbers_at  timestamptz,
    status           text NOT NULL DEFAULT 'connected' CHECK (status IN ('connected', 'broken')),
    problem          text NOT NULL DEFAULT '' CHECK (length(problem) <= 300),
    connected_by     uuid REFERENCES users ON DELETE SET NULL,
    connected_at     timestamptz NOT NULL DEFAULT now(),
    synced_at        timestamptz,
    rows_hash        text NOT NULL DEFAULT '',
    CHECK (full_numbers = (full_numbers_at IS NOT NULL))
);

ALTER TABLE pipeline_sheets ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_sheets FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_sheets USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_sheets FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_sheets TO callvilo_dashboard;

-- The workspaces whose sheet is synced: the Pipeline on, active, a connected sheet.
CREATE FUNCTION pipeline_sheet_workspaces()
RETURNS TABLE (workspace_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT s.workspace_id FROM pipeline_sheets s
    JOIN workspaces w ON w.id = s.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE s.status = 'connected' AND s.spreadsheet_id <> ''
    ORDER BY s.synced_at NULLS FIRST
$$;
REVOKE ALL ON FUNCTION pipeline_sheet_workspaces() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_sheet_workspaces() TO callvilo_dashboard;
