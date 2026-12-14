# Number renewal and release: design notes

Status: design only, nothing built. Today a number whose rent goes unpaid stops answering
(6 PM India time on its rent date; see HANDOFF.md, 13 Dec "Phase 8"). It is never released by
itself: a release is an admin decision (`./deploy.sh numbers-admin release`).

## What Vobiz has told us (support's written answers, 15 Dec 2026)

- **Renewal** is charged exactly at purchase time + 30 days. This matches `next_billing_date` in
  `GET /numbers`, which is a UTC timestamp.
- **Wallet below zero.** The wallet can go negative. Below zero, outgoing calls fail.
  - Inbound calls below zero: unknown (asked).
- **Failed renewal** (wallet short at renewal time): unknown (asked). Vobiz offered no grace period,
  only Auto Recharge and low-balance emails.
- **Release fee.** It is waived or reduced only with a minimum-commitment contract. Assume **₹700 a
  release** for every number we buy (Vobiz's API reported ₹700 on all inventory numbers on 12 Dec).
  A release fee is more than a month's renewal (about ₹590 with GST).
- **pending_release.** A number in pending_release is **not charged a renewal**.
  - The release can be cancelled within 24 h, and the number then re-attached to our Application.
  - After 24 h, recovery isn't guaranteed: the number spends 45 days in quarantine, and the carrier
    may hand it out.
- **Calls stop as soon as the release is sent.** Plan for the number being dead from that moment,
  not when the 24 h window ends.
- **Card recharges** of the Vobiz wallet take 24-48 h to settle.

## From Vobiz's API docs (13 Dec 2026 research)

- Release: `DELETE /Account/{auth_id}/numbers/{e164}`.
  - Without `immediate=true`, the number goes to pending_release for 24 h, and the release can be
    cancelled with `POST .../cancel-release`, which refunds the fee.
  - `immediate=true` releases at once and can't be cancelled. **Never use it.**
- The release fee comes back per number in the API (`release_fee`), and it differs by number: ₹0
  on our existing number, ₹700 on new ones.

## Decisions (15 Dec 2026)

Everything is timed from **each number's Vobiz renewal time** (`next_billing_date`, purchase time +
30 days). The separate 6 PM India-time rent stop is dropped from this design. It stays in the code
(`rent_notices.py`, migration 0023) until this is built.

1. **Payment due:** 2 days before the number's renewal time.
2. **Release:** if the customer still hasn't paid, the release is sent (never `immediate`)
   **6 hours before the renewal time**.
   - The number is then in pending_release when the renewal falls due, so Vobiz charges no renewal.
   - The 6 hours leave room to retry a failed or slow API call.
   - Calls stop when the release is sent.
3. **Reminders** at 7, 3 and 1 day before the payment is due each state the **exact date and time
   of the release** (India time).
4. **Paying within the 24 h window:** we cancel the release (Vobiz refunds our ₹700) and re-attach
   the number to our Application and to the customer's employee. **The customer is not charged for
   the release.** After 24 h the number is gone, and the customer would need a new one.
5. **Wallet alert:** Vobiz must cover our number renewals due in the next **5 days** (was 3), since
   card top-ups can take 48 h to settle. This is the default of `WALLET_RENEWAL_DAYS` in
   `dashboard/config.py`; `./deploy.sh wallets renewal <days>` overrides it on the server.

## Open points for when this is built

- Our own numbers are never released automatically. Every release and cancel-release is logged,
  and none is sent, not even a test, without the owner's approval.
- Between "payment due" and the release (2 days less 6 hours), does the number keep answering, or
  stop as it does today? Not decided.
- Waiting on Vobiz: inbound calls when the wallet is below zero, and what happens when a renewal
  fails.
