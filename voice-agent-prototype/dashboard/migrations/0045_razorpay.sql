-- 0045: paying for credits online, with Razorpay Standard Checkout (the payments track, 21 Dec 2026;
-- dashboard/payments.py).
--
--   payment_orders            one row per Razorpay order the dashboard made for a workspace's cart: what
--                             it was for (minutes, a number for sale) and the amount, worked out on the
--                             server. 'created' until its payment is confirmed, then 'paid' with the
--                             payment's id. Never deleted: it is the record of what was asked for.
--   payment_orders.fee_paise  Callvilo's share of the payment (billing at cost), fixed when the order
--                             was made, so the fee is the one the page showed even if pricing changes
--   credit_ledger.actor       'razorpay': a top-up paid online (payment_ref is the payment's pay_… id)
--
-- The dashboard still never writes the ledger itself: credit_razorpay_payment() does, once per order,
-- under the workspace's balance lock (the lock of the rent run and of number purchases).

CREATE TABLE payment_orders (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id        uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    razorpay_order_id   text NOT NULL UNIQUE CHECK (razorpay_order_id ~ '^order_[A-Za-z0-9]{6,40}$'),
    amount_paise        integer NOT NULL CHECK (amount_paise >= 100),
    fee_paise           integer NOT NULL DEFAULT 0 CHECK (fee_paise >= 0),
    currency            text NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    minutes             integer NOT NULL DEFAULT 0 CHECK (minutes >= 0),
    number_e164         text NOT NULL DEFAULT '',
    status              text NOT NULL DEFAULT 'created' CHECK (status IN ('created', 'paid')),
    razorpay_payment_id text UNIQUE CHECK (razorpay_payment_id ~ '^pay_[A-Za-z0-9]{6,40}$'),
    created_by          uuid REFERENCES users ON DELETE SET NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    paid_at             timestamptz,
    CHECK (fee_paise < amount_paise),
    CHECK ((status = 'paid') = (razorpay_payment_id IS NOT NULL AND paid_at IS NOT NULL))
);
CREATE INDEX payment_orders_workspace ON payment_orders (workspace_id, created_at DESC);

ALTER TABLE payment_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_orders FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON payment_orders USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_payments ON payment_orders FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
-- The dashboard makes orders and reads them; only credit_razorpay_payment() marks one paid.
GRANT SELECT, INSERT ON payment_orders TO callvilo_dashboard;

ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_actor_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_actor_check
    CHECK (actor IN ('', 'admin', 'agent', 'rent', 'trial', 'number', 'razorpay'));
-- A Razorpay payment is credited once, however often its confirmation comes.
CREATE UNIQUE INDEX credit_ledger_one_payment ON credit_ledger (payment_ref) WHERE kind = 'topup' AND actor = 'razorpay';

-- In the transaction's workspace (app_workspace()): credits the order's payment, once. The caller has
-- already checked Razorpay's signature and that Razorpay captured the payment, for this order's amount.
-- Returns true when it credited, false when this payment was credited already. Refuses with an
-- exception whose message is one of no_order (not an order of this workspace) or paid_other (the order
-- was paid by another payment). Then takes any number rent the balance now covers (p_rent: pricing.json's
-- number rent; NULL leaves rent to the daily run).
CREATE FUNCTION credit_razorpay_payment(p_order text, p_payment text, p_note text, p_fee_note text,
                                        p_today date, p_rent integer)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    ws uuid := app_workspace();
    o payment_orders%ROWTYPE;
BEGIN
    IF ws IS NULL THEN
        RAISE EXCEPTION 'no_order';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('balance:' || ws::text));
    SELECT * INTO o FROM payment_orders WHERE workspace_id = ws AND razorpay_order_id = p_order FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no_order';
    END IF;
    IF o.status = 'paid' THEN
        IF o.razorpay_payment_id = p_payment THEN
            RETURN false;
        END IF;
        RAISE EXCEPTION 'paid_other';
    END IF;
    INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, note, actor, created_by)
        VALUES (ws, 'topup', o.amount_paise, p_payment, left(coalesce(p_note, ''), 200), 'razorpay', o.created_by);
    IF o.fee_paise > 0 THEN
        -- A millisecond after its top-up (one transaction: the same now()), so the ledger lists it just after.
        INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, note, actor, created_by, created_at)
            VALUES (ws, 'topup_fee', -o.fee_paise, p_payment, left(coalesce(p_fee_note, ''), 200), 'razorpay',
                    o.created_by, now() + interval '1 millisecond');
    END IF;
    UPDATE payment_orders SET status = 'paid', razorpay_payment_id = p_payment, paid_at = now() WHERE id = o.id;
    IF p_today IS NOT NULL AND p_rent IS NOT NULL THEN
        PERFORM charge_number_rent(p_today, p_rent, ws);
    END IF;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION credit_razorpay_payment(text, text, text, text, date, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION credit_razorpay_payment(text, text, text, text, date, integer) TO callvilo_dashboard;
