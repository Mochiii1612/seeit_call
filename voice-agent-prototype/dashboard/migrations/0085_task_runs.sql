-- Phase 2c-2, Stage A: task_runs, a tenant's record of ATTEMPTS by background workers: the dialer placing a call, the low-credit
-- email going out, the Calendar adding an event. One row per attempt that has FINISHED (a claim, a schedule or a pass is not an
-- attempt; nothing is written while one is under way), with how it ended, in words a business can read.
--
-- It records attempts, not what became of the business operation: whether the call was answered, the owner read the email or the
-- event stayed in the calendar is the domain's own record (outbound_calls, calls, pipeline_call_outcomes, leads, calendar_connections),
-- which stays the source of truth and is never copied here.
--
-- Stage A makes the table and the machinery to fill it (dashboard/task_runs.py, TASK_RUNS); no worker writes to it yet.
--
-- Security, as for every tenant table:
--   * row-level security is enabled and FORCED; the policies admit only the current workspace
--   * the dashboard role may INSERT and SELECT; the agent role has no grant at all; nobody is granted UPDATE, DELETE or TRUNCATE
--   * workspace_id is not null, and capability_id must be one of the six tenant-relevant capabilities listed below: a platform-only
--     worker (wallets, the loss guard, retention, routing, ...) cannot be stored here at all, so its history can never reach a business
--   * what a row may say is small and fixed (a status, a category from a closed list, a short sentence the recorder builds); the CHECKs
--     refuse a seven-digit run, '@', '://' and secret-looking words, as a second wall behind the recorder's own cleaning
--   * no phone number, email address, provider message or event id has a column; the subject is a row id
--   * a row is unique per (workspace, capability, dedupe key): writing the same attempt twice is a no-op
--
-- Retention: prune_task_runs() deletes rows finished more than 90 days ago, in every workspace, and nothing else. It takes no argument,
-- so nothing can ask it to delete more than retention allows. It runs inside the existing daily notices block, in a section of its own.
--
-- Additive only. Hand-run rollback: docs/TASK_RUNS_ROLLBACK.sql.

CREATE TABLE task_runs (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    capability_id  text NOT NULL CONSTRAINT task_runs_capability_allowed CHECK (capability_id IN (
                       'worker.dialer', 'schedule.callback_at_agreed_time', 'schedule.visit_reminder', 'schedule.pipeline_follow_ups',
                       'worker.low_credit_emails', 'worker.google_calendar')),
    subject_kind   text NOT NULL CHECK (subject_kind IN ('outbound_call', 'lead', 'workspace', 'credit_alert')),
    subject_id     uuid,                                   -- the row the attempt was about; no foreign key, so history outlives it
    attempt_no     smallint CHECK (attempt_no BETWEEN 1 AND 100),
    scheduled_for  timestamptz,                            -- when the work was DUE, so a late attempt shows; NULL when nothing was scheduled
    started_at     timestamptz NOT NULL,
    finished_at    timestamptz NOT NULL,
    duration_ms    integer NOT NULL DEFAULT 0 CHECK (duration_ms BETWEEN 0 AND 3600000),
    status         text NOT NULL CHECK (status IN ('succeeded', 'failed', 'timed_out', 'skipped', 'cancelled')),
    error_category text CHECK (error_category IN ('refused', 'unclear', 'timeout', 'provider_error', 'token_revoked',
                                                  'no_recipient', 'send_failed', 'internal_error')),
    result_summary text CHECK (length(result_summary) <= 200
                               AND result_summary !~ '[0-9]{7,}'
                               AND result_summary !~ '@'
                               AND result_summary !~ '://'
                               AND result_summary !~* '(api.?key|secret|token|password|bearer|authorization|sk-)'),
    error_detail   text CHECK (length(error_detail) <= 500
                               AND error_detail !~ '[0-9]{7,}'
                               AND error_detail !~ '@'
                               AND error_detail !~ '://'
                               AND error_detail !~* '(api.?key|secret|token|password|bearer|authorization|sk-)'),
    dedupe_key     text NOT NULL CHECK (dedupe_key ~ '^[A-Za-z0-9:_.-]{1,120}$'),
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (finished_at >= started_at),
    CHECK ((status = 'succeeded') = (error_category IS NULL)),     -- a success has no error category; every other outcome says why
    CHECK (status <> 'succeeded' OR error_detail IS NULL),
    UNIQUE (workspace_id, capability_id, dedupe_key)
);
CREATE INDEX task_runs_workspace ON task_runs (workspace_id, finished_at DESC);
CREATE INDEX task_runs_capability ON task_runs (workspace_id, capability_id, finished_at DESC);
CREATE INDEX task_runs_subject ON task_runs (workspace_id, subject_kind, subject_id) WHERE subject_id IS NOT NULL;
CREATE INDEX task_runs_age ON task_runs (finished_at);                -- for the daily prune, across workspaces

ALTER TABLE task_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE task_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY task_runs_read ON task_runs FOR SELECT USING (workspace_id = app_workspace());
CREATE POLICY task_runs_add ON task_runs FOR INSERT WITH CHECK (workspace_id = app_workspace());
-- The owner role runs prune_task_runs() (SECURITY DEFINER) and no one else: row-level security is forced on the owner too.
CREATE POLICY task_runs_owner_read ON task_runs FOR SELECT TO callvilo_owner USING (true);
CREATE POLICY task_runs_owner_prune ON task_runs FOR DELETE TO callvilo_owner USING (true);

-- Exactly INSERT and SELECT for the dashboard; nothing for the agent; nothing for PUBLIC.
GRANT INSERT, SELECT ON task_runs TO callvilo_dashboard;

CREATE FUNCTION prune_task_runs()
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    gone bigint;
BEGIN
    WITH deleted AS (DELETE FROM public.task_runs WHERE finished_at < now() - interval '90 days' RETURNING 1)
    SELECT count(*) INTO gone FROM deleted;
    RETURN gone;
END $$;
REVOKE ALL ON FUNCTION prune_task_runs() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION prune_task_runs() TO callvilo_dashboard;
