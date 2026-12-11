// The orb in the Voices section: React Bits' Strands (unchanged), in the page's colours. Resting,
// it breathes; while a sample plays, it follows how loud the voice is at that moment.
import { useEffect, useState } from 'react';
import Strands from './bits/Strands.jsx';

// Saffron for the warm sheet, mint and teal for the cool one, ivory where they meet.
const COLORS = ['#E8742C', '#E8900C', '#F5C26B', '#F2EEE5', '#9BE7D0', '#2BB59A', '#0E5C50'];

export default function VoiceOrb({ meter }) {
  const [level, setLevel] = useState(undefined);

  useEffect(() => {
    let raf = 0;
    const loop = () => { setLevel(meter.level()); raf = requestAnimationFrame(loop); };
    const off = meter.listen(playing => {
      cancelAnimationFrame(raf);
      if (playing) raf = requestAnimationFrame(loop);
      else setLevel(undefined);
    });
    return () => { off(); cancelAnimationFrame(raf); };
  }, [meter]);

  return <Strands colors={COLORS} level={level} energy={0.3} glassSize={1.08} />;
}
