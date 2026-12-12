-- 0018: the loss guard (finance step 2). A charged call that cost us more than it was charged
-- (call_finance, 0017) is alerted once: the dashboard claims new ones every minute and writes
-- "finance alert:" to its journal, and emails ALERT_EMAIL when a sender is on.
--
-- claim_loss_alerts(p_limit) marks up to p_limit unalerted loss-making calls from the last 7 days
-- as alerted and returns what the alert needs (no phone numbers, no words of the call). It is the
-- dashboard's only way into call_finance: the table itself stays closed to it, so no customer page
-- can read costs or margins.

CREATE INDEX call_finance_loss_unalerted ON call_finance (created_at)
    WHERE loss_alerted_at IS NULL AND revenue_paise > 0 AND cost_paise > revenue_paise;

CREATE FUNCTION claim_loss_alerts(p_limit integer)
RETURNS TABLE (id bigint, workspace text, started_at timestamptz, seconds integer, tier text, revenue_paise integer,
               cost_paise numeric, cost_complete boolean, cost_estimated boolean, gst_percent numeric, parts jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH picked AS (
        SELECT f.id FROM call_finance f
        WHERE f.loss_alerted_at IS NULL AND f.revenue_paise > 0 AND f.cost_paise > f.revenue_paise
          AND f.created_at > now() - interval '7 days'
        ORDER BY f.created_at LIMIT greatest(p_limit, 0) FOR UPDATE SKIP LOCKED),
    marked AS (
        UPDATE call_finance f SET loss_alerted_at = now() FROM picked WHERE f.id = picked.id RETURNING f.*)
    SELECT m.id, w.name, m.started_at, m.seconds, m.tier, m.revenue_paise, m.cost_paise, m.cost_complete,
           m.cost_estimated, m.gst_percent, m.parts
    FROM marked m JOIN workspaces w ON w.id = m.workspace_id ORDER BY m.started_at
$$;
REVOKE ALL ON FUNCTION claim_loss_alerts(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_loss_alerts(integer) TO callvilo_dashboard;
