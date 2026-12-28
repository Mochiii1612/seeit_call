-- A Pipeline WhatsApp that Meta accepts and then reports failed is a failed try, not "Sent" (28 Dec 2026).
--
--   pipeline_tasks   wamid: the message a WhatsApp to-do sent. Meta's status webhook names it; a 'failed' status
--                    for it (dashboard/whatsapp.py -> pipeline_whatsapp.delivery_failed) reopens the to-do to be
--                    tried again in 30 minutes, or after 3 tries gives it to the team. On 28 Dec the resume request
--                    to the owner's phone was accepted, then failed with 131042 (no payment method on the WhatsApp
--                    account), and stayed "Sent on WhatsApp" with its follow-up clocks running.

ALTER TABLE pipeline_tasks ADD COLUMN wamid text NOT NULL DEFAULT '' CHECK (length(wamid) <= 200);
CREATE INDEX pipeline_tasks_wamid ON pipeline_tasks (workspace_id, wamid) WHERE wamid <> '';
