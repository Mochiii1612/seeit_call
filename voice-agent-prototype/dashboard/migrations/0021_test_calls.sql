-- Hire flow v2, part 7c: talking to an employee from the browser before it goes live, or before
-- its changes are published (TEST_CALLS).
--
--   test_calls         one browser test call: the employee as it was when the call was started
--                      (its draft: settings, prompt, facts and greeting, frozen like a version),
--                      a one-use token for the agent (only its SHA-256 is kept), and when the
--                      call ended, how long it was and what was said
--   test_call_claim    the agent's way in: the token's call, once, before it expires. The agent
--                      knows no workspace until then, as with number_route()
--   test_call_end      the agent's way out: how long it was, why it ended, the transcript
--   prune_test_calls   test calls older than 7 days go, transcript and all (run by the agent's
--                      retention task, voice_agent/call_records.py)
--
-- Test calls are not calls: nothing is written to calls, leads or Performance, and nothing is
-- recorded. Only adds.

CREATE TABLE test_calls (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL,
    employee_id    uuid NOT NULL,
    started_by     uuid REFERENCES users ON DELETE SET NULL,
    token_hash     bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    expires_at     timestamptz NOT NULL,
    claimed_at     timestamptz,
    max_seconds    integer NOT NULL CHECK (max_seconds BETWEEN 1 AND 600),
    settings       jsonb NOT NULL,
    system_prompt  text NOT NULL,
    fact_ids       uuid[] NOT NULL DEFAULT '{}',
    greeting_clip  text NOT NULL DEFAULT '',
    ended_at       timestamptz,
    seconds        integer CHECK (seconds >= 0),
    end_reason     text NOT NULL DEFAULT '' CHECK (length(end_reason) <= 200),
    -- {"turns": [{"caller": ..., "agent": ...}], "noted": [{"label": ..., "value": ...}]}
    transcript     jsonb NOT NULL DEFAULT '{}' CHECK (octet_length(transcript::text) <= 200000),
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX test_calls_workspace ON test_calls (workspace_id, created_at DESC);
CREATE INDEX test_calls_employee ON test_calls (employee_id, created_at DESC);

ALTER TABLE test_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE test_calls FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON test_calls USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
-- The functions below run as the table's owner, which the policy above would also hold to its
-- (unset) workspace: they find a call by its token or id, before any workspace is known.
CREATE POLICY owner_test_calls ON test_calls FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON test_calls TO callvilo_dashboard;

-- The token's call, claimed: once, and only before it expires. Nothing for a token that is
-- unknown, used or expired (the agent refuses the socket).
CREATE FUNCTION test_call_claim(hash bytea)
RETURNS TABLE (id uuid, workspace_id uuid, employee_id uuid, max_seconds integer, settings jsonb,
               system_prompt text, fact_ids uuid[], greeting_clip text)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE test_calls t SET claimed_at = now()
    FROM workspaces w
    WHERE t.token_hash = hash AND t.claimed_at IS NULL AND t.expires_at > now()
      AND w.id = t.workspace_id AND w.status = 'active'
    RETURNING t.id, t.workspace_id, t.employee_id, t.max_seconds, t.settings, t.system_prompt, t.fact_ids,
              t.greeting_clip
$$;
REVOKE ALL ON FUNCTION test_call_claim(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION test_call_claim(bytea) TO callvilo_agent;

-- The call's end, written once.
CREATE FUNCTION test_call_end(call uuid, secs integer, reason text, said jsonb)
RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH ended AS (
        UPDATE test_calls SET ended_at = now(), seconds = greatest(secs, 0), end_reason = left(reason, 200),
                              transcript = said
        WHERE id = call AND claimed_at IS NOT NULL AND ended_at IS NULL
        RETURNING 1)
    SELECT EXISTS (SELECT 1 FROM ended)
$$;
REVOKE ALL ON FUNCTION test_call_end(uuid, integer, text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION test_call_end(uuid, integer, text, jsonb) TO callvilo_agent;

-- Test calls are kept for 7 days, then deleted with what was said. Returns how many went.
CREATE FUNCTION prune_test_calls()
RETURNS integer
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH gone AS (DELETE FROM test_calls WHERE created_at < now() - interval '7 days' RETURNING 1)
    SELECT count(*)::integer FROM gone
$$;
REVOKE ALL ON FUNCTION prune_test_calls() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION prune_test_calls() TO callvilo_agent;
