# Hand-off notes between the two tracks

Short notes for whoever works on the other part. Newest first.

## 12 Dec 2026: Phase 5c (numbers and KYC) → Phase 5b (admin area)

**There are no admin pages on app.callvilo.tech.** We are not adding an `ADMIN_EMAILS` list or any
admin route to the customer dashboard. Admin views for numbers and KYC belong in the admin area
you are building for Phase 5b, the one reached through an SSH tunnel.

### What exists after step 1

- **Tables (migration `0015_numbers.sql`).**
  - `vobiz_subaccounts` has one row per workspace: the Vobiz *customer_use* sub-account's Auth ID
    (`SA_…`), `kyc_status`, `calls_blocked` and `kyc_checked_at`.
  - `number_orders` has one row per number a workspace asks for: the quoted price, Vobiz's fees
    (both in paise), `status`, `error` and the employee it is for.
  - Nothing writes to either table yet. The dashboard role can only `SELECT`, and row-level security
    limits it to its own workspace. An admin view needs to read across workspaces, so it should
    connect as its own role, not as `callvilo_dashboard`.
- **No sub-account tokens are stored anywhere.** We drive Vobiz with the master Auth ID and token
  only. These live in `/opt/callvilo/dashboard.env` as `VOBIZ_AUTH_ID` and `VOBIZ_AUTH_TOKEN`, and
  `./deploy.sh vobiz-key` writes them. Please don't add a column for a sub-account's token.
- **Vobiz client: `dashboard/vobiz_api.py`.**
  - `MockVobiz` handles everything: inventory, sub-accounts, KYC status, purchase, assignment to an
    Application, and release.
  - `LiveInventory` only reads Vobiz's inventory. It has no method that changes anything.
  - Two switches choose between them: `VOBIZ_INVENTORY` (mock or live) and `VOBIZ_API` (mock only
    for now).
- **Pricing: `number_price` in `voice_agent/assets/pricing.json`.** It is either a flat price
  (default ₹649 a month, ₹0 setup) or Vobiz's fee plus a margin. `dashboard/numbers.py` calculates
  it with `quote()`.
- **Admin listing in a terminal, until your area has a page:** `./deploy.sh vobiz-numbers [digits]`
  prints the numbers for sale exactly as the dashboard sees them, including Vobiz's fees and our
  price.

### What your admin area will probably want later (from step 2 on)

- Every workspace's sub-account and its KYC status, with a way to re-check one.
- Orders that are stuck or failed (`number_orders.status` / `error`), and refunds.
- Numbers on Vobiz that are not in `phone_numbers`, and the reverse (a reconciliation view).

Tell us the role or connection your admin area uses, so later migrations can grant it what it
needs. We will add a note here whenever a table you might read changes.
