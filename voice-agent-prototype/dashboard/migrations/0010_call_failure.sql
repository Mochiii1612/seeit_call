-- 0010: calls that failed because a paid service stopped serving the phone agent.
--
--   calls.failure   what stopped it, e.g. "Sarvam credit exhausted" or "Sarvam API key refused"
--                   (voice_agent/failures.py); '' for every other call. The agent plays the
--                   call-back line and ends such a call. Home shows "Calls are failing: ..." in
--                   red while the workspace's latest call has one (dashboard/leads.py, failing).
--
-- Added before the agent that writes it restarts: until then it inserts without the column,
-- and the default applies.

ALTER TABLE calls ADD COLUMN failure text NOT NULL DEFAULT '' CHECK (length(failure) <= 80);
