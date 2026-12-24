-- Auto-release of a customer's unpaid number (24 Dec 2026; design: docs/NUMBER_RELEASE.md; dashboard/auto_release.py).
--
-- A number a customer buys (complete_number_order) now pays rent every 30 days, as Vobiz renews it: every
-- 30 days from the purchase time. The rent falls due 2 days before each renewal. Unpaid, the number keeps
-- answering until 6 hours before the renewal; then it is released (Vobiz's standard release: pending for 24 h,
-- cancellable, and no renewal is charged while pending). Paid within those 24 h: the release is cancelled and
-- the number is back, for the rent alone. After 24 h it is gone for good.
--
--   phone_numbers.rent_cycle_days  NULL: rent every calendar month (as before). 30: a bought number, its rent
--                                  every 30 days, lined up with Vobiz's renewals; only these are ever released
--                                  by themselves. Our own numbers (no rent date) never are.
--   phone_numbers.vobiz_renews_at  Vobiz's next renewal time (next_billing_date, a UTC time), as last read;
--                                  purchase time + 30 days until it is first read.
--   phone_numbers.release_sent_at  when the release went to Vobiz; NULL again if it was cancelled.
--
-- The rent is paid for a renewal when rent_paid_until (the next payment's date) is after the India date of
-- vobiz_renews_at. Only adds and replaces functions; no number has rent_cycle_days yet.

ALTER TABLE phone_numbers ADD COLUMN rent_cycle_days integer CHECK (rent_cycle_days IS NULL OR rent_cycle_days BETWEEN 1 AND 31);
ALTER TABLE phone_numbers ADD COLUMN vobiz_renews_at timestamptz;
ALTER TABLE phone_numbers ADD COLUMN release_sent_at timestamptz;

-- ------------------------------------------------------------------ rent: every rent_cycle_days, or every month

CREATE OR REPLACE FUNCTION charge_number_rent(today date, default_rent integer, only_workspace uuid DEFAULT NULL)
RETURNS TABLE (months_charged integer, numbers_due integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    n record;
    rent integer;
    balance bigint;
    tries integer;
    next_due date;
BEGIN
    months_charged := 0;
    numbers_due := 0;
    IF today IS NULL OR default_rent IS NULL OR default_rent < 0 THEN
        RAISE EXCEPTION 'charge_number_rent needs a date and a rent of 0 or more';
    END IF;
    FOR n IN SELECT p.id, p.workspace_id, p.e164, p.monthly_rent_paise, p.rent_paid_until, p.rent_due_since, p.rent_cycle_days
             FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id
             WHERE p.status = 'active' AND p.rent_paid_until IS NOT NULL AND p.rent_paid_until <= today
               AND (only_workspace IS NULL OR p.workspace_id = only_workspace)
             ORDER BY p.workspace_id, p.rent_paid_until, p.e164
             FOR UPDATE OF p
    LOOP
        rent := CASE WHEN n.monthly_rent_paise > 0 THEN n.monthly_rent_paise ELSE default_rent END;
        tries := 0;
        WHILE n.rent_paid_until <= today AND tries < 12 LOOP
            tries := tries + 1;
            next_due := CASE WHEN n.rent_cycle_days IS NOT NULL THEN n.rent_paid_until + n.rent_cycle_days
                             ELSE (n.rent_paid_until + interval '1 month')::date END;
            IF rent > 0 THEN
                PERFORM pg_advisory_xact_lock(hashtext('balance:' || n.workspace_id::text));
                SELECT coalesce(sum(amount_paise), 0) INTO balance FROM credit_ledger WHERE workspace_id = n.workspace_id;
                IF balance < rent THEN
                    UPDATE phone_numbers SET rent_due_since = coalesce(rent_due_since, n.rent_paid_until) WHERE id = n.id;
                    numbers_due := numbers_due + 1;
                    EXIT;
                END IF;
                -- clock_timestamp(): after a top-up made in the same transaction, in the ledger's order.
                INSERT INTO credit_ledger (workspace_id, kind, amount_paise, phone_number_id, rent_period, note, actor,
                                           created_at)
                    VALUES (n.workspace_id, 'number_rent', -rent, n.id, n.rent_paid_until,
                            'Rent for ' || (CASE WHEN n.e164 ~ '^\+91[0-9]{10}$'
                                                 THEN '+91 ' || substr(n.e164, 4, 5) || ' ' || substr(n.e164, 9)
                                                 ELSE n.e164 END) || ', ' || to_char(n.rent_paid_until, 'DD Mon YYYY') || ' to '
                            || to_char(next_due - 1, 'DD Mon YYYY'), 'rent', clock_timestamp())
                    ON CONFLICT (phone_number_id, rent_period) WHERE kind = 'number_rent' DO NOTHING;
                IF FOUND THEN
                    months_charged := months_charged + 1;
                END IF;
            END IF;
            n.rent_paid_until := next_due;
            UPDATE phone_numbers SET rent_paid_until = n.rent_paid_until, rent_due_since = NULL WHERE id = n.id;
        END LOOP;
    END LOOP;
    RETURN NEXT;
END $$;

-- A bought number: rent every 30 days, the next due 28 days from p_today (2 days before Vobiz's first renewal,
-- the purchase time + 30 days), which is taken as now() + 30 days until Vobiz's own time is read.
CREATE OR REPLACE FUNCTION complete_number_order(p_order uuid, p_app_id text, p_today date) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    o record;
    number_id uuid;
BEGIN
    SELECT * INTO o FROM number_orders WHERE id = p_order AND workspace_id = ws FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such order';
    END IF;
    IF o.status = 'assigned' THEN
        RETURN o.phone_number_id;
    END IF;
    IF o.status <> 'bought' THEN
        RAISE EXCEPTION 'order is %, not bought', o.status;
    END IF;
    INSERT INTO phone_numbers (workspace_id, e164, provider, provider_ref, employee_id, status, monthly_rent_paise,
                               rented_from, rent_paid_until, rent_cycle_days, vobiz_renews_at)
        VALUES (ws, o.e164, 'vobiz', left(coalesce(p_app_id, ''), 80), o.employee_id, 'active', o.monthly_price_paise,
                p_today, p_today + 28, 30, now() + interval '30 days')
        RETURNING id INTO number_id;
    UPDATE credit_ledger SET phone_number_id = number_id WHERE number_order_id = o.id AND kind = 'number_purchase';
    UPDATE number_orders SET status = 'assigned', phone_number_id = number_id, application_id = left(coalesce(p_app_id, ''), 80),
           error = '', held_reason = '', finished_at = now(), updated_at = now() WHERE id = o.id;
    RETURN number_id;
END $$;

-- ------------------------------------------------------------------ reminders and the 6 PM stop

-- As before, with each number's renewal time and cycle, so a bought number's reminder can give its release time.
DROP FUNCTION rent_coming(date, integer, integer);
CREATE FUNCTION rent_coming(p_today date, p_within integer, p_default_rent integer)
RETURNS TABLE (number_id uuid, workspace_id uuid, workspace text, e164 text, employee text, rent_date date,
               days_left integer, rent_paise integer, balance_paise bigint, owner_email text, owner_name text,
               rent_cycle_days integer, vobiz_renews_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT p.id, p.workspace_id, w.name, p.e164, coalesce(e.name, ''), p.rent_paid_until,
           (p.rent_paid_until - p_today)::integer,
           CASE WHEN p.monthly_rent_paise > 0 THEN p.monthly_rent_paise ELSE p_default_rent END,
           b.balance, o.email, o.name, p.rent_cycle_days, p.vobiz_renews_at
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id
    LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id
    CROSS JOIN LATERAL (SELECT coalesce(sum(l.amount_paise), 0)::bigint AS balance
                        FROM credit_ledger l WHERE l.workspace_id = p.workspace_id) b
    CROSS JOIN LATERAL workspace_owner(p.workspace_id) o
    WHERE p.status = 'active' AND w.status = 'active' AND p.rent_paid_until IS NOT NULL
      AND p.rent_stopped_at IS NULL AND p.rent_due_since IS NULL AND p.release_sent_at IS NULL
      AND p.rent_paid_until BETWEEN p_today AND p_today + p_within
      AND b.balance < CASE WHEN p.monthly_rent_paise > 0 THEN p.monthly_rent_paise ELSE p_default_rent END
    ORDER BY p.rent_paid_until, p.e164
$$;

-- The 6 PM stop, as before; with p_skip_cycled (auto-release on) a bought number is left to auto-release: it
-- keeps answering until it is released.
DROP FUNCTION stop_unpaid_numbers(timestamptz, integer, time);
CREATE FUNCTION stop_unpaid_numbers(p_now timestamptz, p_default_rent integer, p_stop_at time DEFAULT '18:00',
                                    p_skip_cycled boolean DEFAULT false)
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
          AND NOT (p_skip_cycled AND p.rent_cycle_days IS NOT NULL)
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

-- ------------------------------------------------------------------ auto-release (dashboard/auto_release.py)

-- Bought numbers whose rent for the coming renewal is unpaid and whose payment time (renewal - p_due_before)
-- has come, not yet released. Any rent the balance now covers is taken first (as the 6 PM stop does), so a
-- number paid by a top-up a minute ago is never listed.
CREATE FUNCTION release_unpaid(p_now timestamptz, p_default_rent integer, p_due_before interval)
RETURNS TABLE (number_id uuid, workspace_id uuid, workspace text, e164 text, employee text, renews_at timestamptz,
               rent_paise integer, balance_paise bigint, owner_email text, owner_name text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    today date := (p_now AT TIME ZONE 'Asia/Kolkata')::date;
    ws uuid;
BEGIN
    IF p_now IS NULL OR p_default_rent IS NULL OR p_default_rent < 0 OR p_due_before IS NULL THEN
        RAISE EXCEPTION 'release_unpaid needs a time, a rent of 0 or more and how long before';
    END IF;
    FOR ws IN SELECT DISTINCT p.workspace_id FROM phone_numbers p
              WHERE p.status = 'active' AND p.rent_cycle_days IS NOT NULL AND p.rent_paid_until <= today
    LOOP
        PERFORM charge_number_rent(today, p_default_rent, ws);
    END LOOP;
    RETURN QUERY
    SELECT p.id, p.workspace_id, w.name, p.e164, coalesce(e.name, ''), p.vobiz_renews_at,
           CASE WHEN p.monthly_rent_paise > 0 THEN p.monthly_rent_paise ELSE p_default_rent END,
           (SELECT coalesce(sum(l.amount_paise), 0)::bigint FROM credit_ledger l WHERE l.workspace_id = p.workspace_id),
           o.email, o.name
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id
    LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id
    CROSS JOIN LATERAL workspace_owner(p.workspace_id) o
    WHERE p.status = 'active' AND p.rent_cycle_days IS NOT NULL AND p.vobiz_renews_at IS NOT NULL
      AND p.release_sent_at IS NULL AND p.rent_paid_until IS NOT NULL
      AND p.rent_paid_until <= (p.vobiz_renews_at AT TIME ZONE 'Asia/Kolkata')::date
      AND p_now >= p.vobiz_renews_at - p_due_before
    ORDER BY p.vobiz_renews_at, p.e164;
END $$;

-- The release went to Vobiz: the number stops (callers who still get through hear the busy line).
CREATE FUNCTION release_sent(p_number uuid, p_at timestamptz) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ UPDATE phone_numbers SET release_sent_at = p_at, rent_stopped_at = coalesce(rent_stopped_at, p_at)
      WHERE id = p_number AND status = 'active' AND rent_cycle_days IS NOT NULL AND release_sent_at IS NULL $$;

-- Released numbers still in their 24 h: whether the rent has been paid since, and their Application.
CREATE FUNCTION releases_pending()
RETURNS TABLE (number_id uuid, workspace_id uuid, workspace text, e164 text, employee text, sent_at timestamptz,
               renews_at timestamptz, paid boolean, app_id text, rent_paise integer, owner_email text, owner_name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT p.id, p.workspace_id, w.name, p.e164, coalesce(e.name, ''), p.release_sent_at, p.vobiz_renews_at,
           p.rent_paid_until > (p.vobiz_renews_at AT TIME ZONE 'Asia/Kolkata')::date, p.provider_ref,
           p.monthly_rent_paise, o.email, o.name
    FROM phone_numbers p
    JOIN workspaces w ON w.id = p.workspace_id
    LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id
    CROSS JOIN LATERAL workspace_owner(p.workspace_id) o
    WHERE p.status = 'active' AND p.release_sent_at IS NOT NULL
    ORDER BY p.release_sent_at
$$;

-- Paid in time: the release was cancelled at Vobiz and the number re-attached. It answers again.
CREATE FUNCTION release_cancelled(p_number uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ UPDATE phone_numbers SET release_sent_at = NULL, rent_stopped_at = NULL, rent_due_since = NULL
      WHERE id = p_number AND release_sent_at IS NOT NULL $$;

-- The 24 h are over: the number is gone. Rent paid for the renewal it was released for (too late) is given back.
-- Returns the paise given back.
CREATE FUNCTION release_finished(p_number uuid) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    n record;
    back bigint := 0;
    r record;
BEGIN
    SELECT * INTO n FROM phone_numbers WHERE id = p_number AND status = 'active' AND release_sent_at IS NOT NULL FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 0;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('balance:' || n.workspace_id::text));
    FOR r IN SELECT l.id, l.amount_paise, l.rent_period FROM credit_ledger l
             -- the rent for the renewal it was released for (unpaid until the release, so any row is late)
             WHERE l.phone_number_id = n.id AND l.kind = 'number_rent'
               AND l.rent_period > (n.vobiz_renews_at AT TIME ZONE 'Asia/Kolkata')::date - n.rent_cycle_days
               AND NOT EXISTS (SELECT 1 FROM credit_ledger x WHERE x.phone_number_id = n.id AND x.kind = 'refund'
                               AND x.rent_period = l.rent_period)
    LOOP
        INSERT INTO credit_ledger (workspace_id, kind, amount_paise, phone_number_id, rent_period, note, actor)
            VALUES (n.workspace_id, 'refund', -r.amount_paise, n.id, r.rent_period,
                    'Rent given back: the number was released before it was paid', 'number');
        back := back - r.amount_paise;
    END LOOP;
    UPDATE phone_numbers SET status = 'released', employee_id = NULL, released_at = now(), rent_stopped_at = NULL
        WHERE id = n.id;
    RETURN back;
END $$;

-- Vobiz's own renewal time for a bought number, as read from it.
CREATE FUNCTION set_vobiz_renewal(p_e164 text, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE phone_numbers SET vobiz_renews_at = p_at, vobiz_billing_date = (p_at AT TIME ZONE 'Asia/Kolkata')::date
        WHERE e164 = p_e164 AND status = 'active' AND rent_cycle_days IS NOT NULL
          AND vobiz_renews_at IS DISTINCT FROM p_at;
    RETURN FOUND;
END $$;

-- The bought numbers the watcher reads Vobiz's renewal times for.
CREATE FUNCTION cycled_numbers() RETURNS TABLE (e164 text, renews_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT e164, vobiz_renews_at FROM phone_numbers WHERE status = 'active' AND rent_cycle_days IS NOT NULL ORDER BY e164 $$;

REVOKE ALL ON FUNCTION rent_coming(date, integer, integer), stop_unpaid_numbers(timestamptz, integer, time, boolean),
    release_unpaid(timestamptz, integer, interval), release_sent(uuid, timestamptz), releases_pending(),
    release_cancelled(uuid), release_finished(uuid), set_vobiz_renewal(text, timestamptz), cycled_numbers() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION rent_coming(date, integer, integer), stop_unpaid_numbers(timestamptz, integer, time, boolean),
    release_unpaid(timestamptz, integer, interval), release_sent(uuid, timestamptz), releases_pending(),
    release_cancelled(uuid), release_finished(uuid), set_vobiz_renewal(text, timestamptz), cycled_numbers()
    TO callvilo_dashboard;
