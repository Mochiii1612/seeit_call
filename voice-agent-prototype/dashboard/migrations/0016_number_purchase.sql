-- 0016: buying a phone number from Vobiz with credits (Phase 5c, the final flow of 12 Dec 2026).
--
-- Our Vobiz master account owns every number: no sub-accounts, no customer KYC (vobiz_subaccounts,
-- from 0015, stays empty). A workspace has at most one number, inbound only.
--
--   number_orders.status  'paid'      credits taken (setup + first month), nothing sent to Vobiz yet
--                         'held'      waiting for us: Vobiz's wallet was too low, or an answer from
--                                     Vobiz was unclear. Credits stay taken until it is bought or refunded
--                         'buying'    the purchase request is being sent. Set (and committed) BEFORE it
--                                     goes, so an order found here is never sent again blindly: our
--                                     number list on Vobiz says whether it was bought
--                         'bought'    ours on Vobiz, not yet on our Application and employee
--                         'assigned'  on the Application and the employee: done, rent set
--                         'refunded'  not bought; the credits came back
--                         'cancelled' (kept from 0015; nothing sets it)
--   number_orders.held_reason  'wallet' or 'unclear' while held
--   credit_ledger.kind 'number_purchase'  setup + first month, taken when the order is placed
--   credit_ledger.number_order_id         the order a number_purchase or its refund belongs to
--   phone_numbers.vobiz_billing_date      Vobiz's next billing date for it, as last read (admin)
--   phone_numbers.released_at             when it was released back to Vobiz
--
-- The dashboard still never writes the ledger itself: it places, refunds and completes orders
-- through the functions below, each one transaction under the workspace's balance lock (the
-- same lock as the rent run, so the two never both spend the same credit).

ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_kind_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_kind_check
    CHECK (kind IN ('topup', 'call_charge', 'number_rent', 'adjustment', 'refund', 'number_purchase'));
ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_actor_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_actor_check
    CHECK (actor IN ('', 'admin', 'agent', 'rent', 'trial', 'number'));
ALTER TABLE credit_ledger ADD COLUMN number_order_id uuid;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_purchase_negative CHECK (kind <> 'number_purchase' OR amount_paise < 0);
CREATE UNIQUE INDEX credit_ledger_one_purchase ON credit_ledger (number_order_id) WHERE kind = 'number_purchase';
CREATE UNIQUE INDEX credit_ledger_one_order_refund ON credit_ledger (number_order_id)
    WHERE kind = 'refund' AND number_order_id IS NOT NULL;

ALTER TABLE number_orders DROP CONSTRAINT number_orders_status_check;
ALTER TABLE number_orders ALTER COLUMN status SET DEFAULT 'paid';
ALTER TABLE number_orders ADD CONSTRAINT number_orders_status_check
    CHECK (status IN ('paid', 'held', 'buying', 'bought', 'assigned', 'refunded', 'cancelled'));
ALTER TABLE number_orders ADD COLUMN held_reason text NOT NULL DEFAULT '' CHECK (held_reason IN ('', 'wallet', 'unclear'));
ALTER TABLE number_orders ADD COLUMN application_id text NOT NULL DEFAULT '';
ALTER TABLE number_orders ADD COLUMN bought_at timestamptz;
ALTER TABLE number_orders ADD COLUMN finished_at timestamptz;
DROP INDEX number_orders_one_open;
CREATE UNIQUE INDEX number_orders_one_open ON number_orders (e164) WHERE status IN ('paid', 'held', 'buying', 'bought');
CREATE UNIQUE INDEX number_orders_one_open_per_workspace ON number_orders (workspace_id)
    WHERE status IN ('paid', 'held', 'buying', 'bought');

ALTER TABLE phone_numbers ADD COLUMN vobiz_billing_date date;
ALTER TABLE phone_numbers ADD COLUMN released_at timestamptz;

-- The dashboard moves an order along (status, error, held_reason, application_id, timestamps);
-- credits only through the functions.
GRANT UPDATE (status, error, held_reason, application_id, bought_at, finished_at, updated_at) ON number_orders
    TO callvilo_dashboard;

CREATE POLICY owner_orders ON number_orders FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
-- place_number_order() sees a number held in any workspace through 0004's owner_routes policy (released
-- ones included: phone_numbers.e164 is unique, so a number we once had can't be sold again this way).

-- ------------------------------------------------------------------ place an order

-- In the transaction's workspace (app_workspace()): refuses with an exception whose message is one of
-- one_number (the workspace has a number), order_open (it has an order under way), taken (a workspace
-- has, or had, this number, or an order for it), employee (not a live employee of the workspace), no_credit (the
-- balance does not cover setup + first month), bad_price. Otherwise takes the credits and returns the
-- new order's id.
CREATE FUNCTION place_number_order(p_e164 text, p_region text, p_mode text, p_monthly integer, p_setup integer,
                                   p_vobiz_monthly integer, p_vobiz_setup integer, p_employee uuid, p_user uuid)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    order_id uuid;
    total bigint;
    balance bigint;
BEGIN
    IF ws IS NULL THEN
        RAISE EXCEPTION 'no workspace';
    END IF;
    IF p_monthly IS NULL OR p_monthly <= 0 OR p_setup IS NULL OR p_setup < 0 OR p_monthly + p_setup > 10000000 THEN
        RAISE EXCEPTION 'bad_price';
    END IF;
    total := p_monthly + p_setup;
    PERFORM pg_advisory_xact_lock(hashtext('balance:' || ws::text));
    IF EXISTS (SELECT 1 FROM phone_numbers WHERE workspace_id = ws AND status IN ('active', 'paused')) THEN
        RAISE EXCEPTION 'one_number';
    END IF;
    IF EXISTS (SELECT 1 FROM number_orders WHERE workspace_id = ws AND status IN ('paid', 'held', 'buying', 'bought')) THEN
        RAISE EXCEPTION 'order_open';
    END IF;
    IF EXISTS (SELECT 1 FROM phone_numbers WHERE e164 = p_e164)
       OR EXISTS (SELECT 1 FROM number_orders WHERE e164 = p_e164 AND status IN ('paid', 'held', 'buying', 'bought')) THEN
        RAISE EXCEPTION 'taken';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM employees WHERE workspace_id = ws AND id = p_employee AND status = 'live'
                   AND live_version_id IS NOT NULL) THEN
        RAISE EXCEPTION 'employee';
    END IF;
    SELECT coalesce(sum(amount_paise), 0) INTO balance FROM credit_ledger WHERE workspace_id = ws;
    IF balance < total THEN
        RAISE EXCEPTION 'no_credit';
    END IF;
    INSERT INTO number_orders (workspace_id, e164, region, status, price_mode, monthly_price_paise, setup_price_paise,
                               vobiz_monthly_fee_paise, vobiz_setup_fee_paise, employee_id, created_by)
        VALUES (ws, p_e164, left(coalesce(p_region, ''), 80), 'paid', p_mode, p_monthly, p_setup, p_vobiz_monthly,
                p_vobiz_setup, p_employee, p_user)
        RETURNING id INTO order_id;
    INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor, created_by, number_order_id)
        VALUES (ws, 'number_purchase', -total,
                'Number ' || (CASE WHEN p_e164 ~ '^\+91[0-9]{10}$'
                                   THEN '+91 ' || substr(p_e164, 4, 5) || ' ' || substr(p_e164, 9) ELSE p_e164 END)
                || CASE WHEN p_setup > 0 THEN ': setup and first month' ELSE ': first month' END,
                'number', p_user, order_id);
    RETURN order_id;
END $$;

-- ------------------------------------------------------------------ refund an order

-- Gives back what the order took, once, and marks it refunded. Only for an order that is paid, held or
-- buying (the caller has checked with Vobiz that the number was not bought). Returns false when there
-- was nothing to refund.
CREATE FUNCTION refund_number_order(p_order uuid, p_reason text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    o record;
    taken bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('balance:' || coalesce(ws::text, '')));
    SELECT * INTO o FROM number_orders WHERE id = p_order AND workspace_id = ws FOR UPDATE;
    IF NOT FOUND OR o.status NOT IN ('paid', 'held', 'buying') THEN
        RETURN false;
    END IF;
    SELECT -amount_paise INTO taken FROM credit_ledger WHERE number_order_id = o.id AND kind = 'number_purchase';
    IF taken IS NOT NULL AND taken > 0 THEN
        INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor, number_order_id)
            VALUES (ws, 'refund', taken, 'Refund: number ' || o.e164 || ' could not be bought', 'number', o.id);
    END IF;
    UPDATE number_orders SET status = 'refunded', error = left(coalesce(p_reason, ''), 300), held_reason = '',
           finished_at = now(), updated_at = now() WHERE id = o.id;
    RETURN true;
END $$;

-- ------------------------------------------------------------------ finish an order

-- A bought order, now on our Application: the number goes on the order's employee, with its rent
-- (the order's monthly price) next due a month from p_today; the purchase row is linked to it.
-- Returns the phone number's id (the existing one when called again).
CREATE FUNCTION complete_number_order(p_order uuid, p_app_id text, p_today date) RETURNS uuid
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
                               rented_from, rent_paid_until)
        VALUES (ws, o.e164, 'vobiz', left(coalesce(p_app_id, ''), 80), o.employee_id, 'active', o.monthly_price_paise,
                p_today, (p_today + interval '1 month')::date)
        RETURNING id INTO number_id;
    UPDATE credit_ledger SET phone_number_id = number_id WHERE number_order_id = o.id AND kind = 'number_purchase';
    UPDATE number_orders SET status = 'assigned', phone_number_id = number_id, application_id = left(coalesce(p_app_id, ''), 80),
           error = '', held_reason = '', finished_at = now(), updated_at = now() WHERE id = o.id;
    RETURN number_id;
END $$;

REVOKE ALL ON FUNCTION place_number_order(text, text, text, integer, integer, integer, integer, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION refund_number_order(uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION complete_number_order(uuid, text, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION place_number_order(text, text, text, integer, integer, integer, integer, uuid, uuid) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION refund_number_order(uuid, text) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION complete_number_order(uuid, text, date) TO callvilo_dashboard;

-- ------------------------------------------------------------------ for the dashboard's own watch

-- Orders under way in every workspace (ids and states only), so a restarted dashboard carries on with
-- them: 'paid' ones are bought, 'buying' ones checked against our number list, 'bought' ones attached.
CREATE FUNCTION open_number_orders() RETURNS TABLE (id uuid, workspace_id uuid, status text)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT id, workspace_id, status FROM number_orders WHERE status IN ('paid', 'buying', 'bought') ORDER BY created_at $$;

-- Numbers whose rent has been due for more than p_grace days on p_today: up for release (an admin
-- confirms it). For the daily alert.
CREATE FUNCTION overdue_numbers(p_today date, p_grace integer)
RETURNS TABLE (workspace_id uuid, workspace text, e164 text, rent_due_since date, vobiz_billing_date date)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT p.workspace_id, w.name, p.e164, p.rent_due_since, p.vobiz_billing_date
      FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id
      WHERE p.status = 'active' AND p.rent_due_since IS NOT NULL AND p.rent_due_since + p_grace < p_today
      ORDER BY p.rent_due_since $$;

REVOKE ALL ON FUNCTION open_number_orders() FROM PUBLIC;
REVOKE ALL ON FUNCTION overdue_numbers(date, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION open_number_orders() TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION overdue_numbers(date, integer) TO callvilo_dashboard;
