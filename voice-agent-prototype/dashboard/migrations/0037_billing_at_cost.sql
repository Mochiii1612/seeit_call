-- Billing at cost (voice_agent/pricing.py, pricing.json "billing": "at_cost"; decided 15 Dec 2026):
-- a top-up keeps a share of itself as Callvilo's fee, written as its own row ('topup_fee', negative, next
-- to its 'topup'), and a call takes what it cost from the credit: one call_charge row, the total only (the
-- customer sees what the call took, not its parts). Our cost by provider stays in call_finance (admin only).

ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_kind_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_kind_check
    CHECK (kind IN ('topup', 'call_charge', 'number_rent', 'adjustment', 'refund', 'number_purchase', 'topup_fee'));
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_fee_negative CHECK (kind <> 'topup_fee' OR amount_paise < 0);
