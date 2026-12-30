-- The business profile and what the business offers (30 Dec 2026, AI Employee 2.0 phase 4; dashboard/business.py,
-- dashboard/industries.py).
--   workspaces.industry       the business's industry (dashboard/catalogue.py INDUSTRIES key); '' until picked, when
--                             the Business page suggests the first employee's
--   workspaces.profile        what every AI employee says about the business: about, locations, hours, phone, email,
--                             website, languages, speaking (how it likes callers spoken to); the prompt's "# Profile"
--                             section at each employee's next publish
--   workspaces.offer_label    what the business calls what it offers ("Courses", "Properties", "Job roles"); '' = the
--                             industry's suggestion
--   workspaces.offer_fields   the details each offering has, the business's own (seeded from its industry, changed
--                             freely): [{"key", "label", "price": bool}]
--   offerings                 one product, service, course, property, department, job role ...: one generic record for
--                             every industry, with its details in `details` (offer_fields keys). Only 'approved' ones
--                             reach calls ("# Offerings"); employee_id NULL = every AI employee of the business
ALTER TABLE workspaces ADD COLUMN industry text NOT NULL DEFAULT '' CHECK (length(industry) <= 30);
ALTER TABLE workspaces ADD COLUMN profile jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(profile) = 'object');
ALTER TABLE workspaces ADD COLUMN offer_label text NOT NULL DEFAULT '' CHECK (length(offer_label) <= 40);
ALTER TABLE workspaces ADD COLUMN offer_fields jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(offer_fields) = 'array');
ALTER TABLE workspaces ADD COLUMN profile_at timestamptz;

CREATE TABLE offerings (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    employee_id   uuid,
    name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    category      text NOT NULL DEFAULT '' CHECK (length(category) <= 60),
    description   text NOT NULL DEFAULT '' CHECK (length(description) <= 600),
    details       jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(details) = 'object'),
    status        text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved')),
    position      integer NOT NULL DEFAULT 0,
    created_by    uuid REFERENCES users ON DELETE SET NULL,
    updated_by    uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX offerings_by_workspace ON offerings (workspace_id, position, created_at);
CREATE TRIGGER offerings_touch BEFORE UPDATE ON offerings FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

ALTER TABLE offerings ENABLE ROW LEVEL SECURITY;
ALTER TABLE offerings FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON offerings USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON offerings FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON offerings TO callvilo_dashboard;
