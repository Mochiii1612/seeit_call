-- Onboarding (dashboard/onboarding.py): a signed-in user with no workspace names their
-- business and city, which makes the workspace and its owner (them).
--
-- The dashboard may now INSERT a workspace, but only the one its transaction is for: the
-- new id is set as app.workspace_id first (db.new_workspace), and this policy refuses any
-- other id. The owner's membership goes in through members_write, under the same check.

GRANT INSERT ON workspaces TO callvilo_dashboard;

CREATE POLICY workspace_create ON workspaces FOR INSERT
    WITH CHECK (id = app_workspace());
