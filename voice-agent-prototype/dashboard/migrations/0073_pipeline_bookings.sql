-- Bookings and admissions (29 Dec 2026, the Live Campaign Monitor's phase 4; dashboard/pipeline_bookings.py).
-- What the team has booked, kept apart from what a call suggested: an interested student is not a booking, and a
-- booking is not an admission. Only the team writes these rows (the Bookings page, a person's page, Set meeting,
-- Mark enrolled); nothing a call says makes one.
--   track       counselling (a student or a parent), meeting (a college HOD), admission (a student)
--   status      counselling: requested, pending (confirmation), confirmed, rescheduled, cancelled, completed, no_show
--               meeting: requested, booked, completed, follow_up, cancelled
--               admission: interested, application, documents (pending), confirmed, withdrawn
--   at          when it is (counselling and meetings); a batch for an admission
--   run_id      the person's calling run when it was made (the Live page counts a run's bookings)
-- A person has at most one open booking a track (open: not cancelled, completed, no-show or withdrawn), and one
-- admission.
CREATE TABLE pipeline_bookings (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    person_id        uuid NOT NULL,
    track            text NOT NULL CHECK (track IN ('counselling', 'meeting', 'admission')),
    status           text NOT NULL,
    at               timestamptz,
    mode             text NOT NULL DEFAULT '' CHECK (mode IN ('', 'in_person', 'phone', 'online')),
    batch_id         uuid,
    assignee         uuid REFERENCES users ON DELETE SET NULL,
    note             text NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    run_id           uuid REFERENCES pipeline_runs ON DELETE SET NULL,
    created_by       uuid REFERENCES users ON DELETE SET NULL,
    created_by_name  text NOT NULL DEFAULT '' CHECK (length(created_by_name) <= 120),
    updated_by_name  text NOT NULL DEFAULT '' CHECK (length(updated_by_name) <= 120),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, batch_id) REFERENCES pipeline_batches (workspace_id, id) ON DELETE SET NULL (batch_id),
    CHECK ((track = 'counselling' AND status IN ('requested', 'pending', 'confirmed', 'rescheduled', 'cancelled',
                                                 'completed', 'no_show'))
        OR (track = 'meeting' AND status IN ('requested', 'booked', 'completed', 'follow_up', 'cancelled'))
        OR (track = 'admission' AND status IN ('interested', 'application', 'documents', 'confirmed', 'withdrawn'))),
    CHECK (track = 'admission' OR batch_id IS NULL),
    CHECK (track <> 'admission' OR at IS NULL)
);
CREATE UNIQUE INDEX pipeline_bookings_one_open ON pipeline_bookings (person_id, track)
    WHERE status NOT IN ('cancelled', 'completed', 'no_show', 'withdrawn') AND track <> 'admission';
CREATE UNIQUE INDEX pipeline_bookings_one_admission ON pipeline_bookings (person_id) WHERE track = 'admission';
CREATE INDEX pipeline_bookings_list ON pipeline_bookings (workspace_id, track, status, at);
CREATE INDEX pipeline_bookings_run ON pipeline_bookings (run_id) WHERE run_id IS NOT NULL;
CREATE TRIGGER pipeline_bookings_touch BEFORE UPDATE ON pipeline_bookings
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

ALTER TABLE pipeline_bookings ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_bookings FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON pipeline_bookings USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON pipeline_bookings FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE ON pipeline_bookings TO callvilo_dashboard;
