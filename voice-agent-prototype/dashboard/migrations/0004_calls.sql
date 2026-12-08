-- 0004, Phase 2: calls into the dashboard.
--
--   facts             the id a fact had in its employee's facts.json (fact_key, "pa-01"), where
--                     it came from (source_note) and its place in the list (position): a store
--                     moved into Postgres keeps its facts' names and order, which the prompt uses
--   calls, leads      outcome: one of the values the post-call request returns (voice_agent/details.py)
--   activity_log      append-only: who did what in a workspace, for its owner (the Activity page)
--   callvilo_agent    the phone agent: reads its employees, writes calls and what came of them.
--                     It finds which workspace a dialled number belongs to through number_route(),
--                     and nothing else across workspaces.
--   prune_call_data   calls, transcripts, leads and unanswered questions older than N days (90)

ALTER TABLE facts
    ADD COLUMN fact_key     text NOT NULL DEFAULT '' CHECK (length(fact_key) <= 40),
    ADD COLUMN source_note  text NOT NULL DEFAULT '',
    ADD COLUMN position     integer NOT NULL DEFAULT 0;

ALTER TABLE calls ADD CONSTRAINT calls_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number'));
ALTER TABLE leads ADD CONSTRAINT leads_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number'));
CREATE INDEX leads_created ON leads (workspace_id, created_at DESC);
CREATE INDEX calls_created ON calls (created_at);

-- ------------------------------------------------------------------ the activity log

CREATE TABLE activity_log (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    user_id       uuid REFERENCES users ON DELETE SET NULL,
    actor         text NOT NULL DEFAULT '',  -- who, as shown then: kept if the user goes
    action        text NOT NULL CHECK (action ~ '^[a-z][a-z_.]{0,39}$'),
    target        text NOT NULL DEFAULT '',  -- what it was done to, e.g. a lead's name
    before        text NOT NULL DEFAULT '',  -- a short summary of what changed, if anything did
    after         text NOT NULL DEFAULT '',
    ip            inet,
    at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX activity_log_workspace ON activity_log (workspace_id, at DESC);

-- Nobody edits history: no role may change a row (not even the table's owner), and the
-- dashboard may only add and read them. Rows go only with their workspace.
CREATE FUNCTION activity_log_frozen() RETURNS trigger LANGUAGE plpgsql
AS $$ BEGIN RAISE EXCEPTION 'activity_log is append-only'; END $$;
CREATE TRIGGER activity_log_no_update BEFORE UPDATE ON activity_log
    FOR EACH ROW EXECUTE FUNCTION activity_log_frozen();

ALTER TABLE activity_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE activity_log FORCE ROW LEVEL SECURITY;
CREATE POLICY activity_read ON activity_log FOR SELECT USING (workspace_id = app_workspace());
CREATE POLICY activity_add ON activity_log FOR INSERT WITH CHECK (workspace_id = app_workspace());
GRANT SELECT, INSERT ON activity_log TO callvilo_dashboard;

-- ------------------------------------------------------------------ the phone agent

-- What it reads to answer (ROUTING=db) and writes after each call (CALLS_TO_PG=1). Row-level
-- security keeps it to the workspace its transaction names, like the dashboard.
GRANT SELECT ON workspaces, employees, employee_versions, employee_fields, facts, phone_numbers TO callvilo_agent;
GRANT SELECT, INSERT ON calls, transcript_turns, leads, unanswered_questions TO callvilo_agent;

-- The agent's one look across workspaces: whose is the number that was dialled. Runs as the
-- tables' owner, which may read these three tables whole for it (the policies below); the
-- agent itself may only call it.
CREATE POLICY owner_routes ON phone_numbers FOR SELECT TO callvilo_owner USING (true);
CREATE POLICY owner_routes ON employees FOR SELECT TO callvilo_owner USING (true);
CREATE POLICY owner_routes ON workspaces FOR SELECT TO callvilo_owner USING (true);

CREATE FUNCTION number_route(dialled text)
RETURNS TABLE (workspace_id uuid, phone_number_id uuid, employee_id uuid, version_id uuid, employee_status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT p.workspace_id, p.id, p.employee_id, e.live_version_id, coalesce(e.status, '')
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id
    LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id
    WHERE p.e164 = dialled AND p.status = 'active' AND w.status = 'active'
$$;
REVOKE ALL ON FUNCTION number_route(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION number_route(text) TO callvilo_agent;

-- ------------------------------------------------------------------ retention

-- Callers' words and details are kept for keep_days (90, as the agent's own call history),
-- then deleted with everything made from them. Called by the agent once a day.
CREATE POLICY owner_prunes ON calls FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
CREATE POLICY owner_prunes ON leads FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
CREATE POLICY owner_prunes ON unanswered_questions FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
CREATE POLICY owner_prunes ON transcript_turns FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

CREATE FUNCTION prune_call_data(keep_days integer)
RETURNS TABLE (calls_deleted bigint, leads_deleted bigint, questions_deleted bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE cutoff timestamptz;
BEGIN
    IF keep_days IS NULL OR keep_days < 30 THEN
        RAISE EXCEPTION 'keep_days must be at least 30';
    END IF;
    cutoff := now() - make_interval(days => keep_days);
    WITH gone AS (DELETE FROM leads l WHERE l.created_at < cutoff RETURNING 1) SELECT count(*) INTO leads_deleted FROM gone;
    WITH gone AS (DELETE FROM unanswered_questions u WHERE u.created_at < cutoff RETURNING 1)
        SELECT count(*) INTO questions_deleted FROM gone;
    -- Their transcript turns go with them (ON DELETE CASCADE).
    WITH gone AS (DELETE FROM calls c WHERE c.started_at < cutoff RETURNING 1) SELECT count(*) INTO calls_deleted FROM gone;
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION prune_call_data(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION prune_call_data(integer) TO callvilo_agent;
