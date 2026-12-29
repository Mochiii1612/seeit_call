-- Team WhatsApp updates (29 Dec 2026, the Live Campaign Monitor's phase 5; dashboard/pipeline_team_updates.py).
-- Reports on the calling to the team's own WhatsApp numbers, from the records only. WhatsApp's business API can't
-- post into groups: each update goes to each chosen member's phone as one approved message (a UTILITY template).
--   pipeline_team_settings  per workspace: on, who gets them (members), which triggers, every how many people a
--                           progress report, the daily summary's time; since: when they were switched on (nothing
--                           that happened before is reported)
--   pipeline_team_updates   every update to every member: what set it off and its key (written once: a restart or a
--                           second dashboard never sends one twice), the text, and what WhatsApp said of it (the
--                           status webhook moves it on, as for the other messages)
CREATE TABLE pipeline_team_settings (
    workspace_id     uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
    on_              boolean NOT NULL DEFAULT false,
    recipients       uuid[] NOT NULL DEFAULT '{}' CHECK (cardinality(recipients) <= 5),
    on_start         boolean NOT NULL DEFAULT true,
    every_n          integer NOT NULL DEFAULT 25 CHECK (every_n BETWEEN 0 AND 1000),
    on_booking       boolean NOT NULL DEFAULT true,
    on_hot_lead      boolean NOT NULL DEFAULT true,
    on_pause         boolean NOT NULL DEFAULT true,
    on_held          boolean NOT NULL DEFAULT true,
    on_end           boolean NOT NULL DEFAULT true,
    daily_at         time,
    since            timestamptz,
    updated_by_name  text NOT NULL DEFAULT '' CHECK (length(updated_by_name) <= 120),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pipeline_team_updates (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    run_id        uuid REFERENCES pipeline_runs ON DELETE SET NULL,
    trigger       text NOT NULL CHECK (trigger IN ('started', 'progress', 'booking', 'hot_lead', 'paused', 'held',
                                                   'completed', 'stopped', 'daily', 'test')),
    key           text NOT NULL CHECK (length(key) <= 200),
    user_id       uuid REFERENCES users ON DELETE SET NULL,
    phone         text NOT NULL CHECK (phone ~ '^\+[1-9][0-9]{6,14}$'),
    headline      text NOT NULL DEFAULT '' CHECK (length(headline) <= 300),
    body          text NOT NULL DEFAULT '' CHECK (length(body) <= 1500),
    wamid         text NOT NULL DEFAULT '' CHECK (length(wamid) <= 200),
    status        text NOT NULL DEFAULT 'sending' CHECK (status IN ('sending', 'sent', 'delivered', 'read', 'failed')),
    error         text NOT NULL DEFAULT '' CHECK (length(error) <= 300),
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX pipeline_team_updates_once ON pipeline_team_updates (workspace_id, trigger, key, phone);
CREATE INDEX pipeline_team_updates_recent ON pipeline_team_updates (workspace_id, created_at DESC);
CREATE INDEX pipeline_team_updates_wamid ON pipeline_team_updates (wamid) WHERE wamid <> '';

ALTER TABLE pipeline_team_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_team_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_team_settings USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_team_settings FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON pipeline_team_settings TO callvilo_dashboard;

ALTER TABLE pipeline_team_updates ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_team_updates FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_team_updates USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_team_updates FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON pipeline_team_updates TO callvilo_dashboard;

-- The workspaces whose team updates are on, for the worker (it runs without a signed-in user).
CREATE FUNCTION pipeline_team_workspaces()
RETURNS TABLE (workspace_id uuid) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.workspace_id FROM pipeline_team_settings s JOIN workspaces w ON w.id = s.workspace_id
    WHERE s.on_ AND w.pipeline AND w.status = 'active' AND cardinality(s.recipients) > 0;
$$;
REVOKE ALL ON FUNCTION pipeline_team_workspaces() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_team_workspaces() TO callvilo_dashboard;
