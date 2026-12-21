-- 0046: Razorpay's webhook (payment.captured, order.paid; dashboard/payments.py). A webhook names an order,
-- not a workspace, and row-level security hides every workspace's orders from the dashboard until it knows
-- which one: this says which, and nothing else. The credit itself is credit_razorpay_payment() (0045), in
-- that workspace's transaction, as when the page confirms a payment.

CREATE FUNCTION payment_order_workspace(p_order text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$ SELECT workspace_id FROM payment_orders WHERE razorpay_order_id = p_order $$;
REVOKE ALL ON FUNCTION payment_order_workspace(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION payment_order_workspace(text) TO callvilo_dashboard;
