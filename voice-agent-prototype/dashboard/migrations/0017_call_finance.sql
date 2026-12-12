-- 0017: what each call earned us and what it cost us (finance step 1). Admin only.
--
--   call_finance   one row per call, written by the agent in the same transaction as the call and
--                  its charge (voice_agent/call_records.py, voice_agent/finance.py):
--                    revenue_paise      what the workspace was charged (0 when it was not)
--                    list_price_paise   what the call costs at its tier's price, charged or not
--                    not_charged        why revenue is 0: credits_off (CREDITS off), no_credit (the
--                                       busy line), fallback (EMPLOYEE answered, not the workspace's
--                                       own employee), not_connected, pricing_error
--                    cost_<provider>_paise  measured cost, priced with rates.json when the call ended,
--                                       INCLUDING GST (gst_percent; we are not GST-registered, so we
--                                       cannot claim it back). Fractions of a paisa are kept.
--                    parts              the cost by part before GST, and the usage behind it (voice
--                                       characters, AI tokens), for the loss reasons
--                  Kept after the call itself is deleted at 90 days (call_id goes NULL): no phone
--                  number or words of the call are in it. Rows go with their workspace.
--                  `backfilled` marks a row worked out later from the call's usage_log rows (calls
--                  from before this table), at the rates of that day.
--
-- Customers never see costs or margins: the dashboard role has no access to this table at all.
-- The finance report (./deploy.sh finance) reads it as a superuser.

CREATE TABLE call_finance (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id        uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    call_id             uuid,
    started_at          timestamptz NOT NULL,
    seconds             integer NOT NULL CHECK (seconds >= 0),
    tier                text NOT NULL CHECK (tier IN ('standard', 'premium')),
    revenue_paise       integer NOT NULL CHECK (revenue_paise >= 0),
    list_price_paise    integer NOT NULL CHECK (list_price_paise >= 0),
    not_charged         text NOT NULL DEFAULT '' CHECK (not_charged IN
                            ('', 'credits_off', 'no_credit', 'fallback', 'not_connected', 'pricing_error')),
    cost_vobiz_paise    numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_vobiz_paise >= 0),
    cost_sarvam_paise   numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_sarvam_paise >= 0),
    cost_cartesia_paise numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_cartesia_paise >= 0),
    cost_groq_paise     numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_groq_paise >= 0),
    cost_other_paise    numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_other_paise >= 0),
    cost_paise          numeric(12, 4) NOT NULL CHECK (cost_paise >= 0),
    gst_percent         numeric(5, 2) NOT NULL CHECK (gst_percent >= 0),
    cost_complete       boolean NOT NULL,  -- false: a part had no rate, and is left out of cost
    cost_estimated      boolean NOT NULL,  -- true: a part was estimated (an AI reply stopped early)
    rates_as_of         text NOT NULL DEFAULT '' CHECK (length(rates_as_of) <= 20),
    parts               jsonb NOT NULL DEFAULT '{}',
    backfilled          boolean NOT NULL DEFAULT false,
    loss_alerted_at     timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK ((revenue_paise > 0) = (not_charged = '')),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id)
);
CREATE UNIQUE INDEX call_finance_one_per_call ON call_finance (call_id) WHERE call_id IS NOT NULL;
CREATE INDEX call_finance_started ON call_finance (started_at);
CREATE INDEX call_finance_workspace ON call_finance (workspace_id, started_at);

ALTER TABLE call_finance ENABLE ROW LEVEL SECURITY;
ALTER TABLE call_finance FORCE ROW LEVEL SECURITY;

-- The agent adds its own workspace's row with the call; it reads none back.
GRANT INSERT ON call_finance TO callvilo_agent;
CREATE POLICY agent_adds ON call_finance FOR INSERT TO callvilo_agent WITH CHECK (workspace_id = app_workspace());
-- The owner role (migrations, maintenance) may do anything; the dashboard is granted nothing.
CREATE POLICY owner_all ON call_finance FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
