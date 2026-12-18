-- How an employee talks (19 Dec 2026 designs, Call settings "Script style"): professional (the
-- default, the template's own style as written), friendly or brief. Friendly and brief add one line
-- to the prompt's Style section when it is published.
ALTER TABLE employees
    ADD COLUMN script_style text NOT NULL DEFAULT 'professional'
        CHECK (script_style IN ('professional', 'friendly', 'brief'));
