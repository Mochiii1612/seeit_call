-- Hire flow v2, part 7d: an owner or a manager asks Callvilo to connect a phone number to an
-- employee, while numbers can't be bought from the dashboard (NUMBER_REQUESTS).
--
--   number_requests    one request: which employee, who asked, their note, open / done / cancelled.
--                      At most one open request per employee.
--   close_number_requests   a trigger on phone_numbers: once an employee has an active number,
--                      however it got it (the dashboard's "Answer calls on ...", a purchase, or
--                      ./deploy.sh assign-number), its open request is done.
--
-- Only adds.

CREATE TABLE number_requests (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL,
    employee_id   uuid NOT NULL,
    requested_by  uuid REFERENCES users ON DELETE SET NULL,
    note          text NOT NULL DEFAULT '' CHECK (length(note) <= 300),
    status        text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    closed_at     timestamptz,
    CHECK ((status = 'open') = (closed_at IS NULL)),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX number_requests_one_open ON number_requests (employee_id) WHERE status = 'open';
CREATE INDEX number_requests_workspace ON number_requests (workspace_id, created_at DESC);

ALTER TABLE number_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE number_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON number_requests USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
-- The trigger below runs as the table's owner, whatever workspace (if any) the change was made in.
CREATE POLICY owner_closes ON number_requests FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON number_requests TO callvilo_dashboard;

CREATE FUNCTION close_number_requests()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.employee_id IS NOT NULL AND NEW.status = 'active' THEN
        UPDATE number_requests SET status = 'done', closed_at = now()
        WHERE employee_id = NEW.employee_id AND status = 'open';
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION close_number_requests() FROM PUBLIC;

CREATE TRIGGER close_number_requests AFTER INSERT OR UPDATE OF employee_id, status ON phone_numbers
    FOR EACH ROW EXECUTE FUNCTION close_number_requests();
