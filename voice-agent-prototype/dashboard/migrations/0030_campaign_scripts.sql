-- Phase 10b: what a campaign's calls say and aim for, and practising them from the browser.
--
--   campaigns.script        the owner's script (voice_agent/campaign_script.py Script.as_json): the goal,
--                           what the calls are about, the opening, questions, answers to concerns, rules,
--                           how long a call may be, and its language. {} until saved: the page shows the
--                           kind's starting script.
--   test_calls.campaign     a practice call of a campaign: {"script": ..., "contact": {"name", "related_on",
--                           "fields"}}, frozen when it starts, as the employee's draft is. NULL: an
--                           ordinary test call. The agent opens it as it will open the campaign's calls.
--   test_calls.campaign_id  which campaign it practised (its page lists them); kept NULL when the
--                           campaign is deleted.
--   test_call_claim         returns campaign too (dropped and made again: its columns changed).
--
-- Only adds (the function is the same but for its new column).

ALTER TABLE campaigns ADD COLUMN script jsonb NOT NULL DEFAULT '{}'
    CHECK (jsonb_typeof(script) = 'object' AND octet_length(script::text) <= 20000);

ALTER TABLE test_calls ADD COLUMN campaign jsonb
    CHECK (campaign IS NULL OR (jsonb_typeof(campaign) = 'object' AND octet_length(campaign::text) <= 30000));
ALTER TABLE test_calls ADD COLUMN campaign_id uuid;
ALTER TABLE test_calls ADD FOREIGN KEY (workspace_id, campaign_id) REFERENCES campaigns (workspace_id, id)
    ON DELETE SET NULL (campaign_id);
CREATE INDEX test_calls_campaign ON test_calls (campaign_id, created_at DESC) WHERE campaign_id IS NOT NULL;

DROP FUNCTION test_call_claim(bytea);
CREATE FUNCTION test_call_claim(hash bytea)
RETURNS TABLE (id uuid, workspace_id uuid, employee_id uuid, max_seconds integer, settings jsonb,
               system_prompt text, fact_ids uuid[], greeting_clip text, campaign jsonb)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE test_calls t SET claimed_at = now()
    FROM workspaces w
    WHERE t.token_hash = hash AND t.claimed_at IS NULL AND t.expires_at > now()
      AND w.id = t.workspace_id AND w.status = 'active'
    RETURNING t.id, t.workspace_id, t.employee_id, t.max_seconds, t.settings, t.system_prompt, t.fact_ids,
              t.greeting_clip, t.campaign
$$;
REVOKE ALL ON FUNCTION test_call_claim(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION test_call_claim(bytea) TO callvilo_agent;
