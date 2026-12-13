-- Phase 8a/8b: emails sent once, rent reminders, and a number whose rent is unpaid stops answering.
--
--   notices_sent          one row per email that must go out once (a rent reminder, the daily summary):
--                         claim_notice() adds it before sending, unclaim_notice() takes it back if the
--                         send failed, so the next look tries again.
--   phone_numbers.rent_stopped_at
--                         set at 6 PM India time on a number's rent date when its rent is still unpaid:
--                         callers then hear the busy line (as with no credit), and the number is up for an
--                         admin to release or keep. Cleared by itself when the rent is paid (the trigger
--                         below: a top-up's rent run moves rent_paid_until on).
--   rent_coming(...)      rent dates in the next p_within days that the balance does not cover (the
--                         reminders: 7, 3 and 1 days before; an owner whose balance covers it is not told)
--   stop_unpaid_numbers(...)  first takes any rent the balance covers (charge_number_rent, so a number is
--                         never stopped just because the agent's daily rent run comes later in the day),
--                         then stops each number still unpaid past 6 PM on its rent date.
--   rent_stopped()        every stopped number
--   summary_waiting()     what waits for us in every workspace (open number requests, stopped numbers,
--                         unfinished orders), for the daily summary to ALERT_EMAIL
--
-- A number with no rent date (ours, set up by hand) is never charged, so never reminded or stopped.
-- The dashboard calls these only with credits on (CREDITS=1). Only adds.

CREATE TABLE notices_sent (
    key      text PRIMARY KEY CHECK (length(key) BETWEEN 3 AND 200),
    sent_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE notices_sent ENABLE ROW LEVEL SECURITY;
ALTER TABLE notices_sent FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_notices ON notices_sent FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

CREATE FUNCTION claim_notice(p_key text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    INSERT INTO notices_sent (key) VALUES (p_key) ON CONFLICT DO NOTHING;
    RETURN FOUND;
END $$;

CREATE FUNCTION unclaim_notice(p_key text)
RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ DELETE FROM notices_sent WHERE key = p_key $$;

-- Notices older than 120 days can never be claimed again (their dates are long past).
CREATE FUNCTION prune_notices()
RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ WITH gone AS (DELETE FROM notices_sent WHERE sent_at < now() - interval '120 days' RETURNING 1)
      SELECT count(*) FROM gone $$;

ALTER TABLE phone_numbers ADD COLUMN rent_stopped_at timestamptz;

CREATE FUNCTION rent_paid_restarts()
RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.rent_stopped_at IS NOT NULL AND NEW.rent_paid_until IS DISTINCT FROM OLD.rent_paid_until
       AND NEW.rent_due_since IS NULL THEN
        NEW.rent_stopped_at := NULL;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER rent_paid_restarts BEFORE UPDATE OF rent_paid_until, rent_due_since ON phone_numbers
    FOR EACH ROW EXECUTE FUNCTION rent_paid_restarts();

-- The owner of a workspace (the first one), for the emails.
CREATE FUNCTION workspace_owner(p_ws uuid, OUT email text, OUT name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT u.email, u.name FROM memberships m JOIN users u ON u.id = m.user_id
      WHERE m.workspace_id = p_ws AND m.role = 'owner' ORDER BY m.created_at LIMIT 1 $$;
REVOKE ALL ON FUNCTION workspace_owner(uuid) FROM PUBLIC;

CREATE FUNCTION rent_coming(p_today date, p_within integer, p_default_rent integer)
RETURNS TABLE (number_id uuid, workspace_id uuid, workspace text, e164 text, employee text, rent_date date,
               days_left integer, rent_paise integer, balance_paise bigint, owner_email text, owner_name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT p.id, p.workspace_id, w.name, p.e164, coalesce(e.name, ''), p.rent_paid_until,
           (p.rent_paid_until - p_today)::integer,
           CASE WHEN p.monthly_rent_paise > 0 THEN p.monthly_rent_paise ELSE p_default_rent END,
           b.balance, o.email, o.name
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id
    LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id
    CROSS JOIN LATERAL (SELECT coalesce(sum(l.amount_paise), 0)::bigint AS balance
                        FROM credit_ledger l WHERE l.workspace_id = p.workspace_id) b
    CROSS JOIN LATERAL workspace_owner(p.workspace_id) o
    WHERE p.status = 'active' AND w.status = 'active' AND p.rent_paid_until IS NOT NULL
      AND p.rent_stopped_at IS NULL AND p.rent_due_since IS NULL
      AND p.rent_paid_until BETWEEN p_today AND p_today + p_within
      AND b.balance < CASE WHEN p.monthly_rent_paise > 0 THEN p.monthly_rent_paise ELSE p_default_rent END
    ORDER BY p.rent_paid_until, p.e164
$$;

CREATE FUNCTION stop_unpaid_numbers(p_now timestamptz, p_default_rent integer, p_stop_at time DEFAULT '18:00')
RETURNS TABLE (number_id uuid, workspace_id uuid, workspace text, e164 text, employee text, rent_date date,
               rent_paise integer, balance_paise bigint, owner_email text, owner_name text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    today date := (p_now AT TIME ZONE 'Asia/Kolkata')::date;
    ws uuid;
BEGIN
    IF p_now IS NULL OR p_default_rent IS NULL OR p_default_rent < 0 THEN
        RAISE EXCEPTION 'stop_unpaid_numbers needs a time and a rent of 0 or more';
    END IF;
    FOR ws IN SELECT DISTINCT p.workspace_id FROM phone_numbers p
              WHERE p.status = 'active' AND p.rent_paid_until IS NOT NULL AND p.rent_stopped_at IS NULL
                AND ((p.rent_paid_until + p_stop_at) AT TIME ZONE 'Asia/Kolkata') <= p_now
    LOOP
        PERFORM charge_number_rent(today, p_default_rent, ws);
    END LOOP;
    RETURN QUERY
    WITH stopped AS (
        UPDATE phone_numbers p SET rent_stopped_at = p_now
        FROM workspaces w
        WHERE w.id = p.workspace_id AND w.status = 'active'
          AND p.status = 'active' AND p.rent_paid_until IS NOT NULL AND p.rent_stopped_at IS NULL
          AND ((p.rent_paid_until + p_stop_at) AT TIME ZONE 'Asia/Kolkata') <= p_now
        RETURNING p.id, p.workspace_id, w.name, p.e164, p.employee_id, p.rent_paid_until, p.monthly_rent_paise
    )
    SELECT s.id, s.workspace_id, s.name, s.e164, coalesce(e.name, ''), s.rent_paid_until,
           CASE WHEN s.monthly_rent_paise > 0 THEN s.monthly_rent_paise ELSE p_default_rent END,
           (SELECT coalesce(sum(l.amount_paise), 0)::bigint FROM credit_ledger l WHERE l.workspace_id = s.workspace_id),
           o.email, o.name
    FROM stopped s
    LEFT JOIN employees e ON e.workspace_id = s.workspace_id AND e.id = s.employee_id
    CROSS JOIN LATERAL workspace_owner(s.workspace_id) o
    ORDER BY s.rent_paid_until, s.e164;
END $$;

CREATE FUNCTION rent_stopped()
RETURNS TABLE (workspace text, e164 text, rent_date date, stopped_at timestamptz, vobiz_billing_date date)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT w.name, p.e164, p.rent_paid_until, p.rent_stopped_at, p.vobiz_billing_date
    FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id
    WHERE p.status = 'active' AND p.rent_stopped_at IS NOT NULL
    ORDER BY p.rent_stopped_at
$$;

-- The daily summary to ALERT_EMAIL (8a): what waits for us across every workspace. Names and counts
-- only: no caller, no lead, no words.
CREATE FUNCTION summary_waiting()
RETURNS TABLE (kind text, workspace text, what text, since timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT 'request', w.name, e.name, r.created_at
    FROM number_requests r JOIN workspaces w ON w.id = r.workspace_id
    JOIN employees e ON e.workspace_id = r.workspace_id AND e.id = r.employee_id
    WHERE r.status = 'open'
    UNION ALL
    SELECT 'stopped', w.name, p.e164, p.rent_stopped_at
    FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id
    WHERE p.status = 'active' AND p.rent_stopped_at IS NOT NULL
    UNION ALL
    SELECT 'order', w.name, o.e164 || ' ' || o.status || coalesce(' (' || nullif(o.held_reason, '') || ')', ''), o.created_at
    FROM number_orders o JOIN workspaces w ON w.id = o.workspace_id
    WHERE o.status IN ('paid', 'held', 'buying', 'bought')
    ORDER BY 1, 4
$$;

REVOKE ALL ON FUNCTION summary_waiting() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION summary_waiting() TO callvilo_dashboard;

REVOKE ALL ON FUNCTION claim_notice(text), unclaim_notice(text), prune_notices(), rent_coming(date, integer, integer),
    stop_unpaid_numbers(timestamptz, integer, time), rent_stopped() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_notice(text), unclaim_notice(text), prune_notices(), rent_coming(date, integer, integer),
    stop_unpaid_numbers(timestamptz, integer, time), rent_stopped() TO callvilo_dashboard;
