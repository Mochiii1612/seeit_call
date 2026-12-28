-- The phone agent reads the workspace's calling hours (28 Dec 2026). On the owner's MayInKrish test call,
-- with the Google Calendar disconnected, the agent had no hours at all and agreed "tomorrow at 9 o'clock"
-- for the team's call back, though the team calls from 10 AM (callout_settings). Now, with no free times
-- from the calendar, it is told the calling hours and agrees a call back only inside them
-- (voice_agent/booking.py call_hours_note). Row-level security (workspace_isolation) still applies.
GRANT SELECT ON callout_settings TO callvilo_agent;
