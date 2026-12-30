-- The backfill 0078 meant to do (30 Dec 2026, AI Employee 2.0 phase 5). knowledge_sources forces row-level
-- security, so 0078's plain UPDATE, run as the owner role on the server, saw no rows (on a test database the
-- superuser runs it and it worked). Here each workspace is set in turn, as in 0041. Only documents uploaded
-- before 0078 was applied count as approved; one uploaded since waits for its owner as intended.
DO $$
DECLARE
    ws uuid;
    before timestamptz := (SELECT applied_at FROM schema_migrations WHERE name = '0078_documents.sql');
BEGIN
    FOR ws IN SELECT id FROM workspaces LOOP
        PERFORM set_config('app.workspace_id', ws::text, true);
        UPDATE knowledge_sources SET approved_at = coalesce(fetched_at, created_at)
         WHERE workspace_id = ws AND kind = 'file' AND approved_at IS NULL AND created_at < before;
    END LOOP;
    PERFORM set_config('app.workspace_id', '', true);
END $$;
