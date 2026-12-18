-- Hiring in six steps (18 Dec 2026 designs): chat, draft, review, test call, phone number, publish.
--   employees.hire_step       also 'test', 'number' and 'publish': the furthest step a draft has reached
--   employees.hire_number     the number picked on the Phone number step (E.164), put on the employee
--                             when it is published: a number on a draft would be answered by no one
--   employees.hire_number_move  that number is one another employee answers, moved here at publish
ALTER TABLE employees DROP CONSTRAINT employees_hire_step_check;
ALTER TABLE employees ADD CONSTRAINT employees_hire_step_check
    CHECK (hire_step IN ('business', 'drafting', 'review', 'test', 'number', 'publish', 'done'));
ALTER TABLE employees
    ADD COLUMN hire_number      text NOT NULL DEFAULT '' CHECK (length(hire_number) <= 20),
    ADD COLUMN hire_number_move boolean NOT NULL DEFAULT false;
