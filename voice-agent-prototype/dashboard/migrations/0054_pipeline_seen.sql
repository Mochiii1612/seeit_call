-- The Pipeline's bell (27 Dec 2026, the Pipeline redesign, phase 1): when each person last looked at its
-- notifications, so the bell counts only what is new to them.
--   pipeline_seen   one row per person per workspace: seen_at moves on when they press "Mark all as read"

CREATE TABLE pipeline_seen (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    seen_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);

ALTER TABLE pipeline_seen ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_seen FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_seen USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_seen FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_seen TO callvilo_dashboard;
