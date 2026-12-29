-- The lifecycle plan's part 6 (29 Dec 2026): the team's open to-dos made before part 4 (migrations/0068) get the
-- priority and reason their kind has now (dashboard/pipeline.py TASK_PRIORITY), so a fee question made yesterday is
-- as high as one made today. Only open team to-dos with no priority yet; anything else is left as it is.
UPDATE pipeline_tasks t SET priority = x.priority, reason = x.reason
  FROM (VALUES ('price_callback', 'high', 'Asked about the fee: only the team talks about fees'),
               ('handoff', 'high', 'Needs someone from the team'),
               ('confirm_meeting', 'high', 'A meeting day agreed on the call'),
               ('call_back', 'medium', 'A call back agreed on the call'),
               ('fix_meeting', 'medium', 'A college interested in campus training'),
               ('follow_up_phone', 'medium', 'No WhatsApp: the team follows up by phone'),
               ('review_resume', 'medium', 'Their resume came on WhatsApp'),
               ('review_file', 'low', 'A file came on WhatsApp')) AS x (kind, priority, reason)
 WHERE t.kind = x.kind AND t.status = 'open' AND t.owner = 'team' AND t.priority = '' AND t.reason = '';
