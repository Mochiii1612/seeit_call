-- 0012: credits and charging (Phase 5a). Prices are in voice_agent/assets/pricing.json, not here.
--
--   credit_ledger.actor        who added a row: 'admin' (./deploy.sh add-credits), 'agent' (a call's
--                              charge), 'rent' (the monthly rent run), 'trial' (a new workspace's
--                              free credit). created_by stays the signed-in user, when there is one.
--   credit_ledger.rent_period  the first day of the month of rent a number_rent row pays for: one
--                              row per number per period, however often the run is retried.
--   call_charge rows           keep their amount when their call is pruned after 90 days (the
--                              call_id goes NULL; the old CHECK refused that, so pruning would have
--                              failed on the first charged call to reach 90 days).
--   phone_numbers.rent_paid_until
--                              the number's next rent date: rent is taken from credits, a month
--                              ahead, on that date. NULL: no rent date set, nothing charged (every
--                              number from before 0012, until its rent date is set).
--   phone_numbers.rent_due_since
--                              the rent date that could not be paid from credits: the number keeps
--                              answering ("rent due") and is not released; the next run, or the
--                              next top-up, pays it.
--   calls/leads outcome        'no_credit': the workspace had no credit, so the caller heard the
--                              busy line and the call ended. The lead ("Missed – no credit") has
--                              the caller's number, for the owner to call back after topping up.
--   credit_alerts              one row per workspace, low-credit threshold and day (India time):
--                              the owner is emailed at most once for each.
--
-- Who may write the ledger: the agent only call_charge rows (its own workspace's, as always);
-- the dashboard no longer adds rows itself (only the trial credit, through start_trial());
-- top-ups come from ./deploy.sh add-credits, as a superuser.

ALTER TABLE credit_ledger ADD COLUMN actor text NOT NULL DEFAULT '' CHECK (actor IN ('', 'admin', 'agent', 'rent', 'trial'));
ALTER TABLE credit_ledger ADD COLUMN rent_period date;
ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_charge_negative CHECK (kind <> 'call_charge' OR amount_paise < 0);
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_rent_period
    CHECK (kind <> 'number_rent' OR (rent_period IS NOT NULL AND amount_paise < 0));
CREATE UNIQUE INDEX credit_ledger_one_rent ON credit_ledger (phone_number_id, rent_period) WHERE kind = 'number_rent';

ALTER TABLE phone_numbers ADD COLUMN rent_paid_until date;
ALTER TABLE phone_numbers ADD COLUMN rent_due_since date;

ALTER TABLE calls DROP CONSTRAINT calls_outcome;
ALTER TABLE calls ADD CONSTRAINT calls_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number', 'no_credit'));
ALTER TABLE leads DROP CONSTRAINT leads_outcome;
ALTER TABLE leads ADD CONSTRAINT leads_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number', 'no_credit'));

-- ------------------------------------------------------------------ who writes the ledger

REVOKE INSERT ON credit_ledger FROM callvilo_dashboard;
GRANT SELECT, INSERT ON credit_ledger TO callvilo_agent;
CREATE POLICY agent_charges_only ON credit_ledger AS RESTRICTIVE FOR INSERT TO callvilo_agent
    WITH CHECK (kind = 'call_charge' AND actor = 'agent');

-- A new workspace's free credit (pricing.json trial_credit_paise), once: refused if the
-- workspace has any ledger row already. Called by the dashboard right after it makes one.
CREATE POLICY owner_bills ON credit_ledger FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
CREATE FUNCTION start_trial(amount integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE ws uuid := app_workspace();
BEGIN
    IF ws IS NULL OR amount IS NULL OR amount <= 0 OR amount > 100000 THEN
        RETURN false;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('start_trial:' || ws::text));
    IF EXISTS (SELECT 1 FROM credit_ledger WHERE workspace_id = ws) THEN
        RETURN false;
    END IF;
    INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor)
        VALUES (ws, 'adjustment', amount, 'Free trial credit', 'trial');
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION start_trial(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION start_trial(integer) TO callvilo_dashboard;

-- ------------------------------------------------------------------ number rent

-- Every active number whose rent date has come, in every workspace: each month due is taken
-- from credits when the balance covers it (one number_rent row per month, so a retry or a
-- second run the same day charges nothing more); when it does not, the number is marked rent
-- due from that date and keeps answering. Months are paid oldest first, at most 12 a run.
-- Returns what it did. Called by the agent once a day (CREDITS=on) and after a top-up.
CREATE POLICY owner_bills ON phone_numbers FOR UPDATE TO callvilo_owner USING (true) WITH CHECK (true);
CREATE FUNCTION charge_number_rent(today date, default_rent integer, only_workspace uuid DEFAULT NULL)
RETURNS TABLE (months_charged integer, numbers_due integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    n record;
    rent integer;
    balance bigint;
    tries integer;
BEGIN
    months_charged := 0;
    numbers_due := 0;
    IF today IS NULL OR default_rent IS NULL OR default_rent < 0 THEN
        RAISE EXCEPTION 'charge_number_rent needs a date and a rent of 0 or more';
    END IF;
    FOR n IN SELECT p.id, p.workspace_id, p.e164, p.monthly_rent_paise, p.rent_paid_until, p.rent_due_since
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
                            || to_char((n.rent_paid_until + interval '1 month')::date - 1, 'DD Mon YYYY'), 'rent',
                            clock_timestamp())
                    ON CONFLICT (phone_number_id, rent_period) WHERE kind = 'number_rent' DO NOTHING;
                IF FOUND THEN
                    months_charged := months_charged + 1;
                END IF;
            END IF;
            n.rent_paid_until := (n.rent_paid_until + interval '1 month')::date;
            UPDATE phone_numbers SET rent_paid_until = n.rent_paid_until, rent_due_since = NULL WHERE id = n.id;
        END LOOP;
    END LOOP;
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION charge_number_rent(date, integer, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION charge_number_rent(date, integer, uuid) TO callvilo_agent;

-- ------------------------------------------------------------------ low-credit emails

CREATE TABLE credit_alerts (
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    threshold_paise  integer NOT NULL CHECK (threshold_paise > 0),
    day              date NOT NULL,
    balance_paise    bigint NOT NULL,
    sent_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, threshold_paise, day)
);
ALTER TABLE credit_alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_alerts FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_alerts ON credit_alerts FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
CREATE POLICY owner_reads_members ON memberships FOR SELECT TO callvilo_owner USING (true);

-- The workspaces at or under a low-credit threshold that have not been warned about it today
-- (India time): each is claimed here (a credit_alerts row for every threshold it is under), so
-- a second caller the same day gets nothing back. One row per workspace, for its lowest
-- threshold crossed, with its owner's address. Called by the dashboard every few minutes.
CREATE FUNCTION claim_credit_alerts(thresholds integer[], today date)
RETURNS TABLE (workspace_id uuid, workspace text, owner_email text, owner_name text, balance_paise bigint,
               threshold_paise integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    w record;
    t integer;
    lowest integer;
BEGIN
    FOR w IN SELECT ws.id, ws.name, coalesce(sum(l.amount_paise), 0)::bigint AS balance
             FROM workspaces ws JOIN credit_ledger l ON l.workspace_id = ws.id
             WHERE ws.status = 'active'
             GROUP BY ws.id, ws.name
    LOOP
        lowest := NULL;
        FOREACH t IN ARRAY coalesce(thresholds, '{}') LOOP
            IF t > 0 AND w.balance <= t THEN
                INSERT INTO credit_alerts (workspace_id, threshold_paise, day, balance_paise)
                    VALUES (w.id, t, today, w.balance) ON CONFLICT DO NOTHING;
                IF FOUND AND (lowest IS NULL OR t < lowest) THEN
                    lowest := t;
                END IF;
            END IF;
        END LOOP;
        IF lowest IS NOT NULL THEN
            workspace_id := w.id;
            workspace := w.name;
            balance_paise := w.balance;
            threshold_paise := lowest;
            SELECT u.email, u.name INTO owner_email, owner_name
                FROM memberships m JOIN users u ON u.id = m.user_id
                WHERE m.workspace_id = w.id AND m.role = 'owner' ORDER BY m.created_at LIMIT 1;
            RETURN NEXT;
        END IF;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION claim_credit_alerts(integer[], date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_credit_alerts(integer[], date) TO callvilo_dashboard;
