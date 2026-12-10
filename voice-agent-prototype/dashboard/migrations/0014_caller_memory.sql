-- 0014: a returning caller's earlier calls and leads, looked up by their number on every call
-- (voice_agent/caller_memory.py, CALLER_MEMORY). The agent already reads calls and leads; these
-- indexes keep the look-up to a few rows however many calls a workspace has.
CREATE INDEX calls_caller ON calls (workspace_id, from_number, started_at DESC);
CREATE INDEX leads_caller ON leads (workspace_id, caller_number, created_at DESC);
