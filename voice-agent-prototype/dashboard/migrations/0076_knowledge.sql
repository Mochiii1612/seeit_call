-- Knowledge you can trust (29 Dec 2026, AI Employee 2.0 phase 2; voice_agent/prices.py, dashboard/knowledge_health.py).
--   workspaces.price_policy   how the business's AI employees talk about prices: say (the prices in their facts,
--                             as before), ranges (a starting price or range only) or team (never a price: the
--                             team explains); the prompt's "# Prices" section at each one's next publish
--   employees.price_policy    an employee's own choice; '' follows the business's
--   facts.verified_at / verified_by   when, and by whom, the owner last marked the fact checked
--   facts.expires_on          the last day the fact is true (an offer, a batch, a season): from the next day it is
--                             left out of a publish, and the Knowledge tab says so
--   unanswered_questions.kind 'price': a caller asked the price of an employee that never says one (team), for
--                             the team to call back; '' a question its facts couldn't answer, as before
ALTER TABLE workspaces ADD COLUMN price_policy text NOT NULL DEFAULT 'say'
    CHECK (price_policy IN ('say', 'ranges', 'team'));
ALTER TABLE employees ADD COLUMN price_policy text NOT NULL DEFAULT ''
    CHECK (price_policy IN ('', 'say', 'ranges', 'team'));

ALTER TABLE facts ADD COLUMN verified_at timestamptz;
ALTER TABLE facts ADD COLUMN verified_by uuid REFERENCES users ON DELETE SET NULL;
ALTER TABLE facts ADD COLUMN expires_on date;

ALTER TABLE unanswered_questions ADD COLUMN kind text NOT NULL DEFAULT '' CHECK (kind IN ('', 'price'));
