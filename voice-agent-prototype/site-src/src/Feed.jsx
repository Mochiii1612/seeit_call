// The hero's "Live on your line" card: a day's calls logged one after another, the newest at the
// bottom, the oldest leaving at the top. Invented calls; the same kinds as index.html's list.
import { useEffect, useState } from 'react';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';

const EVENTS = [
  { t: '07:58', title: 'Early caller', line: '“Are you open today?” · answered', tag: 'English' },
  { t: '09:02', title: 'New enquiry', line: '“సోలార్ సర్వే ఎప్పుడు చేస్తారు?”', tag: 'Telugu', lang: 'te' },
  { t: '09:04', title: 'Visit booked', line: 'Sat 11:00 · in Google Calendar', tag: 'Booked', ok: true },
  { t: '10:31', title: 'Price question', line: '“ಬೆಲೆ ಎಷ್ಟು?” · answered from your prices', tag: 'Kannada', lang: 'kn' },
  { t: '13:15', title: 'Returning caller', line: 'Meena · asked about the subsidy on Tuesday', tag: 'Hindi' },
  { t: '15:47', title: 'Switched language', line: 'Malayalam → English, mid-sentence', tag: 'Malayalam' },
  { t: '18:40', title: 'Call back set', line: 'Tomorrow, 6:00 PM · Station Road', tag: 'Tamil' },
  { t: '23:12', title: 'After hours', line: 'Lead saved · summary ready by morning', tag: 'English' },
];
const SHOWN = 5;
const EVERY_MS = 2600;

export default function Feed() {
  const still = useReducedMotion();
  const [start, setStart] = useState(1);

  useEffect(() => {
    if (still) return undefined;
    const id = setInterval(() => setStart(s => (s + 1) % EVENTS.length), EVERY_MS);
    return () => clearInterval(id);
  }, [still]);

  const items = Array.from({ length: SHOWN }, (_, i) => {
    const n = (start + i) % EVENTS.length;
    return { ...EVENTS[n], key: `${n}` };
  });

  return (
    <>
      <div className="feed-head"><span><span className="live-dot pulse" aria-hidden="true"></span>Live on your line</span><span className="mono">Today</span></div>
      <ol className="feed-list">
        <AnimatePresence initial={false}>
          {items.map((e, i) => (
            <motion.li key={e.key} layout
              initial={{ opacity: 0, y: 18, filter: 'blur(6px)' }}
              animate={{ opacity: i === 0 ? 0.55 : 1, y: 0, filter: 'blur(0px)' }}
              exit={{ opacity: 0, y: -12, filter: 'blur(6px)', transition: { duration: 0.3 } }}
              transition={{ type: 'spring', damping: 30, stiffness: 260 }}>
              <time className="mono">{e.t}</time>
              <div><b>{e.title}</b><span lang={e.lang}>{e.line}</span></div>
              <em className={e.ok ? 'ok' : undefined}>{e.tag}</em>
            </motion.li>
          ))}
        </AnimatePresence>
      </ol>
    </>
  );
}
