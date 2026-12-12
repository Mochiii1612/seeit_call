-- 0019: our wallets at the providers (finance step 5). Admin only: customers never see them.
--
--   provider_balances  what we had at Sarvam (rupees) or Cartesia (credits, and the plan's renewal
--                      date) when an admin last looked, entered by hand: neither has a balance API.
--                      ./deploy.sh provider-balance writes it (as postgres). The wallet check
--                      takes the newest entry and subtracts the usage measured since
--                      (dashboard/wallets.py). Vobiz is read from its API, never entered.
--   wallet_alerts      one row per provider, India day and level that was alerted, so a warning
--                      goes out at most once a day per level, restarts included.
--
--   wallet_usage(p_since)       usage since a time, summed by part and model (calls and the
--                               dashboard's own requests), for pricing in Python. Usage only: no
--                               workspace, call, number or words.
--   latest_provider_balances()  the newest entry per provider
--   claim_wallet_alert(...)     true the first time a provider's level is alerted on an India day
-- The dashboard gets EXECUTE on these three and nothing else here.

CREATE TABLE provider_balances (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider    text NOT NULL CHECK (provider IN ('sarvam', 'cartesia')),
    amount      numeric(14, 2) NOT NULL CHECK (amount >= 0),
    unit        text NOT NULL CHECK (unit IN ('rupees', 'credits')),
    renews_on   date,
    entered_at  timestamptz NOT NULL DEFAULT now(),
    CHECK ((provider = 'sarvam' AND unit = 'rupees' AND renews_on IS NULL)
           OR (provider = 'cartesia' AND unit = 'credits'))
);
CREATE INDEX provider_balances_newest ON provider_balances (provider, entered_at DESC);
ALTER TABLE provider_balances ENABLE ROW LEVEL SECURITY;
ALTER TABLE provider_balances FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_balances ON provider_balances FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

CREATE TABLE wallet_alerts (
    provider    text NOT NULL CHECK (provider IN ('vobiz', 'sarvam', 'cartesia')),
    day         date NOT NULL,
    level       text NOT NULL CHECK (level IN ('stale', 'warn', 'urgent', 'unknown')),
    text        text NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, day, level)
);
ALTER TABLE wallet_alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE wallet_alerts FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_wallet_alerts ON wallet_alerts FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

CREATE FUNCTION wallet_usage(p_since timestamptz)
RETURNS TABLE (kind text, model text, input_tokens bigint, cached_tokens bigint, output_tokens bigint,
               characters bigint, audio_seconds numeric, billed_minutes numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT u.kind, u.model, sum(u.input_tokens), sum(u.cached_tokens), sum(u.output_tokens), sum(u.characters),
           sum(u.audio_seconds), sum(u.billed_minutes)
    FROM usage_log u WHERE u.at >= p_since AND u.ok GROUP BY u.kind, u.model ORDER BY u.kind, u.model
$$;

CREATE FUNCTION latest_provider_balances()
RETURNS TABLE (provider text, amount numeric, unit text, renews_on date, entered_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT ON (b.provider) b.provider, b.amount, b.unit, b.renews_on, b.entered_at
    FROM provider_balances b ORDER BY b.provider, b.entered_at DESC, b.id DESC
$$;

CREATE FUNCTION claim_wallet_alert(p_provider text, p_level text, p_text text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH added AS (
        INSERT INTO wallet_alerts (provider, day, level, text)
        VALUES (p_provider, (now() AT TIME ZONE 'Asia/Kolkata')::date, p_level, left(coalesce(p_text, ''), 500))
        ON CONFLICT DO NOTHING RETURNING 1)
    SELECT EXISTS (SELECT 1 FROM added)
$$;

REVOKE ALL ON FUNCTION wallet_usage(timestamptz), latest_provider_balances(),
    claim_wallet_alert(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION wallet_usage(timestamptz), latest_provider_balances(),
    claim_wallet_alert(text, text, text) TO callvilo_dashboard;
