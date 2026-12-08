-- 0001: the foundation of the customer dashboard. Every table of the Phase 0 data model.
--
-- Each workspace's rows are kept apart twice:
--   * the app's queries name their workspace (dashboard/db.py refuses one that does not);
--   * row-level security hides every other workspace's rows from the dashboard and agent
--     roles, even from a query that forgets to, and refuses to write them.
-- The workspace a transaction may see is set with set_config('app.workspace_id', ..., true),
-- for that transaction only. Without it, a workspace table looks empty.
--
-- Money is integer paise. Times are timestamptz. Ids are random UUIDs.
-- Applied by dashboard/migrate.py as callvilo_owner, in one transaction.

CREATE FUNCTION app_workspace() RETURNS uuid LANGUAGE sql STABLE
AS $$ SELECT NULLIF(current_setting('app.workspace_id', true), '')::uuid $$;

CREATE FUNCTION app_user() RETURNS uuid LANGUAGE sql STABLE
AS $$ SELECT NULLIF(current_setting('app.user_id', true), '')::uuid $$;

CREATE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql
AS $$ BEGIN NEW.updated_at := now(); RETURN NEW; END $$;

-- ------------------------------------------------------------------ people and workspaces

CREATE TABLE workspaces (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    city        text NOT NULL DEFAULT '',
    timezone    text NOT NULL DEFAULT 'Asia/Kolkata',
    status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'closed')),
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Identity tables (users, otp_challenges, sessions) hold no workspace's data, and signing in
-- has to find a user by phone before any workspace is known, so they have no row-level
-- security. Only dashboard/auth.py reads them.
CREATE TABLE users (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    phone          text NOT NULL UNIQUE CHECK (phone ~ '^\+[1-9][0-9]{7,14}$'),
    name           text NOT NULL DEFAULT '',
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);

CREATE TABLE memberships (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    role          text NOT NULL CHECK (role IN ('owner', 'manager', 'viewer')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);
CREATE INDEX memberships_user ON memberships (user_id);

-- A sign-in code, kept only as an HMAC of the phone and the code (dashboard/auth.py).
CREATE TABLE otp_challenges (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    phone        text NOT NULL,
    code_hash    bytea NOT NULL,
    ip           inet,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    attempts     integer NOT NULL DEFAULT 0,
    consumed_at  timestamptz
);
CREATE INDEX otp_challenges_phone ON otp_challenges (phone, created_at DESC);
CREATE INDEX otp_challenges_ip ON otp_challenges (ip, created_at DESC);

-- A signed-in browser. The cookie holds a random token; only its SHA-256 is stored.
CREATE TABLE sessions (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash    bytea NOT NULL UNIQUE,
    user_id       uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    workspace_id  uuid REFERENCES workspaces ON DELETE SET NULL,  -- the one being looked at
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    ip            inet,
    user_agent    text NOT NULL DEFAULT ''
);
CREATE INDEX sessions_user ON sessions (user_id);

-- ------------------------------------------------------------------ AI employees

CREATE TABLE employees (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    name               text NOT NULL CHECK (length(name) BETWEEN 1 AND 60),
    template_key       text NOT NULL DEFAULT '',  -- voice_agent/assets/templates/<key>.json
    job_type           text NOT NULL DEFAULT '',
    direction          text NOT NULL DEFAULT 'inbound' CHECK (direction IN ('inbound', 'outbound')),
    languages          text[] NOT NULL DEFAULT '{}',
    voice              jsonb NOT NULL DEFAULT '{}',   -- {"backend", "speaker", "pace"}
    opening_line       text NOT NULL DEFAULT '',
    steps              jsonb NOT NULL DEFAULT '[]',   -- the call script, in order
    never_say          text[] NOT NULL DEFAULT '{}',
    script_strictness  text NOT NULL DEFAULT 'balanced' CHECK (script_strictness IN ('strict', 'balanced', 'flexible')),
    status             text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'live', 'paused')),
    live_version_id    uuid,  -- what calls use; a foreign key, added below
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id)
);
CREATE TRIGGER employees_touch BEFORE UPDATE ON employees FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- The details the employee collects on a call (EmployeeConfig.details).
CREATE TABLE employee_fields (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    key           text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,39}$'),
    label         text NOT NULL,
    ask           text NOT NULL DEFAULT '',
    required      boolean NOT NULL DEFAULT false,
    position      integer NOT NULL DEFAULT 0,
    UNIQUE (employee_id, key),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);

-- What "go live" freezes: the settings, the generated prompt and the facts it may use. A call
-- uses a version, never the draft, so an edit cannot change a call already under way.
-- Never updated or deleted by the dashboard (see the grants).
CREATE TABLE employee_versions (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL,
    employee_id    uuid NOT NULL,
    n              integer NOT NULL CHECK (n > 0),
    settings       jsonb NOT NULL,
    system_prompt  text NOT NULL,
    fact_ids       uuid[] NOT NULL DEFAULT '{}',
    greeting_clip  text NOT NULL DEFAULT '',
    published_by   uuid REFERENCES users ON DELETE SET NULL,
    published_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (employee_id, n),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);
ALTER TABLE employees ADD FOREIGN KEY (workspace_id, live_version_id)
    REFERENCES employee_versions (workspace_id, id) ON DELETE SET NULL (live_version_id);

CREATE TABLE phone_numbers (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    e164               text NOT NULL UNIQUE CHECK (e164 ~ '^\+[1-9][0-9]{7,14}$'),
    provider           text NOT NULL DEFAULT 'vobiz',
    provider_ref       text NOT NULL DEFAULT '',
    employee_id        uuid,
    status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'released')),
    monthly_rent_paise integer NOT NULL DEFAULT 0 CHECK (monthly_rent_paise >= 0),
    rented_from        date,
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id)
);

CREATE TABLE knowledge_sources (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    kind          text NOT NULL CHECK (kind IN ('website', 'file', 'manual')),
    url           text NOT NULL DEFAULT '',
    filename      text NOT NULL DEFAULT '',
    storage_path  text NOT NULL DEFAULT '',
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed')),
    error         text NOT NULL DEFAULT '',
    fetched_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);

-- What the employee may state as fact (voice_agent/facts.py). Only enabled facts reach a call.
CREATE TABLE facts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    source_id     uuid,
    topic         text NOT NULL DEFAULT '',
    text          text NOT NULL CHECK (length(text) > 0),
    keywords      text[] NOT NULL DEFAULT '{}',
    pinned        boolean NOT NULL DEFAULT false,
    enabled       boolean NOT NULL DEFAULT true,
    flagged       boolean NOT NULL DEFAULT false,  -- a risky claim, for the owner to check
    flag_reason   text NOT NULL DEFAULT '',
    created_by    uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, source_id) REFERENCES knowledge_sources (workspace_id, id) ON DELETE SET NULL (source_id)
);
CREATE INDEX facts_employee ON facts (employee_id);
CREATE TRIGGER facts_touch BEFORE UPDATE ON facts FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- ------------------------------------------------------------------ calls and what came of them

CREATE TABLE calls (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id         uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    employee_id          uuid,
    employee_version_id  uuid,
    phone_number_id      uuid,
    provider             text NOT NULL,
    provider_call_id     text NOT NULL,
    direction            text NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    from_number          text NOT NULL DEFAULT '',
    to_number            text NOT NULL DEFAULT '',
    started_at           timestamptz NOT NULL,
    ended_at             timestamptz,
    duration_s           integer CHECK (duration_s >= 0),
    language             text NOT NULL DEFAULT '',
    languages            text[] NOT NULL DEFAULT '{}',
    end_reason           text NOT NULL DEFAULT '',
    recording_path       text NOT NULL DEFAULT '',
    cost_paise           integer NOT NULL DEFAULT 0 CHECK (cost_paise >= 0),
    summary              text NOT NULL DEFAULT '',
    outcome              text NOT NULL DEFAULT '',  -- its values are settled in Phase 2
    created_at           timestamptz NOT NULL DEFAULT now(),
    UNIQUE (provider, provider_call_id),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id),
    FOREIGN KEY (workspace_id, employee_version_id) REFERENCES employee_versions (workspace_id, id) ON DELETE SET NULL (employee_version_id),
    FOREIGN KEY (workspace_id, phone_number_id) REFERENCES phone_numbers (workspace_id, id) ON DELETE SET NULL (phone_number_id)
);
CREATE INDEX calls_started ON calls (workspace_id, started_at DESC);

CREATE TABLE transcript_turns (
    workspace_id  uuid NOT NULL,
    call_id       uuid NOT NULL,
    n             integer NOT NULL CHECK (n >= 0),
    speaker       text NOT NULL CHECK (speaker IN ('caller', 'agent')),
    text          text NOT NULL DEFAULT '',
    language      text NOT NULL DEFAULT '',
    at_ms         integer NOT NULL DEFAULT 0 CHECK (at_ms >= 0),  -- from the start of the call
    interrupted   boolean NOT NULL DEFAULT false,
    guards        jsonb NOT NULL DEFAULT '[]',
    PRIMARY KEY (call_id, n),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE leads (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    call_id        uuid UNIQUE,
    employee_id    uuid,
    caller_number  text NOT NULL DEFAULT '',
    fields         jsonb NOT NULL DEFAULT '{}',  -- what was collected, by employee_fields.key
    outcome        text NOT NULL DEFAULT '',
    assigned_to    uuid REFERENCES users ON DELETE SET NULL,
    done           boolean NOT NULL DEFAULT false,
    done_at        timestamptz,
    done_by        uuid REFERENCES users ON DELETE SET NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id)
);
CREATE INDEX leads_open ON leads (workspace_id, done, created_at DESC);
CREATE TRIGGER leads_touch BEFORE UPDATE ON leads FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

CREATE TABLE unanswered_questions (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    employee_id       uuid,
    call_id           uuid,
    turn_n            integer,
    question          text NOT NULL,
    language          text NOT NULL DEFAULT '',
    resolved_fact_id  uuid,
    dismissed         boolean NOT NULL DEFAULT false,
    created_at        timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id),
    FOREIGN KEY (workspace_id, resolved_fact_id) REFERENCES facts (workspace_id, id) ON DELETE SET NULL (resolved_fact_id)
);
CREATE INDEX unanswered_open ON unanswered_questions (workspace_id, created_at DESC)
    WHERE NOT dismissed AND resolved_fact_id IS NULL;

-- ------------------------------------------------------------------ credits

-- Append-only: the balance is the sum of a workspace's rows. A mistake is corrected with an
-- adjustment row, never by editing one (the dashboard may only read and add).
CREATE TABLE credit_ledger (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    kind             text NOT NULL CHECK (kind IN ('topup', 'call_charge', 'number_rent', 'adjustment', 'refund')),
    amount_paise     bigint NOT NULL CHECK (amount_paise <> 0),  -- credit positive, charge negative
    call_id          uuid,
    phone_number_id  uuid,
    payment_ref      text NOT NULL DEFAULT '',
    note             text NOT NULL DEFAULT '',
    created_by       uuid REFERENCES users ON DELETE SET NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (kind <> 'call_charge' OR (call_id IS NOT NULL AND amount_paise < 0)),
    FOREIGN KEY (workspace_id, call_id) REFERENCES calls (workspace_id, id) ON DELETE SET NULL (call_id),
    FOREIGN KEY (workspace_id, phone_number_id) REFERENCES phone_numbers (workspace_id, id) ON DELETE SET NULL (phone_number_id)
);
CREATE INDEX credit_ledger_workspace ON credit_ledger (workspace_id, created_at DESC);
-- A call is charged once, however often the charge is retried.
CREATE UNIQUE INDEX credit_ledger_one_charge ON credit_ledger (call_id) WHERE kind = 'call_charge';

-- ------------------------------------------------------------------ row-level security

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['employees', 'employee_fields', 'employee_versions', 'phone_numbers',
                           'knowledge_sources', 'facts', 'calls', 'transcript_turns', 'leads',
                           'unanswered_questions', 'credit_ledger'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY workspace_isolation ON %I USING (workspace_id = app_workspace()) '
                   'WITH CHECK (workspace_id = app_workspace())', t);
  END LOOP;
END $$;

-- A user sees their own memberships in every workspace (to list where they can sign in) and
-- the whole membership of the workspace they are in; they change only the latter.
ALTER TABLE memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE memberships FORCE ROW LEVEL SECURITY;
CREATE POLICY members_read ON memberships FOR SELECT
    USING (workspace_id = app_workspace() OR user_id = app_user());
CREATE POLICY members_write ON memberships FOR ALL
    USING (workspace_id = app_workspace()) WITH CHECK (workspace_id = app_workspace());

-- A workspace is visible to its members; only the current one can be changed. Nobody makes
-- or deletes one through the dashboard role yet.
ALTER TABLE workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE workspaces FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_read ON workspaces FOR SELECT
    USING (id = app_workspace()
           OR EXISTS (SELECT 1 FROM memberships m WHERE m.workspace_id = workspaces.id AND m.user_id = app_user()));
CREATE POLICY workspace_update ON workspaces FOR UPDATE
    USING (id = app_workspace()) WITH CHECK (id = app_workspace());

-- ------------------------------------------------------------------ what the dashboard may do

GRANT EXECUTE ON FUNCTION app_workspace(), app_user() TO callvilo_dashboard, callvilo_agent;
GRANT SELECT, UPDATE ON workspaces TO callvilo_dashboard;
GRANT SELECT, INSERT, UPDATE, DELETE ON users, memberships, otp_challenges, sessions TO callvilo_dashboard;
GRANT SELECT, INSERT, UPDATE, DELETE ON employees, employee_fields, phone_numbers, knowledge_sources, facts
    TO callvilo_dashboard;
GRANT SELECT, INSERT ON employee_versions, credit_ledger TO callvilo_dashboard;
-- Calls and transcripts are written by the agent (Phase 2); the dashboard reads them.
GRANT SELECT ON calls, transcript_turns TO callvilo_dashboard;
GRANT SELECT, UPDATE ON leads, unanswered_questions TO callvilo_dashboard;
-- callvilo_agent gets its grants with the routing work (Phase 2).
