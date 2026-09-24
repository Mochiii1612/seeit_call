import express from "express";
import { saveLead } from "../leads.js";

const router = express.Router();

const LIMITS = { name: 120, business: 160, phone: 24, email: 200, message: 1200 };

const clean = (value, max) => (typeof value === "string" ? value.trim().slice(0, max) : "");

// Mirrors client/src/components/ContactForm.jsx. The client copy is for speed;
// this one is the authority, because anything can POST here.
function validate(body) {
  const values = {
    name: clean(body.name, LIMITS.name),
    business: clean(body.business, LIMITS.business),
    phone: clean(body.phone, LIMITS.phone),
    email: clean(body.email, LIMITS.email),
    message: clean(body.message, LIMITS.message),
  };

  const errors = {};

  if (!values.name) errors.name = "Please tell us your name.";
  if (!values.business) errors.business = "Let us know which business this is for.";

  const phone = values.phone.replace(/[\s()-]/g, "");
  if (!phone) {
    errors.phone = "We need a number to call you back on.";
  } else if (!/^(\+?91)?[6-9]\d{9}$/.test(phone) && !/^\+\d{8,15}$/.test(phone)) {
    errors.phone = "That does not look like a working phone number.";
  }

  if (values.email && !/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(values.email)) {
    errors.email = "That email address looks incomplete.";
  }

  return { values, errors };
}

// Crude in-memory throttle: enough to stop a loop hammering the form, and it
// resets on restart. Real rate limiting belongs at the proxy later.
const WINDOW_MS = 60_000;
const MAX_PER_WINDOW = 5;
const hits = new Map();

function rateLimited(ip) {
  const now = Date.now();
  const recent = (hits.get(ip) || []).filter((t) => now - t < WINDOW_MS);
  recent.push(now);
  hits.set(ip, recent);

  if (hits.size > 5000) hits.clear();

  return recent.length > MAX_PER_WINDOW;
}

router.post("/", async (req, res, next) => {
  try {
    const body = req.body ?? {};

    // Honeypot. Bots fill every field; people never see this one.
    if (typeof body.website === "string" && body.website.trim() !== "") {
      console.warn("[contact] honeypot tripped, dropping submission");
      return res.status(200).json({ ok: true, id: null });
    }

    if (rateLimited(req.ip)) {
      return res.status(429).json({
        ok: false,
        message: "That is a lot of enquiries at once. Give it a minute and try again.",
      });
    }

    const { values, errors } = validate(body);

    if (Object.keys(errors).length > 0) {
      return res.status(400).json({
        ok: false,
        message: "Please check the highlighted fields.",
        errors,
      });
    }

    const lead = await saveLead({
      ...values,
      source: "landing-page",
      userAgent: req.get("user-agent") || null,
    });

    // TODO when a backend exists: persist to a database, notify sales,
    // and send an acknowledgement. Nothing else here needs to change.
    return res.status(201).json({ ok: true, id: lead.id });
  } catch (error) {
    return next(error);
  }
});

router.all("/", (req, res) => {
  res.set("Allow", "POST");
  res.status(405).json({ ok: false, message: "Use POST to submit an enquiry." });
});

export default router;
