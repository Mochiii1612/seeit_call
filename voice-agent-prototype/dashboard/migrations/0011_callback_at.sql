-- 0011: when the team is to call a lead back, for the dashboard's Calendar.
--
--   leads.callback_at   the date and time the caller agreed for the callback (or visit), worked
--                       out after the call from what they said ("tomorrow evening" -> 18:00 the
--                       next day; voice_agent/details.py, CALLBACK); NULL when no time was agreed,
--                       for leads from before 10 Dec 2026, and with CALLBACK_TIMES=off.
--
-- Added before the agent that writes it restarts: until then it inserts without the column.

ALTER TABLE leads ADD COLUMN callback_at timestamptz;
CREATE INDEX leads_callback_at ON leads (workspace_id, callback_at) WHERE callback_at IS NOT NULL;
