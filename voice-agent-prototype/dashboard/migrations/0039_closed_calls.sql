-- Closed calls (17 Dec 2026): a call to a number whose employee is paused, or that has no live employee,
-- is no longer answered by the server's own employee (EMPLOYEE, which was the solar one). The caller hears
-- the closed line ("Sorry, we can't take your call right now. Please call again later.") and the call ends
-- (voice_agent/routing.py, Picked.closed). Such a call is written with outcome 'closed': a call on the
-- Conversations page ("Missed – employee paused"), never a lead, never charged.
--
--   calls.outcome / leads.outcome   'closed' added ('closed' leads are never written; the leads check keeps
--                                   the two lists the same)
--   call_finance.not_charged        'closed': why the call earned nothing

ALTER TABLE calls DROP CONSTRAINT calls_outcome;
ALTER TABLE calls ADD CONSTRAINT calls_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number', 'no_credit',
                       'closed'));
ALTER TABLE leads DROP CONSTRAINT leads_outcome;
ALTER TABLE leads ADD CONSTRAINT leads_outcome
    CHECK (outcome IN ('', 'booked', 'call_back', 'just_asking', 'not_interested', 'wrong_number', 'no_credit',
                       'closed'));

ALTER TABLE call_finance DROP CONSTRAINT call_finance_not_charged_check;
ALTER TABLE call_finance ADD CONSTRAINT call_finance_not_charged_check
    CHECK (not_charged IN ('', 'credits_off', 'no_credit', 'fallback', 'not_connected', 'pricing_error', 'closed'));
