-- Phase 2b of the runtime and tools plan: a record of what the phone agent's actions actually did.
--
-- action_runs holds ONE ROW PER FINISHED ACTION (completion only: there is no "running" row and no live state to
-- update). Today it is written by the phone agent, after the call's own record has committed, for the actions that
-- run inside a call: the web search the model asked for, the goal checklist refresh, the post-call notes and
-- recordings, the call record itself, and the exit when a paid service has stopped. Workers and scheduled
-- actions are Phase 2c; the dashboard's history view is Phase 2d.
--
-- What a row may hold is deliberately small and fixed. No search query, snippet, transcript, caller number, email,
-- address, key, provider message or exception text ever goes in: a status, a category from a closed list, a count
-- or a timing in a templated sentence. The agent builds the sentences from allow-listed facts
-- (voice_agent/action_tracking.py); the CHECKs below are the database's own refusal, so a changed or broken agent
-- still cannot store more.
--
-- Isolation and integrity, the same way as every tenant table:
--   * row-level security is enabled and FORCED; the policies admit only the current workspace
--   * composite foreign keys tie a row to a call and an employee of ITS OWN workspace
--   * append-only by privilege: the agent may INSERT, the dashboard may SELECT, nobody is granted UPDATE or DELETE
--   * a row lives exactly as long as its call: deleting a call (the 90-day retention, the 7-day test-call prune)
--     deletes its rows through the foreign key. Referential actions run without the table's policies, so no
--     delete privilege or prune function is needed (and none is added).
--
-- Additive only (the agent keeps running while a push migrates). Hand-run rollback: docs/ACTION_RUNS_ROLLBACK.sql.

CREATE TABLE action_runs (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL,
    employee_id    uuid,                                  -- NULL once the employee is deleted (the run stays with its call)
    call_id        uuid NOT NULL,
    -- the id of a capability in voice_agent/capabilities (the same shape the registry enforces); the agent checks it
    -- against the registry, and test_action_tracking_agent.py fails if one is not there
    capability_id  text NOT NULL CHECK (capability_id ~ '^[a-z_]+(\.[a-z0-9_]+){1,3}$' AND length(capability_id) <= 80),
    correlation_id uuid NOT NULL,                         -- the outbound queue row for a call we placed, else the call's id
    status         text NOT NULL CHECK (status IN ('succeeded', 'failed', 'timed_out', 'skipped', 'cancelled')),
    error_category text CHECK (error_category IN ('validation_rejected', 'budget_exhausted', 'no_provider', 'timeout',
                                                  'provider_error', 'no_results', 'caller_interrupted',
                                                  'internal_error', 'no_clip', 'not_completed')),
    turn_no        integer CHECK (turn_no BETWEEN 0 AND 10000),
    duration_ms    integer CHECK (duration_ms BETWEEN 0 AND 3600000),
    result_summary text CHECK (length(result_summary) <= 200
                               AND result_summary !~ '[0-9]{7,}'            -- no phone number
                               AND result_summary !~ '@'                    -- no email
                               AND result_summary !~ '://'                  -- no address
                               AND result_summary !~* '(api.?key|secret|token|password|bearer|authorization|sk-)'),
    error_detail   text CHECK (length(error_detail) <= 500
                               AND error_detail !~ '[0-9]{7,}'
                               AND error_detail !~ '@'
                               AND error_detail !~ '://'
                               AND error_detail !~* '(api.?key|secret|token|password|bearer|authorization|sk-)'),
    started_at     timestamptz NOT NULL,
    finished_at    timestamptz NOT NULL,
    dedupe_key     text NOT NULL CHECK (dedupe_key ~ '^[A-Za-z0-9:_.-]{1,120}$'),
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (finished_at >= started_at),
    -- a run that succeeded has no error category; every other outcome says why
    CHECK ((status = 'succeeded') = (error_category IS NULL)),
    -- an error sentence belongs to a run that did not succeed
    CHECK (status <> 'succeeded' OR error_detail IS NULL),
    -- a second write of the same run is a no-op (the writer inserts ON CONFLICT DO NOTHING)
    UNIQUE (workspace_id, capability_id, dedupe_key),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id)
);
CREATE INDEX action_runs_employee ON action_runs (workspace_id, employee_id, finished_at DESC);
CREATE INDEX action_runs_call ON action_runs (workspace_id, call_id);
CREATE INDEX action_runs_capability ON action_runs (workspace_id, capability_id, finished_at DESC);

ALTER TABLE action_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE action_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY action_runs_read ON action_runs FOR SELECT USING (workspace_id = app_workspace());
CREATE POLICY action_runs_add ON action_runs FOR INSERT WITH CHECK (workspace_id = app_workspace());

-- No UPDATE or DELETE grant or policy for anyone, and none for PUBLIC.
GRANT INSERT ON action_runs TO callvilo_agent;
GRANT SELECT ON action_runs TO callvilo_dashboard;
