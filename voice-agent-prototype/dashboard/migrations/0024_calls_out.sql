-- Phase 9b: the callback queue. Nothing here dials: placing the calls is 9c.
--
--   callout_settings   per workspace: whether its AI employee calls back the callers who asked for a
--                      call back (off until the owner turns it on), and when it may: the hours (inside
--                      9 AM to 8:30 PM, so a call of up to 10 minutes ends by 9 PM), the days, how many
--                      tries and how far apart.
--   outbound_calls     one call the AI is to make: to whom, why (purpose 'callback'), when it is due,
--                      and the consent it rests on: the caller's own call in which they asked for a
--                      call back (consent_call_id, consent_at, consent_said). queued -> calling -> done
--                      or gave_up; cancelled at any point before it is placed.
--   do_not_call        numbers a workspace must never call: a caller who asked not to be called again
--                      (source 'caller', noted by the agent after the call) or one added by the team.
--                      Kept until the team removes it, so the request is honoured after the call's own
--                      record is gone (90 days).
--
-- Triggers, so no path can skip them:
--   queue_callback       a new lead whose outcome is call_back joins the queue, if callbacks are on, its
--                        number is a phone number and not on the list. A second request from the same
--                        number while one is waiting moves that one to the newer time instead.
--   lead_done_cancels    a lead marked done (the team called them themselves) takes its call off the queue.
--   do_not_call_cancels  a number put on the list takes its waiting calls off the queue.
-- Turning callbacks off leaves the queue as it is (paused); leads from before callbacks were on never
-- join it: those callers were told the team would call.
--
--   prune_outbound_calls()   finished calls older than 90 days go (with the calls they came from).
--
-- Only adds.

CREATE TABLE callout_settings (
    workspace_id   uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
    callbacks_on   boolean NOT NULL DEFAULT false,
    on_since       timestamptz,
    from_time      time NOT NULL DEFAULT '10:00' CHECK (from_time >= '09:00'),
    to_time        time NOT NULL DEFAULT '19:00' CHECK (to_time <= '20:30'),
    days           smallint[] NOT NULL DEFAULT '{1,2,3,4,5,6}'
                   CHECK (cardinality(days) BETWEEN 1 AND 7 AND days <@ '{1,2,3,4,5,6,7}'::smallint[]),
    max_attempts   smallint NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 3),
    retry_gap_min  smallint NOT NULL DEFAULT 120 CHECK (retry_gap_min BETWEEN 30 AND 1440),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    updated_by     uuid REFERENCES users ON DELETE SET NULL,
    CHECK (to_time - from_time >= interval '1 hour'),
    CHECK (callbacks_on = (on_since IS NOT NULL))
);

CREATE TABLE do_not_call (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    number        text NOT NULL CHECK (number ~ '^\+[1-9][0-9]{7,14}$'),
    source        text NOT NULL CHECK (source IN ('caller', 'team')),
    call_id       uuid REFERENCES calls ON DELETE SET NULL,
    added_by      uuid REFERENCES users ON DELETE SET NULL,
    added_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, number)
);

CREATE TABLE outbound_calls (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    lead_id          uuid REFERENCES leads ON DELETE SET NULL,
    employee_id      uuid,
    to_number        text NOT NULL CHECK (to_number ~ '^\+[1-9][0-9]{7,14}$'),
    purpose          text NOT NULL DEFAULT 'callback' CHECK (purpose IN ('callback')),
    status           text NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'calling', 'done', 'gave_up', 'cancelled')),
    due_at           timestamptz NOT NULL,
    attempts         smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    last_try_at      timestamptz,
    consent_call_id  uuid REFERENCES calls ON DELETE SET NULL,
    consent_at       timestamptz NOT NULL,
    consent_said     text NOT NULL DEFAULT '' CHECK (length(consent_said) <= 200),
    result           text NOT NULL DEFAULT '' CHECK (length(result) <= 200),
    created_at       timestamptz NOT NULL DEFAULT now(),
    closed_at        timestamptz,
    closed_by        uuid REFERENCES users ON DELETE SET NULL,
    CHECK ((status IN ('queued', 'calling')) = (closed_at IS NULL))
);
CREATE UNIQUE INDEX outbound_calls_one_per_lead ON outbound_calls (lead_id, purpose) WHERE lead_id IS NOT NULL;
CREATE UNIQUE INDEX outbound_calls_one_waiting ON outbound_calls (workspace_id, to_number, purpose)
    WHERE status IN ('queued', 'calling');
CREATE INDEX outbound_calls_due ON outbound_calls (due_at) WHERE status = 'queued';
CREATE INDEX outbound_calls_workspace ON outbound_calls (workspace_id, created_at DESC);

ALTER TABLE callout_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE callout_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON callout_settings USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON callout_settings FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON callout_settings TO callvilo_dashboard;

ALTER TABLE do_not_call ENABLE ROW LEVEL SECURITY;
ALTER TABLE do_not_call FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON do_not_call USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON do_not_call FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, DELETE ON do_not_call TO callvilo_dashboard;
GRANT SELECT, INSERT ON do_not_call TO callvilo_agent;

ALTER TABLE outbound_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbound_calls FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON outbound_calls USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_queues ON outbound_calls FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, UPDATE ON outbound_calls TO callvilo_dashboard;

CREATE FUNCTION queue_callback()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    started timestamptz;
    said text := left(coalesce(NEW.fields->>'callback_time', ''), 200);
BEGIN
    IF NEW.outcome <> 'call_back' OR NEW.call_id IS NULL OR NEW.done
       OR NEW.caller_number !~ '^\+[1-9][0-9]{7,14}$' THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM callout_settings s WHERE s.workspace_id = NEW.workspace_id AND s.callbacks_on) THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = NEW.workspace_id AND d.number = NEW.caller_number) THEN
        RETURN NULL;
    END IF;
    SELECT c.started_at INTO started FROM calls c WHERE c.id = NEW.call_id;
    UPDATE outbound_calls SET lead_id = NEW.id, employee_id = NEW.employee_id,
           due_at = coalesce(NEW.callback_at, now()), consent_call_id = NEW.call_id,
           consent_at = coalesce(started, now()), consent_said = said
    WHERE workspace_id = NEW.workspace_id AND to_number = NEW.caller_number AND purpose = 'callback'
      AND status = 'queued';
    IF FOUND THEN
        RETURN NULL;
    END IF;
    INSERT INTO outbound_calls (workspace_id, lead_id, employee_id, to_number, purpose, due_at,
                                consent_call_id, consent_at, consent_said)
    VALUES (NEW.workspace_id, NEW.id, NEW.employee_id, NEW.caller_number, 'callback',
            coalesce(NEW.callback_at, now()), NEW.call_id, coalesce(started, now()), said)
    ON CONFLICT DO NOTHING;  -- one already being called: that call is the callback
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION queue_callback() FROM PUBLIC;
CREATE TRIGGER queue_callback AFTER INSERT ON leads FOR EACH ROW EXECUTE FUNCTION queue_callback();

CREATE FUNCTION lead_done_cancels()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.done AND NOT OLD.done THEN
        UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), closed_by = NEW.done_by,
               result = 'Marked done by your team'
        WHERE lead_id = NEW.id AND status = 'queued';
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION lead_done_cancels() FROM PUBLIC;
CREATE TRIGGER lead_done_cancels AFTER UPDATE OF done ON leads FOR EACH ROW EXECUTE FUNCTION lead_done_cancels();

CREATE FUNCTION do_not_call_cancels()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), closed_by = NEW.added_by,
           result = CASE WHEN NEW.source = 'caller' THEN 'They asked not to be called again'
                         ELSE 'Put on the do-not-call list' END
    WHERE workspace_id = NEW.workspace_id AND to_number = NEW.number AND status = 'queued';
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION do_not_call_cancels() FROM PUBLIC;
CREATE TRIGGER do_not_call_cancels AFTER INSERT ON do_not_call FOR EACH ROW EXECUTE FUNCTION do_not_call_cancels();

CREATE FUNCTION prune_outbound_calls()
RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ WITH gone AS (DELETE FROM outbound_calls WHERE closed_at < now() - interval '90 days' RETURNING 1)
      SELECT count(*) FROM gone $$;
REVOKE ALL ON FUNCTION prune_outbound_calls() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION prune_outbound_calls() TO callvilo_dashboard;
