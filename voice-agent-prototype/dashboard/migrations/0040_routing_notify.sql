-- Who answers a number changes for the very next call (17 Dec 2026).
--
-- The agent keeps each number's answer in memory (voice_agent/routing.py) and refreshed it about
-- every 45 s, so a number moved to another employee, or an employee paused, resumed or published,
-- was heard up to a minute late: on 17 Dec a call 20 s after a move still reached the old employee.
-- Now every such change, made by any route (the dashboard, ./deploy.sh assign-number, by hand),
-- sends NOTIFY callvilo_routing with the number, when its transaction commits; the agent LISTENs
-- and looks that number up again at once. The minute's refresh stays, in case a notice is missed.
--
--   phone_numbers  a number added, removed, moved, paused, stopped for rent: that number
--   employees      paused, resumed, archived, or a new version live: each of its numbers
--
-- The payload is the number only (E.164), which every role of ours may see. Only adds.

CREATE FUNCTION notify_routing_number() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        PERFORM pg_notify('callvilo_routing', OLD.e164);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') AND (TG_OP = 'INSERT' OR NEW.e164 IS DISTINCT FROM OLD.e164) THEN
        PERFORM pg_notify('callvilo_routing', NEW.e164);
    END IF;
    RETURN NULL;
END
$$;

CREATE TRIGGER phone_numbers_routing AFTER INSERT OR DELETE OR UPDATE OF e164, employee_id, status, rent_stopped_at
    ON phone_numbers FOR EACH ROW EXECUTE FUNCTION notify_routing_number();

CREATE FUNCTION notify_routing_employee() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status OR NEW.live_version_id IS DISTINCT FROM OLD.live_version_id THEN
        PERFORM pg_notify('callvilo_routing', p.e164) FROM phone_numbers p
        WHERE p.workspace_id = NEW.workspace_id AND p.employee_id = NEW.id;
    END IF;
    RETURN NULL;
END
$$;

CREATE TRIGGER employees_routing AFTER UPDATE OF status, live_version_id
    ON employees FOR EACH ROW EXECUTE FUNCTION notify_routing_employee();

REVOKE ALL ON FUNCTION notify_routing_number() FROM PUBLIC;
REVOKE ALL ON FUNCTION notify_routing_employee() FROM PUBLIC;
