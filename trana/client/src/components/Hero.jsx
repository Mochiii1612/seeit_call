import Button from "./ui/Button.jsx";
import CallCard from "./CallCard.jsx";

const STATS = [
  { figure: "~2s", label: "before it answers, mid-conversation" },
  { figure: "3-in-1", label: "Hindi, Telugu and English in one sentence" },
  { figure: "24/7", label: "no shifts, no lunch break, no missed ring" },
];

export default function Hero() {
  return (
    <section id="top" className="relative border-b border-line/60">
      <div className="mx-auto grid max-w-6xl gap-14 px-5 pb-20 pt-14 sm:px-8 sm:pt-20 lg:grid-cols-[1.05fr_0.95fr] lg:items-center lg:gap-16 lg:pb-28">
        <div>
          <p className="inline-flex items-center gap-2 rounded-sm border border-line bg-ink-soft px-3 py-1.5 text-xs font-medium uppercase tracking-[0.14em] text-mist">
            <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-amber" />
            AI voice agents for Indian businesses
          </p>

          <h1 className="mt-6 font-display text-4xl font-semibold leading-[1.06] tracking-[-0.025em] text-chalk sm:text-5xl lg:text-[3.6rem]">
            Call every lead back <span className="text-jade">in seconds</span>. In the language they
            actually speak.
          </h1>

          <p className="mt-6 max-w-xl text-lg leading-relaxed text-mist">
            Trana is an AI voice agent that rings a new enquiry the moment it lands and picks up the
            calls your team misses. It holds a real conversation in Hindi, Telugu and English —
            including all three in the same sentence — and leaves you a written summary of what was
            said.
          </p>

          <div className="mt-9 flex flex-col gap-3 sm:flex-row sm:items-center">
            <Button href="#contact" size="lg">
              Book a demo
            </Button>
            <Button href="#sample-call" variant="ghost" size="lg">
              Read a sample call
            </Button>
          </div>

          <p className="mt-5 max-w-md text-sm leading-relaxed text-mist">
            No card, no commitment. Give us a number and we will call you on it — judging the voice
            yourself beats any demo video.
          </p>

          <dl className="mt-12 grid grid-cols-1 gap-px overflow-hidden rounded-md border border-line bg-line sm:grid-cols-3">
            {STATS.map((stat) => (
              <div key={stat.figure} className="bg-ink px-4 py-5">
                <dt className="font-display text-2xl font-semibold tracking-tight text-chalk">
                  {stat.figure}
                </dt>
                <dd className="mt-1.5 text-sm leading-snug text-mist">{stat.label}</dd>
              </div>
            ))}
          </dl>
        </div>

        <CallCard />
      </div>
    </section>
  );
}
