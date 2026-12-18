-- Every voice is Cartesia now (18 Dec 2026: the owner's choice, no Sarvam voices on the dashboard).
-- An employee's own settings that name a Sarvam (Bulbul v3) voice take the Cartesia voice of the same
-- kind (dashboard/catalogue.py RETIRED_VOICES). A published version keeps the voice it was published
-- with, and its greeting clip, until the employee is published again.
--
-- Row-level security lets the owner read every workspace's employees (owner_routes) but change only the
-- workspace set in app.workspace_id, so each workspace is set in turn.
DO $$
DECLARE
    ws uuid;
BEGIN
    FOR ws IN SELECT DISTINCT workspace_id FROM employees WHERE voice->>'backend' = 'sarvam' LOOP
        PERFORM set_config('app.workspace_id', ws::text, true);
        UPDATE employees
           SET voice = jsonb_build_object('backend', 'cartesia', 'speaker',
                       CASE voice->>'speaker'
                            WHEN 'kavya' THEN 'akshara'
                            WHEN 'rahul' THEN 'pavan'
                            WHEN 'aditya' THEN 'amrit'
                            ELSE 'divya' END)
         WHERE workspace_id = ws AND voice->>'backend' = 'sarvam';
    END LOOP;
    PERFORM set_config('app.workspace_id', '', true);
END $$;
