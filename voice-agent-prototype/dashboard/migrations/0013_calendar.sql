-- 0013: Google Calendar. The owner connects their Google account in Settings; Callvilo makes a
-- "Callvilo" calendar in it, reads when the owner is busy, and adds each agreed callback or
-- visit there as an event (dashboard/gcal.py). With BOOKING=1 the agent offers callers only
-- the times that are free (voice_agent/booking.py).
--
--   calendar_connections   one per workspace: the Google account, the Callvilo calendar's id,
--                          and the refresh token, sealed with AES-GCM under a key derived from
--                          CALLVILO_SECRET (never stored plain; the agent cannot read it).
--                          status 'broken': Google refused the token (disconnected in Google,
--                          or 7 days passed while the app is in Testing): Settings says reconnect.
--   calendar_busy          when the owner is busy, from Google's free/busy, for the next
--                          SYNC_DAYS days: replaced every few minutes by the dashboard. The
--                          agent reads it (it never talks to Google itself).
--   employees.booking      the hours an employee may book in: {"on", "days", "start", "end",
--                          "slot", "ahead", "notice"}; {} means the defaults. Live: not part of
--                          a version, so a change needs no publish, and does not touch updated_at.
--   leads.calendar_*       whether the lead's callback_at is on Google Calendar yet: '' not
--                          yet, 'added' (calendar_event_id is the event), 'failed' after
--                          three tries. Leads from before the connection are left alone.
--
-- Only adds, so the running agent and dashboard are unaffected until they restart.

CREATE TABLE calendar_connections (
    workspace_id   uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
    google_email   text NOT NULL DEFAULT '',
    calendar_id    text NOT NULL DEFAULT '',
    refresh_token  bytea NOT NULL,
    status         text NOT NULL DEFAULT 'connected' CHECK (status IN ('connected', 'broken')),
    problem        text NOT NULL DEFAULT '',
    connected_by   uuid REFERENCES users ON DELETE SET NULL,
    connected_at   timestamptz NOT NULL DEFAULT now(),
    synced_at      timestamptz
);

CREATE TABLE calendar_busy (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    starts_at     timestamptz NOT NULL,
    ends_at       timestamptz NOT NULL,
    CHECK (ends_at > starts_at)
);
CREATE INDEX calendar_busy_when ON calendar_busy (workspace_id, starts_at);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['calendar_connections', 'calendar_busy'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY workspace_isolation ON %I USING (workspace_id = app_workspace()) '
                   'WITH CHECK (workspace_id = app_workspace())', t);
  END LOOP;
END $$;

ALTER TABLE employees ADD COLUMN booking jsonb NOT NULL DEFAULT '{}';
-- Changing only the booking hours does not touch updated_at, so the employee is not shown as
-- having unpublished changes (they are not part of a version). Any other change does, as before.
CREATE FUNCTION touch_employee() RETURNS trigger LANGUAGE plpgsql
AS $$
BEGIN
    IF (to_jsonb(NEW) - 'booking' - 'updated_at') IS DISTINCT FROM (to_jsonb(OLD) - 'booking' - 'updated_at')
       OR NEW.booking IS NOT DISTINCT FROM OLD.booking THEN
        NEW.updated_at := now();
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER employees_touch ON employees;
CREATE TRIGGER employees_touch BEFORE UPDATE ON employees FOR EACH ROW EXECUTE FUNCTION touch_employee();

ALTER TABLE leads ADD COLUMN calendar_state text NOT NULL DEFAULT ''
    CHECK (calendar_state IN ('', 'added', 'failed'));
ALTER TABLE leads ADD COLUMN calendar_event_id text NOT NULL DEFAULT '';
ALTER TABLE leads ADD COLUMN calendar_tries smallint NOT NULL DEFAULT 0;

GRANT SELECT, INSERT, UPDATE, DELETE ON calendar_connections TO callvilo_dashboard;
GRANT SELECT, INSERT, DELETE ON calendar_busy TO callvilo_dashboard;
-- The agent: whether the calendar is connected and fresh, and the busy times. Never the token.
GRANT SELECT (workspace_id, status, synced_at) ON calendar_connections TO callvilo_agent;
GRANT SELECT ON calendar_busy TO callvilo_agent;

-- The workspaces with a connected calendar, for the dashboard's sync, which then works in
-- each one under row-level security like any page.
CREATE POLICY owner_lists ON calendar_connections FOR SELECT TO callvilo_owner USING (true);
CREATE FUNCTION calendar_workspaces() RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT workspace_id FROM calendar_connections WHERE status = 'connected' ORDER BY workspace_id $$;
REVOKE ALL ON FUNCTION calendar_workspaces() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION calendar_workspaces() TO callvilo_dashboard;
