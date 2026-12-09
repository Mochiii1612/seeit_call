-- 0007: what each call used, for "Cost of this call" on the Conversation page.
--
--   usage_log   gains the calls' rows, written by the agent with the call (CALLS_TO_PG=1,
--               voice_agent/call_records.py), one per part of the call and model:
--                 call_line     the line's billed minutes            (billed_minutes)
--                 call_stt      audio sent to speech recognition     (audio_seconds)
--                 call_tts      characters sent to the TTS           (characters)
--                 call_llm      the replies' LLM requests            (input, cached and output tokens)
--                 call_details  the post-call notes' request         (the same)
--               `estimated` marks a row with an estimate in it (an LLM reply stopped before the
--               provider counted it; see voice_agent/call_cost.py). Usage, not money: the page
--               prices it with voice_agent/assets/rates.json when it is shown.
--               A call's rows go with the call (90-day retention, prune_call_data). The daily
--               limit on AI actions (dashboard/usage.py) counts only the dashboard's own kinds.
--
-- Only adds: the rows written before this are unchanged (call_id NULL, the new columns 0).

ALTER TABLE usage_log
    ADD COLUMN call_id        uuid,
    ADD COLUMN cached_tokens  integer NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0),
    ADD COLUMN audio_seconds  numeric(9, 2) NOT NULL DEFAULT 0 CHECK (audio_seconds >= 0),
    ADD COLUMN billed_minutes numeric(8, 2) NOT NULL DEFAULT 0 CHECK (billed_minutes >= 0),
    ADD COLUMN estimated      boolean NOT NULL DEFAULT false,
    ADD FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE CASCADE;

ALTER TABLE usage_log DROP CONSTRAINT usage_log_kind_check;
ALTER TABLE usage_log ADD CONSTRAINT usage_log_kind_check CHECK (
    kind IN ('facts', 'draft', 'rewrite', 'greeting')
    OR (kind IN ('call_line', 'call_stt', 'call_tts', 'call_llm', 'call_details') AND call_id IS NOT NULL));

CREATE INDEX usage_log_call ON usage_log (call_id) WHERE call_id IS NOT NULL;

-- The agent writes a call's usage with the call; it reads none of it back.
GRANT INSERT ON usage_log TO callvilo_agent;
-- Retention deletes a call's usage with the call (the owner runs prune_call_data).
CREATE POLICY owner_prunes ON usage_log FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
