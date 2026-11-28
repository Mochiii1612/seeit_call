// An illustrative call, written the way these calls actually sound: Hindi and
// Telugu with English nouns dropped in mid-sentence. `lang` is set per line so
// screen readers switch pronunciation correctly.
const TURNS = [
  {
    speaker: "Caller",
    lang: "hi-IN",
    text: "हाँ भाई, वो two BHK वाला flat अभी available है क्या?",
  },
  {
    speaker: "Trana",
    lang: "hi-IN",
    text: "जी हाँ, Kondapur में एक unit खाली है। आज शाम 6 बजे site visit रख लूँ?",
  },
  {
    speaker: "Caller",
    lang: "te-IN",
    text: "సరే, six o'clock కి వస్తాను. Address WhatsApp లో పంపండి.",
  },
  {
    speaker: "Trana",
    lang: "te-IN",
    text: "పంపేశాను. Location, మా number రెండూ మీ WhatsApp లో ఉన్నాయి.",
  },
];

function Chip({ children }) {
  return (
    <span className="rounded-sm border border-line bg-ink/60 px-2.5 py-1 text-xs text-mist">
      {children}
    </span>
  );
}

export default function CallCard() {
  return (
    <figure
      id="sample-call"
      className="m-0 overflow-hidden rounded-md border border-line bg-ink-soft shadow-2xl shadow-black/40"
    >
      <figcaption className="flex items-center justify-between gap-3 border-b border-line bg-ink-raised px-4 py-3 sm:px-5">
        <span className="flex items-center gap-2.5">
          <span aria-hidden="true" className="live-dot h-2 w-2 rounded-full bg-jade" />
          <span className="text-xs font-medium uppercase tracking-[0.14em] text-mist">
            Sample call
          </span>
        </span>
        <span className="text-xs tabular-nums text-mist">real-estate enquiry · 00:14</span>
      </figcaption>

      <ol className="divide-y divide-line/60">
        {TURNS.map((turn, i) => {
          const isAgent = turn.speaker === "Trana";
          return (
            <li key={i} className={`px-4 py-4 sm:px-5 ${isAgent ? "bg-jade/[0.035]" : ""}`}>
              <div className="mb-1.5 flex items-center gap-2">
                <span
                  className={`text-[0.7rem] font-semibold uppercase tracking-[0.12em] ${
                    isAgent ? "text-jade" : "text-mist"
                  }`}
                >
                  {turn.speaker}
                </span>
                <span className="text-[0.7rem] tabular-nums text-mist/70">{turn.lang}</span>
              </div>
              <p
                lang={turn.lang}
                className={`m-0 text-[0.95rem] leading-relaxed ${
                  isAgent ? "text-chalk" : "text-mist"
                }`}
              >
                {turn.text}
              </p>
            </li>
          );
        })}
      </ol>

      <div className="flex flex-wrap items-center gap-2 border-t border-line bg-ink-raised px-4 py-3 sm:px-5">
        <Chip>replies in about 2 seconds</Chip>
        <Chip>written summary after the call</Chip>
      </div>
    </figure>
  );
}
