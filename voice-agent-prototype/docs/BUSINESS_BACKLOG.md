# Business backlog

_Updated 2026-09-16._ The commercial layer around the prototype. Almost none of this is
worth starting before VALIDATION.md has answers — building billing for a product nobody
has agreed to buy is the classic way to waste a quarter.

Dependency shorthand: **→ needs X first**.

## Foundation (blocks everything else)

- [ ] **Incorporation** — *not started*
  - Blocks: bank account, GST, payment gateway, SIP carrier, DLT registration, any invoice.
  - Nothing else in this file or LICENSING.md can complete until this exists.
  - Decide the structure (private limited vs LLP vs proprietorship) before filing; the
    telecom registrations assume a company.

- [ ] **GST registration** — *→ needs incorporation*
  - Required for B2B invoicing and for the DLT/telecom chain.

- [ ] **Company bank account** — *→ needs incorporation*
  - Required by the payment gateway and by any provider on a business plan.

## Product plumbing (only after a pilot agrees to pay)

- [ ] **Auth / login** — *not started*
  - Today there is no user concept at all; the web UI is single-user and local.

- [ ] **Multi-tenant database** — *→ needs auth*
  - Per-customer isolation of calls, transcripts, settings, and usage.
  - Depends on the technical concurrency work (TECHNICAL_BACKLOG.md), not just schema.

- [ ] **Customer dashboard** — *→ needs auth + multi-tenant DB*
  - Call history, transcripts, usage, configuration.

- [ ] **Credit system** — *→ needs dashboard + metering*
  - Prepaid balance, deduction per call/minute, low-balance handling, top-ups.

- [ ] **API-cost metering per customer** — *→ needs multi-tenant DB*
  - Provider keys are shared across customers, so cost must be attributed per call:
    Sarvam seconds, Groq tokens, Cartesia characters.
  - The pipeline already reports Groq prompt/completion tokens per turn; STT seconds and TTS
    characters are not tracked yet.
  - **Get this right before billing anything** — every downstream number depends on it.

- [ ] **Commission / revenue-split workflow** — *→ needs accurate metering*
  - Cannot be built on estimated costs; needs the metering above to be trustworthy first.

- [ ] **Payment gateway** — *→ needs incorporation + bank account*
  - Razorpay/Stripe-style integration, invoices, GST on invoices.
  - 21 Dec 2026: Razorpay Standard Checkout built for top-ups, working with test keys (docs/HANDOFF.md).
    The payment.captured webhook too. Live keys, invoices and GST still wait for incorporation and a bank account.

## Go-to-market

- [ ] **Marketing website** — *→ needs the differentiation decided (VALIDATION.md)*
  - Blocked on knowing what to claim. A site that says "AI voice agent" competes with
    everyone; a site that names one vertical and one pain sells.

- [ ] **Provider plan upgrades** — *→ needs paying customers*
  - Groq's on-demand tier is 8,000 tokens/minute and 1,000 requests/day, which is a hard
    ceiling on concurrent calls (see STATUS.md).
  - Same review needed for Sarvam and Cartesia rate limits and per-minute pricing.
  - Do this when real usage justifies it, not before.
