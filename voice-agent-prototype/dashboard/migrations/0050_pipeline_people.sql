-- The Pipeline, part 2 (26 Dec 2026, the MayInKrish pilot): every caller sorted into a list, with a timeline and
-- to-dos (dashboard/pipeline.py, the Pipeline pages).
--
--   workspaces.pipeline_since  calls from then on are sorted (set when the Pipeline is switched on; earlier calls are not)
--   workspaces.pilot_numbers   the pilot's test numbers: while it has any, only these may be added by hand, sent
--                              WhatsApp messages or called by the AI (the next parts); empty means no pilot limit
--   pipeline_people   one per phone number per workspace: a student or a college HOD, the list they are on
--                     (segment), what they said about themselves, and their overall summary
--   pipeline_events   their timeline: each call, message, resume and change, with a one-line summary; a call is
--                     sorted once (pipeline_events.call_id is unique), so this is also what has been sorted
--   pipeline_tasks    to-dos: the team's (call back about the fee, confirm a meeting) and the AI's (send the
--                     brochure, call again tomorrow), each open, done or cancelled, at most one open of a kind a person

ALTER TABLE workspaces ADD COLUMN pipeline_since timestamptz;
UPDATE workspaces SET pipeline_since = now() WHERE pipeline;
ALTER TABLE workspaces ADD COLUMN pilot_numbers text[] NOT NULL DEFAULT '{}'
    CHECK (cardinality(pilot_numbers) <= 50);

ALTER TABLE pipeline_batches ADD CONSTRAINT pipeline_batches_workspace_id_id_key UNIQUE (workspace_id, id);

CREATE TABLE pipeline_people (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    phone            text NOT NULL CHECK (phone ~ '^\+[1-9][0-9]{7,14}$'),
    name             text NOT NULL DEFAULT '' CHECK (length(name) <= 120),
    kind             text NOT NULL DEFAULT 'student' CHECK (kind IN ('student', 'hod')),
    segment          text NOT NULL DEFAULT 'new' CHECK (segment IN (
                         'new', 'call_again', 'waiting_reply', 'interested', 'resume_received', 'enrolled', 'no',
                         'no_response', 'hod_yes', 'hod_meeting', 'hod_no', 'wrong_number')),
    college          text NOT NULL DEFAULT '' CHECK (length(college) <= 160),
    branch           text NOT NULL DEFAULT '' CHECK (length(branch) <= 120),
    year_of_passing  text NOT NULL DEFAULT '' CHECK (length(year_of_passing) <= 20),
    interest         text NOT NULL DEFAULT '' CHECK (length(interest) <= 160),
    whatsapp_ok      boolean,
    fields           jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(fields) = 'object'),
    batch_id         uuid,
    resume_path      text NOT NULL DEFAULT '' CHECK (length(resume_path) <= 300),
    resume_at        timestamptz,
    summary          text NOT NULL DEFAULT '' CHECK (length(summary) <= 1200),
    no_contact       boolean NOT NULL DEFAULT false,
    source           text NOT NULL DEFAULT 'call' CHECK (source IN ('call', 'team')),
    last_call_at     timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, phone),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, batch_id) REFERENCES pipeline_batches (workspace_id, id) ON DELETE SET NULL (batch_id)
);
CREATE INDEX pipeline_people_by_segment ON pipeline_people (workspace_id, segment, updated_at DESC);

CREATE TABLE pipeline_events (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    person_id     uuid,
    at            timestamptz NOT NULL DEFAULT now(),
    kind          text NOT NULL CHECK (kind IN ('call', 'whatsapp', 'resume', 'rule', 'team', 'skipped')),
    summary       text NOT NULL DEFAULT '' CHECK (length(summary) <= 600),
    actor         text NOT NULL DEFAULT 'AI' CHECK (length(actor) <= 120),
    call_id       uuid UNIQUE,
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id),
    CHECK (person_id IS NOT NULL OR kind = 'skipped')
);
CREATE INDEX pipeline_events_by_person ON pipeline_events (workspace_id, person_id, at DESC);
CREATE INDEX pipeline_events_by_time ON pipeline_events (workspace_id, at DESC);

CREATE TABLE pipeline_tasks (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    person_id     uuid NOT NULL,
    kind          text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_]{1,39}$'),
    title         text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    owner         text NOT NULL CHECK (owner IN ('ai', 'team')),
    due_at        timestamptz,
    status        text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
    result        text NOT NULL DEFAULT '' CHECK (length(result) <= 400),
    done_at       timestamptz,
    done_by       uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX pipeline_tasks_one_open ON pipeline_tasks (person_id, kind) WHERE status = 'open';
CREATE INDEX pipeline_tasks_open ON pipeline_tasks (workspace_id, status, due_at);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['pipeline_people', 'pipeline_events', 'pipeline_tasks'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY workspace_isolation ON %I USING (workspace_id = app_workspace())'
                       ' WITH CHECK (workspace_id = app_workspace())', t);
        EXECUTE format('CREATE POLICY owner_reads ON %I FOR ALL TO callvilo_owner USING (true) WITH CHECK (true)', t);
    END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_people TO callvilo_dashboard;
GRANT SELECT, INSERT ON pipeline_events TO callvilo_dashboard;
GRANT SELECT, INSERT, UPDATE ON pipeline_tasks TO callvilo_dashboard;

-- The calls the Pipeline has not sorted yet, oldest first, across the workspaces that have it on: the dashboard's
-- worker runs in no workspace, so it can't find them itself. Only ids: it sorts each inside its workspace.
CREATE FUNCTION pipeline_due_calls(p_limit integer)
RETURNS TABLE (workspace_id uuid, call_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT c.workspace_id, c.id FROM calls c
    JOIN workspaces w ON w.id = c.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE c.created_at >= coalesce(w.pipeline_since, now())
      AND NOT EXISTS (SELECT 1 FROM pipeline_events e WHERE e.call_id = c.id)
    ORDER BY c.created_at
    LIMIT greatest(1, least(coalesce(p_limit, 20), 200))
$$;
REVOKE ALL ON FUNCTION pipeline_due_calls(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_calls(integer) TO callvilo_dashboard;

-- The workspaces with the Pipeline on and an owner with an email, for the 9 AM summary.
CREATE FUNCTION pipeline_summary_owners()
RETURNS TABLE (workspace_id uuid, name text, email text, timezone text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT ON (w.id) w.id, w.name, u.email, w.timezone FROM workspaces w
    JOIN memberships m ON m.workspace_id = w.id AND m.role = 'owner'
    JOIN users u ON u.id = m.user_id AND coalesce(u.email, '') <> ''
    WHERE w.pipeline AND w.status = 'active'
    ORDER BY w.id, m.created_at
$$;
REVOKE ALL ON FUNCTION pipeline_summary_owners() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_summary_owners() TO callvilo_dashboard;
