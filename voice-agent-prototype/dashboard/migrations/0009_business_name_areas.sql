-- 0009: each employee's own business name, and the areas it serves.
--
--   employees.business_name   what callers hear the business called: in the opening line and
--                             the prompt (dashboard/compose.py). Until now that was the
--                             workspace's name, which a new Google user gets as "<first name>'s
--                             workspace", and a call said exactly that. Set in hire step 2,
--                             prefilled from the website's title when it is read.
--   employees.service_areas   "Areas you serve", at most 40: frozen into each version as
--                             settings.areas, and sent to Sarvam as keyterms when STT_KEYTERMS
--                             is on (voice_agent/stt.py), so callers' areas are heard as written.
--
-- The employees made before this get the workspace's name, which is what they used until now;
-- their updated_at is left alone, so a live one does not show unpublished changes.

ALTER TABLE employees
    ADD COLUMN business_name  text NOT NULL DEFAULT '' CHECK (length(business_name) <= 80),
    ADD COLUMN service_areas  text[] NOT NULL DEFAULT '{}' CHECK (cardinality(service_areas) <= 40);

ALTER TABLE employees DISABLE TRIGGER employees_touch;
UPDATE employees e SET business_name = left(w.name, 80)
FROM workspaces w
WHERE w.id = e.workspace_id AND e.business_name = '';
ALTER TABLE employees ENABLE TRIGGER employees_touch;
