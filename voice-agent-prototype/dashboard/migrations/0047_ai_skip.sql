-- Numbers the AI doesn't answer (22 Dec 2026): Settings > "Numbers the AI doesn't answer" (dashboard/ai_skip.py).
--
-- One list per workspace, for calls and WhatsApp both. Everyone else, any new number included, is answered
-- as before.
--   WhatsApp  a chat with one of these numbers gets no AI reply; it is left for the team
--             (dashboard/whatsapp_brain.py). The messages still arrive and show as usual.
--   Calls     a call from one of these numbers to any of the workspace's numbers is refused before it is
--             answered: Vobiz plays busy and bills nothing (exotel_app.py, voice_agent/skip_list.py).

CREATE TABLE ai_skip_numbers (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    number        text NOT NULL CHECK (number ~ '^\+[1-9][0-9]{7,14}$'),
    note          text NOT NULL DEFAULT '' CHECK (length(note) <= 60),
    added_by      uuid REFERENCES users ON DELETE SET NULL,
    added_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, number)
);

ALTER TABLE ai_skip_numbers ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_skip_numbers FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON ai_skip_numbers USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON ai_skip_numbers FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, DELETE ON ai_skip_numbers TO callvilo_dashboard;

-- The agent knows only the dialled number when a call arrives, not its workspace: this gives that
-- workspace's list for an active number, and nothing else.
CREATE FUNCTION ai_skip_list(dialled text) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT s.number FROM ai_skip_numbers s
    JOIN phone_numbers p ON p.workspace_id = s.workspace_id
    WHERE p.e164 = dialled AND p.status = 'active'
$$;
REVOKE ALL ON FUNCTION ai_skip_list(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ai_skip_list(text) TO callvilo_agent;
