-- Phase 10a (14 Dec 2026): campaigns, the lists of people a business asks its AI employee to call.
--
--   campaigns          one calling job: its name, its kind (what the calls are for), the employee who
--                      calls, and where the owner says the list came from (list_source), with who
--                      declared it and when: the business's word that it may call these people.
--                      The uploaded file is kept as it was read (file_rows), so the owner can change
--                      which column is the phone number without uploading it again.
--   campaign_contacts  one line of that file: the number as an Indian mobile number (+91 and ten
--                      digits), the name, when they last dealt with the business (related_on: an
--                      enquiry, a purchase, a visit), the other columns (fields), and why it was left
--                      out, if it was: not a phone number, the same number again, or on the
--                      do-not-call list.
--
-- Nothing here calls anyone: placing the calls is Phase 10c. Whether a contact may be called from an
-- ordinary number or needs a 140-series one depends on the campaign's kind, the list's source and
-- related_on, and is worked out by dashboard/campaigns.py when the page is shown.
--
-- A campaign and its contacts go when the owner deletes it, or with the workspace.
--
-- Only adds.

CREATE TABLE campaigns (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    kind          text NOT NULL CHECK (kind IN ('sales', 'follow_up', 'reminder', 'payment', 'renewal', 'win_back',
                                                'feedback', 'offer')),
    employee_id   uuid,
    status        text NOT NULL DEFAULT 'draft'
                  CHECK (status IN ('draft', 'running', 'paused', 'finished', 'stopped')),
    list_source   text NOT NULL CHECK (list_source IN ('enquiries', 'customers', 'opted_in', 'other')),
    declared_by   uuid REFERENCES users ON DELETE SET NULL,
    declared_at   timestamptz NOT NULL,
    file_name     text NOT NULL DEFAULT '' CHECK (length(file_name) <= 120),
    file_rows     jsonb,
    columns       jsonb NOT NULL DEFAULT '{}',
    created_by    uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id)
);
CREATE INDEX campaigns_workspace ON campaigns (workspace_id, created_at DESC);
CREATE TRIGGER campaigns_touch BEFORE UPDATE ON campaigns FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

CREATE TABLE campaign_contacts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    campaign_id   uuid NOT NULL,
    row_n         integer NOT NULL CHECK (row_n > 0),
    name          text NOT NULL DEFAULT '' CHECK (length(name) <= 80),
    number        text CHECK (number ~ '^\+91[6-9][0-9]{9}$'),
    raw_number    text NOT NULL DEFAULT '' CHECK (length(raw_number) <= 40),
    related_on    date,
    fields        jsonb NOT NULL DEFAULT '{}',
    skipped       text NOT NULL DEFAULT '' CHECK (skipped IN ('', 'bad_number', 'duplicate', 'do_not_call')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((skipped = 'bad_number') = (number IS NULL)),
    FOREIGN KEY (workspace_id, campaign_id) REFERENCES campaigns (workspace_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX campaign_contacts_one_number ON campaign_contacts (campaign_id, number) WHERE skipped = '';
CREATE INDEX campaign_contacts_campaign ON campaign_contacts (campaign_id, row_n);

ALTER TABLE campaigns ENABLE ROW LEVEL SECURITY;
ALTER TABLE campaigns FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON campaigns USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON campaigns FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON campaigns TO callvilo_dashboard;

ALTER TABLE campaign_contacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE campaign_contacts FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON campaign_contacts USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON campaign_contacts FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, DELETE ON campaign_contacts TO callvilo_dashboard;
