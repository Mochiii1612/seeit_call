// The voices: press play to hear a sample (the dashboard's voice previews, the same files), press
// again to stop; the line under it shows how far it has played. One plays at a time, and nothing
// loads until it is pressed. The hero's "Hear it answer" plays the first voice.
//
// It also measures how loud the sample is at each moment (Web Audio), for the orb in the Voices
// section: meter.level() is 0..1, and meter.listen(fn) calls fn(true/false) as playing starts and
// stops. If the browser has no Web Audio the samples play just the same, unmeasured.
export function voices(rows, hear) {
  let audio = null;
  let current = null;
  let ctx = null;
  let analyser = null;
  let data = null;
  const listeners = new Set();
  const tell = playing => listeners.forEach(fn => fn(playing));

  const measure = el => {
    try {
      if (!ctx) {
        ctx = new (window.AudioContext || window.webkitAudioContext)();
        analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        data = new Uint8Array(analyser.fftSize);
        analyser.connect(ctx.destination);
      }
      if (ctx.state === 'suspended') ctx.resume();
      ctx.createMediaElementSource(el).connect(analyser);
    } catch {
      analyser = null;  // played straight to the speakers instead
    }
  };

  const level = () => {
    if (!analyser || !audio) return 0;
    analyser.getByteTimeDomainData(data);
    let sum = 0;
    for (let i = 0; i < data.length; i++) { const v = (data[i] - 128) / 128; sum += v * v; }
    return Math.min(1, Math.sqrt(sum / data.length) * 4);
  };

  const label = (el, playing) => {
    const button = el.matches('button') ? el : el.querySelector('button');
    const name = el.dataset.name;
    if (button && name) button.setAttribute('aria-label', `${playing ? 'Stop' : 'Play'} ${name}`);
  };

  const stop = () => {
    if (audio) { audio.pause(); audio = null; }
    if (current) {
      current.classList.remove('playing');
      const bar = current.querySelector('.v-bar i');
      if (bar) bar.style.width = '0%';
      label(current, false);
      current = null;
      tell(false);
    }
  };

  const play = (el, src) => {
    const same = current === el;
    stop();
    if (same) return;
    audio = new Audio(src);
    if (listeners.size) measure(audio);
    current = el;
    el.classList.add('playing');
    label(el, true);
    const bar = el.querySelector('.v-bar i');
    const playing = audio;
    audio.addEventListener('timeupdate', () => {
      if (bar && playing.duration) bar.style.width = `${(playing.currentTime / playing.duration) * 100}%`;
    });
    audio.addEventListener('ended', stop);
    audio.play().then(() => tell(true)).catch(stop);
  };

  rows.forEach(row => {
    row.dataset.name = row.querySelector('.v-name')?.textContent ?? 'voice';
    row.querySelector('.v-play')?.addEventListener('click', () => play(row, row.dataset.voice));
  });
  if (hear) hear.addEventListener('click', () => play(hear, hear.dataset.hear));

  return {
    level,
    listen(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    toggle() { if (current) stop(); else if (rows[0]) play(rows[0], rows[0].dataset.voice); }
  };
}
