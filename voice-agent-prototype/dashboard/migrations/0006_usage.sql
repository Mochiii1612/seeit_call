-- 0006, Phase 3: what the hire flow spends on paid APIs, per workspace.
--
--   usage_log    one row per paid request the dashboard makes for a workspace: the assistant
--                (Sarvam's chat API: facts, a drafted job, a rewritten script) and greeting
--                recordings (Bulbul). With its tokens or characters, so a day's cost can be
--                worked out; the daily limit (ASSISTANT_DAILY_LIMIT) counts these rows.
--                Append-only, like activity_log; rows go only with their workspace.
--
-- Only adds: the running agent never reads it.

CREATE TABLE usage_log (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id   uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    user_id        uuid REFERENCES users ON DELETE SET NULL,
    kind           text NOT NULL CHECK (kind IN ('facts', 'draft', 'rewrite', 'greeting')),
    model          text NOT NULL DEFAULT '' CHECK (length(model) <= 60),
    input_tokens   integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens  integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    characters     integer NOT NULL DEFAULT 0 CHECK (characters >= 0),
    ok             boolean NOT NULL,
    at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX usage_log_workspace ON usage_log (workspace_id, at DESC);

CREATE FUNCTION usage_log_frozen() RETURNS trigger LANGUAGE plpgsql
AS $$ BEGIN RAISE EXCEPTION 'usage_log is append-only'; END $$;
CREATE TRIGGER usage_log_no_update BEFORE UPDATE ON usage_log
    FOR EACH ROW EXECUTE FUNCTION usage_log_frozen();

ALTER TABLE usage_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE usage_log FORCE ROW LEVEL SECURITY;
CREATE POLICY usage_read ON usage_log FOR SELECT USING (workspace_id = app_workspace());
CREATE POLICY usage_add ON usage_log FOR INSERT WITH CHECK (workspace_id = app_workspace());
GRANT SELECT, INSERT ON usage_log TO callvilo_dashboard;
