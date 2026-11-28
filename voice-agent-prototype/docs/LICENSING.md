# Licensing and telecom compliance (India)

> **Not legal advice.** This is a working checklist of what appears to be required, gathered
> while building. Confirm the whole sequence with a telecom/regulatory lawyer before making
> commercial calls — penalties for getting commercial calling wrong fall on the entity making
> the calls.

The order matters: each step below is gated by the one above it.

## Sequence

- [ ] **1. Incorporation**
  - Everything downstream requires a registered entity. Also blocks BUSINESS_BACKLOG.md.

- [ ] **2. GST registration** — *→ needs incorporation*
  - Needed for invoicing and asked for during telecom registrations.

- [ ] **3. DLT registration as Principal Entity (PE)** — *→ needs incorporation + GST*
  - TRAI's Distributed Ledger Technology platform, on an operator's portal (Jio/Airtel/VI/BSNL).
  - Gets a PE ID used in every subsequent registration.

- [ ] **4. Header and template registration** — *→ needs DLT PE*
  - Register the caller identity (header) and the content templates to be used.
  - Voice content templates are stricter than SMS; expect content review.

- [ ] **5. RTM registration (Registered Telemarketer)** — *→ needs DLT PE*
  - Required if calls are made on behalf of other businesses — which is exactly the SaaS model.
  - Note: needed as soon as customers' calls go out through our infrastructure.

- [ ] **6. SIP carrier / DID numbers** — *→ needs incorporation + RTM*
  - Commercial SIP trunk and a real phone number. Unblocks the telephony work in
    TECHNICAL_BACKLOG.md.
  - Carriers ask for the registrations above as part of KYC.

- [ ] **7. 1600-series numbering (BFSI transactional calls)** — *→ needs SIP carrier*
  - The dedicated series for transactional/service calls from financial entities.
  - Only relevant if a BFSI customer is the wedge; skip otherwise.

- [ ] **8. OSP registration (DoT)** — *status unclear, needs a lawyer*
  - The OSP framework was substantially relaxed in 2020–21 and much of it no longer applies
    to ordinary call-centre operations.
  - **Do not guess this one.** Whether it applies depends on the exact architecture
    (interconnection with PSTN, where the agent sits, whether it is a call centre for others).

## Ongoing obligations (once calling starts)

- [ ] **DND / DNC scrubbing** — check every number against the registry before dialling
- [ ] **Call logs and recordings** — retention as required; also needed for dispute handling
- [ ] **Calling window** — commercial calls restricted to 09:00–21:00
- [ ] **AI disclosure** — the callee should be told they are speaking to an automated system;
      expect this to become explicit regulation, and it is the right default anyway
- [ ] **DPDP Act consent** — lawful basis for processing voice and personal data, consent
      capture, purpose limitation, deletion requests
- [ ] **Consent trail per customer** — as a platform, we must be able to show that *our
      customer* had consent to call the number they uploaded

## Open questions for the lawyer

- [ ] Does OSP registration apply to this architecture at all?
- [ ] As a SaaS platform, are we the RTM, or is each customer?
- [ ] Who is the data fiduciary under DPDP — us, or the customer whose calls we make?
- [ ] Does recorded AI audio in the caller's own voice create any additional disclosure duty?
