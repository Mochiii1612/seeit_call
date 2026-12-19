-- "Discard changes" on the employee page (19 Dec 2026): a version keeps a copy of what the owner
-- could edit when it was published (the employee's own settings, its details to collect and its
-- facts), so the draft can be put back to it. Versions published before this have none, and
-- Discard is unavailable for them until the employee is published once more.
ALTER TABLE employee_versions ADD COLUMN snapshot jsonb;

-- employees.draft_clean_at: when the draft was last put back to the live version (Discard changes).
-- The employee has unpublished changes only if it was edited after that, and after it was published
-- (a trigger sets updated_at on every change, so it cannot simply be set back).
ALTER TABLE employees ADD COLUMN draft_clean_at timestamptz;
