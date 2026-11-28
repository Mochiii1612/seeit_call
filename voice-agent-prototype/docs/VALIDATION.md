# Validation — the actual bottleneck

> **This file is the constraint, not the code.** The prototype already holds a real
> conversation in Hindi, Telugu and English at ~1.8 s voice-to-voice. What is missing is
> not features — it is one person who has said "yes, I would pay for this, for *that*".
>
> Every item in TECHNICAL_BACKLOG.md and BUSINESS_BACKLOG.md gets easier, cheaper, or
> becomes unnecessary once these questions are answered. The hallucination problem, for
> example, is unsolvable in general and often trivial inside one narrow vertical.

None of this is coding work. It is phone calls and conversations.

## In order

- [ ] **Decide the differentiation / wedge** — *decision needed, blocks almost everything*
  - "AI voice agent" is a crowded category. What do we do that the customer cannot get from
    an existing vendor?
  - The strongest candidate from what is built: genuinely good **code-mixed Hindi/Telugu/English**
    on the phone, where most competitors are English-first.
  - Blocks: marketing website, demo script, pricing, and how much of the hallucination work
    is even needed.

- [ ] **List specific reachable customer segments** — *small, do this week*
  - Not "SMBs". Named categories where someone will pick up the phone: diagnostic labs,
    coaching institutes, real-estate brokers, clinics, loan recovery agencies, travel desks.
  - For each: who answers their phone today, how many calls a day, what it costs them now.
  - Prioritize by reachability — a warm introduction beats a better-fitting stranger.

- [ ] **5–10 customer validation conversations** — *HIGHEST VALUE ITEM*
  - Ask what they do today and what it costs, not whether they like the idea. Do not demo first.
  - Listen for: which calls are repetitive, what a missed call costs, who currently makes them,
    whether language mixing is actually a problem for them.
  - Target: 5 conversations before writing any more product code.

- [ ] **Demo script + one-pager** — *→ needs the wedge decided*
  - A 2-minute call that shows one job done well, in the customer's own language, with no
    open-ended questions where it can hallucinate.
  - The one-pager is what gets forwarded internally after the call.

- [ ] **One paying pilot** — *→ needs conversations + demo*
  - Even a small amount paid manually by bank transfer counts. Payment is the signal.
  - **Do not build the billing layer before this.** Invoice by hand for the first customers.

- [ ] **Choose one vertical to own** — *→ needs pilot signal*
  - Pick after the pilot shows where the pull actually is, not before.
  - Owning one vertical makes the grounding problem tractable, shortens the demo, and gives
    the marketing site something specific to say.

## Sanity check before writing more code

If the answer to "who is this for and what will they pay for" is still unclear, the right
next task is a phone call, not a pull request.
