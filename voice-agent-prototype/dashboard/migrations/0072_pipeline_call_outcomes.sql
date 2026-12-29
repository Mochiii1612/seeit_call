-- Call outcomes (29 Dec 2026, the Live Campaign Monitor's phase 2; dashboard/pipeline_outcomes.py). One row per
-- Pipeline call: every try the AI makes (answered or not) and every call a person makes to us.
--   status     what happened on the line: talked, short (picked up, under 30 s or nobody spoke), no_answer, busy,
--              invalid (the number doesn't exist), failed (the call couldn't be placed)
--   outcome    the one word the team reads: interested, not_interested, needs_counselling, fee_enquiry,
--              brochure_requested, callback_requested, wrong_number, short_call, no_answer, busy, failed,
--              invalid_number. auto_outcome: what Callvilo decided; outcome differs once the team corrects it
--   tags       the other things the call had (a fee question on an interested call), same words
--   intent, interest_level, questions, follow_up, next_action: from the call's details (as the AI wrote them) and
--              the to-dos the call opened
-- One row per call (call_id) and per unanswered try (outbound_id, attempt): written again, nothing doubles.
-- outbound_calls.hangup_cause: what Vobiz said when a try ended unanswered (raw, for the record).
-- outbound_hangup_why: outbound_hangup with the reason Vobiz gave; a number that doesn't exist isn't tried again.
ALTER TABLE outbound_calls ADD COLUMN hangup_cause text NOT NULL DEFAULT '' CHECK (length(hangup_cause) <= 120);

CREATE TABLE pipeline_call_outcomes (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    person_id         uuid NOT NULL,
    run_id            uuid REFERENCES pipeline_runs ON DELETE SET NULL,
    task_id           uuid REFERENCES pipeline_tasks ON DELETE SET NULL,
    outbound_id       uuid REFERENCES outbound_calls ON DELETE SET NULL,
    call_id           uuid,
    attempt           smallint NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 10),
    direction         text NOT NULL CHECK (direction IN ('outbound', 'inbound')),
    step              text NOT NULL DEFAULT '' CHECK (length(step) <= 40),
    started_at        timestamptz NOT NULL DEFAULT now(),
    ended_at          timestamptz,
    duration_s        integer CHECK (duration_s >= 0),
    status            text NOT NULL CHECK (status IN ('talked', 'short', 'no_answer', 'busy', 'invalid', 'failed')),
    outcome           text NOT NULL,
    auto_outcome      text NOT NULL,
    tags              text[] NOT NULL DEFAULT '{}',
    summary           text NOT NULL DEFAULT '' CHECK (length(summary) <= 1000),
    intent            text NOT NULL DEFAULT '' CHECK (length(intent) <= 200),
    interest_level    text NOT NULL DEFAULT '' CHECK (length(interest_level) <= 40),
    questions         text NOT NULL DEFAULT '' CHECK (length(questions) <= 400),
    follow_up         text NOT NULL DEFAULT '' CHECK (length(follow_up) <= 400),
    next_action       text NOT NULL DEFAULT '' CHECK (length(next_action) <= 300),
    hangup_cause      text NOT NULL DEFAULT '' CHECK (length(hangup_cause) <= 120),
    corrected_by_name text NOT NULL DEFAULT '' CHECK (length(corrected_by_name) <= 120),
    corrected_at      timestamptz,
    correction_note   text NOT NULL DEFAULT '' CHECK (length(correction_note) <= 300),
    created_at        timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id),
    CHECK (outcome IN ('interested', 'not_interested', 'needs_counselling', 'fee_enquiry', 'brochure_requested',
                       'callback_requested', 'wrong_number', 'short_call', 'no_answer', 'busy', 'failed',
                       'invalid_number')),
    CHECK (auto_outcome IN ('interested', 'not_interested', 'needs_counselling', 'fee_enquiry', 'brochure_requested',
                            'callback_requested', 'wrong_number', 'short_call', 'no_answer', 'busy', 'failed',
                            'invalid_number'))
);
CREATE UNIQUE INDEX pipeline_call_outcomes_call ON pipeline_call_outcomes (call_id) WHERE call_id IS NOT NULL;
CREATE UNIQUE INDEX pipeline_call_outcomes_try ON pipeline_call_outcomes (outbound_id, attempt)
    WHERE call_id IS NULL AND outbound_id IS NOT NULL;
CREATE INDEX pipeline_call_outcomes_person ON pipeline_call_outcomes (workspace_id, person_id, started_at DESC);
CREATE INDEX pipeline_call_outcomes_run ON pipeline_call_outcomes (run_id) WHERE run_id IS NOT NULL;

ALTER TABLE pipeline_call_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_call_outcomes FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_call_outcomes USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_call_outcomes FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON pipeline_call_outcomes TO callvilo_dashboard;

CREATE FUNCTION outbound_hangup_why(p_id uuid, p_why text, p_cause text, p_final boolean)
RETURNS TABLE (status text, workspace_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    ws uuid;
    now_status text;
BEGIN
    SELECT o.workspace_id INTO ws FROM outbound_calls o WHERE o.id = p_id AND o.status = 'calling'
        AND o.answered_at IS NULL;
    IF NOT FOUND THEN
        RETURN;  -- answered: the agent's record closes it; or already closed
    END IF;
    UPDATE outbound_calls SET hangup_cause = left(coalesce(p_cause, ''), 120) WHERE id = p_id;
    IF p_final THEN
        UPDATE outbound_calls SET status = 'gave_up', closed_at = now(), result = left(coalesce(p_why, ''), 200)
        WHERE id = p_id;
        now_status := 'gave_up';
    ELSE
        now_status := queue_retry_or_give_up(p_id, coalesce(nullif(p_why, ''), 'No answer'));
    END IF;
    RETURN QUERY SELECT now_status, ws;
END $$;
REVOKE ALL ON FUNCTION outbound_hangup_why(uuid, text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbound_hangup_why(uuid, text, text, boolean) TO callvilo_dashboard;
