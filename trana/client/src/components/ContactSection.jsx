import ContactForm from "./ContactForm.jsx";

const POINTS = [
  "A 20-minute call where we listen to how your calls come in today.",
  "A demo on your own numbers, your own language mix — not a canned recording.",
  "An honest answer about whether this fits your business yet.",
];

export default function ContactSection() {
  return (
    <section id="contact" className="scroll-mt-20 border-t border-line/60">
      {/* items-start so the short confirmation panel does not stretch to the
          height of the column beside it once the form is replaced. */}
      <div className="mx-auto grid max-w-6xl items-start gap-12 px-5 py-20 sm:px-8 lg:grid-cols-[0.85fr_1.15fr] lg:gap-16 lg:py-28">
        <div>
          <h2 className="font-display text-3xl font-semibold leading-tight tracking-[-0.02em] text-chalk sm:text-4xl">
            Book a demo — or just let it call you
          </h2>
          <p className="mt-5 max-w-md text-lg leading-relaxed text-mist">
            Tell us where your calls come from and which languages your customers actually use. We
            will set up a short demo you can listen to yourself.
          </p>

          <ul className="mt-8 space-y-4">
            {POINTS.map((point) => (
              <li key={point} className="flex gap-3 text-[0.95rem] leading-relaxed text-mist">
                <span aria-hidden="true" className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-jade" />
                {point}
              </li>
            ))}
          </ul>
        </div>

        <ContactForm />
      </div>
    </section>
  );
}
