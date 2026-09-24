# Trana — marketing site

Landing page for **Trana**, an AI voice-calling agent for Indian businesses: it calls new
leads back within seconds and answers the calls a team misses, holding the conversation in
Hindi, Telugu and English — usually all three in the same sentence.

This repository is **the marketing site only**. There is no telephony, no payments, and no
database. The Express server exists so a real backend can grow into it without moving the
frontend.

## Structure

```
trana/
├── client/                  React (Vite) + Tailwind v4 — everything visual
│   ├── index.html           fonts, meta, favicon
│   ├── vite.config.js       dev server + /api proxy to Express
│   └── src/
│       ├── App.jsx          page composition; sections are added here in order
│       ├── index.css        design tokens (@theme) — palette, type, motion
│       ├── lib/api.js       the only place the client calls the backend
│       └── components/
│           ├── SiteHeader.jsx
│           ├── Hero.jsx
│           ├── CallCard.jsx      sample code-mixed call shown in the hero
│           ├── ContactSection.jsx
│           ├── ContactForm.jsx   posts to /api/contact
│           ├── SiteFooter.jsx
│           ├── Wordmark.jsx
│           └── ui/Button.jsx
│
└── server/                  Node + Express — deliberately minimal
    ├── src/index.js         serves client/dist, mounts the API
    ├── src/routes/contact.js  POST /api/contact — validate, then hand to leads.js
    └── src/leads.js         the one seam where a database goes later
```

The split is strict: the client never hard-codes a backend host, and the server knows
nothing about the page beyond where the build lives.

## Running it

Install everything once:

```bash
npm run install:all
```

### Development (what you want day to day)

```bash
npm run dev
```

Two processes start together:

| | |
|---|---|
| **http://localhost:5173** | Vite dev server — **open this one**. Hot reload. |
| http://localhost:3001 | Express API |

Vite proxies `/api/*` through to Express, so the contact form works in development with no
CORS setup and no environment variables.

To run them separately: `npm run dev:client` and `npm run dev:server`.

### Production-style (one server, one port)

```bash
npm run build     # builds client/ into client/dist
npm start         # Express serves the build and the API on :3001
```

Open **http://localhost:3001**. If you run `npm start` without building first, the server
says so instead of serving a blank page.

Set a different port with `PORT=4000 npm start`.

## The API

One endpoint, and it is a stub.

**`POST /api/contact`**

```jsonc
// request
{ "name": "Priya Sharma", "business": "Sunrise Properties",
  "phone": "+91 98765 43210", "email": "priya@sunrise.in", "message": "..." }

// 201
{ "ok": true, "id": "8bd583f8-…" }

// 400 — per-field, keyed to the form inputs
{ "ok": false, "message": "Please check the highlighted fields.",
  "errors": { "phone": "That does not look like a working phone number." } }
```

`name`, `business` and `phone` are required; `email` and `message` are optional. Validation
runs on both sides — the client copy is for a fast answer, the server copy is the authority.

What it does with a valid submission: prints it to stdout and appends a line to
`server/data/leads.jsonl` (gitignored), so an enquiry taken during a demo is not lost when
the terminal scrolls. **That file is a holding pen, not a database.**

Also present: `GET /api/health`, a honeypot field that silently absorbs bots, and a crude
in-memory rate limit of 5 submissions per minute per IP.

### Adding a real backend later

- **Storage** — rewrite `saveLead()` in `server/src/leads.js`. Nothing else changes.
- **More endpoints** — add routers next to `routes/contact.js` and mount them in
  `src/index.js`. Unknown `/api/*` paths already return JSON 404s rather than HTML.
- **Notifications, CRM, email** — call them from the route after `saveLead()` resolves;
  the `TODO` marking the spot is in `routes/contact.js`.

## Design notes

Deliberate choices, recorded so they do not get undone by accident:

- **Palette** — a deep navy-black canvas (`ink`) with one live-signal jade accent, the
  colour of a connected line, and amber used sparingly. It reads as infrastructure rather
  than as a consumer app. All tokens are in `client/src/index.css` under `@theme`; no colour
  is hard-coded in a component.
- **Type** — Sora for display, IBM Plex Sans for body. Plex was picked because it has a real
  Devanagari sibling, so the Hindi on the page sets in the same family instead of a system
  fallback; Telugu falls through to Noto Sans Telugu. The font stack does this per-glyph, so
  a code-mixed sentence needs no per-script markup.
- **Accessibility** — skip link, one visible focus style everywhere, labels tied to inputs,
  errors announced and focused, `lang` on every non-English line, and a global
  `prefers-reduced-motion` block that kills animation and smooth scrolling.
- **Layout** — mobile-first, single column until `sm`/`lg`. Hairline borders and small radii
  rather than a stack of rounded cards.

## Status

Built: scaffold, hero, contact form, Express stub.

Still to come, in page order: value props, how it works, feature grid, comparison table, use
cases, pricing. Each slots into `App.jsx` between `<Hero />` and `<ContactSection />`, and
`NAV_LINKS` in `SiteHeader.jsx` fills in as they land.
