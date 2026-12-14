-- Leads can be deleted from the dashboard (a lead's page: "Delete this lead"), by an owner or a
-- manager (dashboard/leads.py delete_lead). The call and its transcript stay in Conversations; a
-- callback still waiting for that lead is cancelled first (outbound_calls.lead_id is set null on
-- delete, which alone would leave it queued). Editing a lead needs nothing new (UPDATE, 0001).
--
-- Only adds.

GRANT DELETE ON leads TO callvilo_dashboard;
