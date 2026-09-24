import { useId, useRef, useState } from "react";
import { submitContact } from "../lib/api.js";
import Button from "./ui/Button.jsx";

const EMPTY = { name: "", business: "", phone: "", email: "", message: "", website: "" };

// Same rules the server applies. The client copy exists to answer fast, not to
// be the authority — server/src/routes/contact.js validates independently.
function validate(values) {
  const errors = {};

  if (!values.name.trim()) errors.name = "Please tell us your name.";
  if (!values.business.trim()) errors.business = "Let us know which business this is for.";

  const phone = values.phone.replace(/[\s()-]/g, "");
  if (!phone) {
    errors.phone = "We need a number to call you back on.";
  } else if (!/^(\+?91)?[6-9]\d{9}$/.test(phone) && !/^\+\d{8,15}$/.test(phone)) {
    errors.phone = "That does not look like a working phone number.";
  }

  const email = values.email.trim();
  if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) {
    errors.email = "That email address looks incomplete.";
  }

  return errors;
}

const FIELD_ORDER = ["name", "business", "phone", "email", "message"];

const INPUT_BASE =
  "w-full rounded-sm border bg-ink-soft px-3.5 py-3 text-[0.95rem] text-chalk " +
  "placeholder:text-mist/50 transition-colors hover:border-line-bright focus:border-jade";

function Field({ id, label, error, hint, optional, children }) {
  return (
    <div>
      <div className="mb-2 flex items-baseline justify-between gap-3">
        <label htmlFor={id} className="text-sm font-medium text-chalk">
          {label}
          {optional && <span className="ml-2 font-normal text-mist">optional</span>}
        </label>
        {hint && !error && <span className="text-xs text-mist">{hint}</span>}
      </div>
      {children}
      {error && (
        <p id={`${id}-error`} className="mt-2 text-sm text-alert">
          {error}
        </p>
      )}
    </div>
  );
}

export default function ContactForm() {
  const uid = useId();
  const [values, setValues] = useState(EMPTY);
  const [errors, setErrors] = useState({});
  const [status, setStatus] = useState("idle"); // idle | sending | sent | error
  const [formError, setFormError] = useState("");

  const fieldRefs = useRef({});
  const doneRef = useRef(null);

  const fieldId = (name) => `${uid}-${name}`;

  function update(name) {
    return (event) => {
      const { value } = event.target;
      setValues((prev) => ({ ...prev, [name]: value }));
      // Clear an error as soon as the person starts fixing it.
      setErrors((prev) => (prev[name] ? { ...prev, [name]: undefined } : prev));
    };
  }

  function focusFirstError(nextErrors) {
    const first = FIELD_ORDER.find((name) => nextErrors[name]);
    if (first) fieldRefs.current[first]?.focus();
  }

  async function handleSubmit(event) {
    event.preventDefault();
    setFormError("");

    const nextErrors = validate(values);
    if (Object.keys(nextErrors).length > 0) {
      setErrors(nextErrors);
      setStatus("error");
      focusFirstError(nextErrors);
      return;
    }

    setErrors({});
    setStatus("sending");

    try {
      await submitContact(values);
      setStatus("sent");
      setValues(EMPTY);
      // Move focus to the confirmation so it is announced, not just painted.
      requestAnimationFrame(() => doneRef.current?.focus());
    } catch (error) {
      const fieldErrors = error.fieldErrors || {};
      setErrors(fieldErrors);
      setFormError(error.message);
      setStatus("error");
      if (Object.keys(fieldErrors).length > 0) focusFirstError(fieldErrors);
    }
  }

  if (status === "sent") {
    return (
      <div
        ref={doneRef}
        tabIndex={-1}
        className="rounded-md border border-jade/40 bg-jade/[0.06] p-7 sm:p-9"
      >
        <h3 className="font-display text-xl font-semibold tracking-tight text-chalk">
          Got it — we will call you.
        </h3>
        <p className="mt-3 text-[0.95rem] leading-relaxed text-mist">
          Someone from Trana will ring the number you gave us, usually within one working day. If it
          is easier, tell us a better time when we call.
        </p>
        <button
          type="button"
          onClick={() => setStatus("idle")}
          className="mt-5 rounded-sm text-sm font-medium text-jade underline underline-offset-4 hover:text-chalk"
        >
          Send another enquiry
        </button>
      </div>
    );
  }

  const inputClass = (name) =>
    `${INPUT_BASE} ${errors[name] ? "border-alert" : "border-line"}`;

  const describedBy = (name) => (errors[name] ? `${fieldId(name)}-error` : undefined);

  return (
    <form
      onSubmit={handleSubmit}
      noValidate
      className="rounded-md border border-line bg-ink-soft/70 p-6 sm:p-8"
    >
      {/* Honeypot: hidden from people and from screen readers, tempting to bots. */}
      <div aria-hidden="true" className="hidden">
        <label htmlFor={fieldId("website")}>Website</label>
        <input
          id={fieldId("website")}
          name="website"
          type="text"
          tabIndex={-1}
          autoComplete="off"
          value={values.website}
          onChange={update("website")}
        />
      </div>

      <div className="grid gap-5 sm:grid-cols-2">
        <Field id={fieldId("name")} label="Your name" error={errors.name}>
          <input
            ref={(el) => (fieldRefs.current.name = el)}
            id={fieldId("name")}
            name="name"
            type="text"
            autoComplete="name"
            placeholder="Priya Sharma"
            value={values.name}
            onChange={update("name")}
            aria-invalid={Boolean(errors.name)}
            aria-describedby={describedBy("name")}
            className={inputClass("name")}
          />
        </Field>

        <Field id={fieldId("business")} label="Business" error={errors.business}>
          <input
            ref={(el) => (fieldRefs.current.business = el)}
            id={fieldId("business")}
            name="business"
            type="text"
            autoComplete="organization"
            placeholder="Sunrise Properties"
            value={values.business}
            onChange={update("business")}
            aria-invalid={Boolean(errors.business)}
            aria-describedby={describedBy("business")}
            className={inputClass("business")}
          />
        </Field>

        <Field
          id={fieldId("phone")}
          label="Phone"
          hint="we call this number"
          error={errors.phone}
        >
          <input
            ref={(el) => (fieldRefs.current.phone = el)}
            id={fieldId("phone")}
            name="phone"
            type="tel"
            inputMode="tel"
            autoComplete="tel"
            placeholder="+91 98765 43210"
            value={values.phone}
            onChange={update("phone")}
            aria-invalid={Boolean(errors.phone)}
            aria-describedby={describedBy("phone")}
            className={inputClass("phone")}
          />
        </Field>

        <Field id={fieldId("email")} label="Email" optional error={errors.email}>
          <input
            ref={(el) => (fieldRefs.current.email = el)}
            id={fieldId("email")}
            name="email"
            type="email"
            inputMode="email"
            autoComplete="email"
            placeholder="priya@sunriseproperties.in"
            value={values.email}
            onChange={update("email")}
            aria-invalid={Boolean(errors.email)}
            aria-describedby={describedBy("email")}
            className={inputClass("email")}
          />
        </Field>

        <div className="sm:col-span-2">
          <Field
            id={fieldId("message")}
            label="What should it handle?"
            optional
            error={errors.message}
          >
            <textarea
              ref={(el) => (fieldRefs.current.message = el)}
              id={fieldId("message")}
              name="message"
              rows={4}
              maxLength={1200}
              placeholder="Missed calls after 7pm, and site-visit follow-ups in Telugu and Hindi."
              value={values.message}
              onChange={update("message")}
              aria-invalid={Boolean(errors.message)}
              aria-describedby={describedBy("message")}
              className={`${inputClass("message")} resize-y`}
            />
          </Field>
        </div>
      </div>

      <div className="mt-7 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <Button type="submit" size="lg" disabled={status === "sending"}>
          {status === "sending" ? "Sending…" : "Book my demo"}
        </Button>
        <p className="text-sm text-mist sm:max-w-xs">
          We use this only to get in touch about Trana. No lists, no resale.
        </p>
      </div>

      <p role="status" aria-live="polite" className="mt-4 min-h-6 text-sm text-alert">
        {formError ||
          (status === "error" && Object.keys(errors).length > 0
            ? "Please check the highlighted fields."
            : "")}
      </p>
    </form>
  );
}
