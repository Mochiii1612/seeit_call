// The moving parts of the landing page. index.html already shows every word: each part here
// takes over one element that says the same thing, so a browser without script, or one where
// this file fails to load, still gets the whole page.
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { flushSync } from 'react-dom';
import { MotionConfig } from 'motion/react';
import Threads from './bits/Threads.jsx';
import StarBorder from './bits/StarBorder.jsx';
import Feed from './Feed.jsx';
import VoiceOrb from './VoiceOrb.jsx';
import { inkType } from './InkType.js';
import { voices } from './voices.js';
import './enhanced.css';

const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
const wide = window.matchMedia?.('(min-width: 1021px)');

function mount(el, node) {
  if (!el) return;
  createRoot(el).render(
    <StrictMode>
      <MotionConfig reducedMotion="user">{node}</MotionConfig>
    </StrictMode>
  );
}

// The hero: fine lines moving like a voice, behind everything.
mount(document.getElementById('hero-threads'),
  <Threads color={[0.38, 0.84, 0.69]} amplitude={1.1} distance={0.25} lineCount={46} thickness={0.5}
    speed={reduced ? 0 : 0.35} angle={-8} brightness={0.9} opacity={0.5} />);

// The day's calls, logged as they happen.
const feed = document.getElementById('feed');
if (feed) {
  feed.textContent = '';
  mount(feed, <Feed />);
}

// The bar gets its line once the page has scrolled.
const bar = document.querySelector('.bar');
const onScroll = () => bar?.classList.toggle('scrolled', window.scrollY > 8);
window.addEventListener('scroll', onScroll, { passive: true });
onScroll();

// The story: on wide screens each step's scene shows in one place that stays in view while the
// steps scroll past; on narrow ones each scene stays under its step.
function story() {
  const grid = document.querySelector('.story-grid');
  const stage = document.getElementById('story-stage');
  const steps = [...document.querySelectorAll('.step')];
  if (!grid || !stage || !steps.length || !wide?.matches || !('IntersectionObserver' in window)) return;
  const frame = document.createElement('div');
  frame.className = 'stage-frame';
  steps.forEach((step, i) => {
    const scene = step.querySelector('.scene');
    if (!scene) return;
    const copy = scene.cloneNode(true);
    copy.dataset.i = String(i);
    frame.appendChild(copy);
  });
  const dots = document.createElement('div');
  dots.className = 'stage-dots';
  steps.forEach(() => dots.appendChild(document.createElement('i')));
  stage.append(frame, dots);
  grid.classList.add('staged');
  const show = i => {
    steps.forEach((s, j) => s.classList.toggle('active', j === i));
    frame.querySelectorAll('.scene').forEach(s => s.classList.toggle('active', s.dataset.i === String(i)));
    dots.querySelectorAll('i').forEach((d, j) => d.classList.toggle('on', j === i));
  };
  show(0);
  const seen = new IntersectionObserver(entries => {
    entries.forEach(entry => { if (entry.isIntersecting) show(steps.indexOf(entry.target)); });
  }, { rootMargin: '-45% 0px -50% 0px' });
  steps.forEach(s => seen.observe(s));
}
story();

// The languages roll by: a second copy of the row follows the first, so the loop has no seam.
const track = document.querySelector('.marquee-track');
const row = track?.querySelector('.marquee-row');
if (track && row && !reduced) {
  const copy = row.cloneNode(true);
  copy.setAttribute('aria-hidden', 'true');
  track.appendChild(copy);
  track.classList.add('rolling');
}

// A star travels round two buttons ("Hear it answer" and the last "Sign up free"). Each button is
// rebuilt as React Bits' StarBorder with the same tag, attributes and contents, before the voice
// player looks for "Hear it answer"; without script the plain button stays.
function star(el) {
  const ivory = el.dataset.star === 'ivory';
  const props = { as: el.tagName.toLowerCase(), className: el.className, radius: 26, thickness: 1,
    duration: 5, trailLength: 0.35, glow: 0.7, hover: reduced ? 'none' : 'lap',
    color: ivory ? '#0E7C6B' : '#62D6B0',
    backgroundColor: ivory ? '#F2EEE5' : 'transparent', textColor: ivory ? '#0A0E0C' : '#F2EEE5',
    borderColor: ivory ? 'transparent' : 'rgba(242,238,229,.18)' };
  for (const { name, value } of el.attributes) {
    if (name !== 'class' && name !== 'style') props[name.startsWith('data-') || name.startsWith('aria-') ? name : name === 'for' ? 'htmlFor' : name] = value;
  }
  const slot = document.createElement('span');
  slot.className = 'star-slot';
  el.replaceWith(slot);
  flushSync(() => createRoot(slot).render(
    <StarBorder {...props}><span className="star-inner" dangerouslySetInnerHTML={{ __html: el.innerHTML }} /></StarBorder>));
}
if (!reduced) document.querySelectorAll('[data-star]').forEach(star);

const meter = voices(document.querySelectorAll('[data-voice]'), document.querySelector('[data-hear]'));

// The orb beside the voices, if this browser has WebGL2; a click plays (or stops) the first voice.
const orb = document.getElementById('voice-orb');
const gl2 = (() => { try { return !!document.createElement('canvas').getContext('webgl2'); } catch { return false; } })();
if (orb && gl2) {
  orb.closest('.voices')?.classList.add('has-orb');
  orb.addEventListener('click', () => meter.toggle());
  mount(orb, <VoiceOrb meter={meter} />);
}

// Parts rise into place the first time they scroll into view; the dashboard straightens up.
if (!reduced && 'IntersectionObserver' in window) {
  const parts = document.querySelectorAll('.sec-head, .browser, .product-points, .room, .pricing-in, .faq-in, .finale > *, .marquee');
  const seen = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (entry.isIntersecting) { entry.target.classList.add('in'); seen.unobserve(entry.target); }
    });
  }, { rootMargin: '0px 0px -12% 0px' });
  parts.forEach(p => { p.classList.add('reveal'); seen.observe(p); });
}

// The last heading, "Let it ring.", in marbled ink that the pointer can stir.
inkType(document.querySelector('.finale .display'), document.querySelector('.finale'), { reduced });

document.documentElement.classList.add('enhanced');
