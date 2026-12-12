-- 0015: phone numbers bought through Vobiz (Phase 5c), step 1: the tables only. Nothing writes
-- them yet; the numbers page only reads Vobiz's inventory (dashboard/numbers.py, VOBIZ_INVENTORY).
--
-- The plan (docs/HANDOFF.md): one Vobiz *customer_use* sub-account per workspace, made and driven
-- with our master keys only. A sub-account's own Auth Token is never stored anywhere: Vobiz shows it
-- once when the sub-account is made, and it is thrown away.
--
--   vobiz_subaccounts  one per workspace: the sub-account's Auth ID (SA_…) and where its KYC stands.
--                      kyc_status 'not_started' | 'pending' | 'verified' | 'rejected'; calls_blocked
--                      mirrors Vobiz's kyc_calls_blocked (a new customer_use sub-account starts blocked).
--   number_orders      one per number a workspace asks for: its price as quoted (pricing.json
--                      number_price, and what Vobiz charges us, both in paise), then how far it got.
--                      status 'awaiting_kyc' | 'paid' | 'bought' | 'assigned' | 'failed' | 'refunded'
--                      | 'cancelled'. Only one open order (awaiting_kyc, paid, bought) per number.
--
-- The dashboard may only read both (its own workspace's rows, as everywhere). Later steps write them
-- through functions of their own, after Vobiz has answered the open questions (fee units, routing a
-- sub-account's number to our Application, KYC gating inbound, test mode, release).
--
-- Only adds, so the running agent and dashboard are unaffected.

CREATE TABLE vobiz_subaccounts (
    workspace_id    uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
    sub_auth_id     text NOT NULL UNIQUE CHECK (sub_auth_id ~ '^SA_[A-Za-z0-9]{4,64}$'),
    kyc_mode        text NOT NULL DEFAULT 'customer_use' CHECK (kyc_mode = 'customer_use'),
    kyc_status      text NOT NULL DEFAULT 'not_started'
                    CHECK (kyc_status IN ('not_started', 'pending', 'verified', 'rejected')),
    calls_blocked   boolean NOT NULL DEFAULT true,
    kyc_checked_at  timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE number_orders (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id             uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    e164                     text NOT NULL CHECK (e164 ~ '^\+[1-9][0-9]{7,14}$'),
    region                   text NOT NULL DEFAULT '',
    status                   text NOT NULL DEFAULT 'awaiting_kyc'
                             CHECK (status IN ('awaiting_kyc', 'paid', 'bought', 'assigned', 'failed', 'refunded',
                                               'cancelled')),
    price_mode               text NOT NULL CHECK (price_mode IN ('flat', 'vobiz_plus_margin')),
    monthly_price_paise      integer NOT NULL CHECK (monthly_price_paise >= 0),
    setup_price_paise        integer NOT NULL DEFAULT 0 CHECK (setup_price_paise >= 0),
    vobiz_monthly_fee_paise  integer CHECK (vobiz_monthly_fee_paise >= 0),
    vobiz_setup_fee_paise    integer CHECK (vobiz_setup_fee_paise >= 0),
    employee_id              uuid,
    phone_number_id          uuid,
    error                    text NOT NULL DEFAULT '',
    created_by               uuid REFERENCES users ON DELETE SET NULL,
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id),
    FOREIGN KEY (workspace_id, phone_number_id) REFERENCES phone_numbers (workspace_id, id)
        ON DELETE SET NULL (phone_number_id)
);
CREATE INDEX number_orders_workspace ON number_orders (workspace_id, created_at DESC);
CREATE UNIQUE INDEX number_orders_one_open ON number_orders (e164) WHERE status IN ('awaiting_kyc', 'paid', 'bought');

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['vobiz_subaccounts', 'number_orders'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY workspace_isolation ON %I USING (workspace_id = app_workspace()) '
                   'WITH CHECK (workspace_id = app_workspace())', t);
  END LOOP;
END $$;

GRANT SELECT ON vobiz_subaccounts, number_orders TO callvilo_dashboard;
