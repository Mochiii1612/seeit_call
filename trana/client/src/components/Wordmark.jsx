/**
 * The name plus a jade square that breathes like a connected line.
 * The animation is disabled globally under prefers-reduced-motion.
 */
export default function Wordmark({ className = "" }) {
  return (
    <span className={`flex items-center gap-2.5 ${className}`}>
      <span aria-hidden="true" className="relative flex h-2.5 w-2.5">
        <span className="live-dot absolute inset-0 rounded-[2px] bg-jade" />
        <span className="absolute inset-0 rounded-[2px] bg-jade/30" />
      </span>
      <span className="font-display text-lg font-semibold tracking-tight text-chalk">trana</span>
    </span>
  );
}
