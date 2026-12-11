// The voices: press play to hear a sample (the dashboard's voice previews, the same files), press
// again to stop; the line under it shows how far it has played. One plays at a time, and nothing
// loads until it is pressed. The hero's "Hear it answer" plays the first voice.
export function voices(rows, hear) {
  let audio = null;
  let current = null;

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
    }
  };

  const play = (el, src) => {
    const same = current === el;
    stop();
    if (same) return;
    audio = new Audio(src);
    current = el;
    el.classList.add('playing');
    label(el, true);
    const bar = el.querySelector('.v-bar i');
    const playing = audio;
    audio.addEventListener('timeupdate', () => {
      if (bar && playing.duration) bar.style.width = `${(playing.currentTime / playing.duration) * 100}%`;
    });
    audio.addEventListener('ended', stop);
    audio.play().catch(stop);
  };

  rows.forEach(row => {
    row.dataset.name = row.querySelector('.v-name')?.textContent ?? 'voice';
    row.querySelector('.v-play')?.addEventListener('click', () => play(row, row.dataset.voice));
  });
  if (hear) hear.addEventListener('click', () => play(hear, hear.dataset.hear));
}
