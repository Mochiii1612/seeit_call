// Marbled ink inside a headline: the letters are filled with slowly drifting marble (ivory with
// grey veins; mint with deep teal veins for the <em> part), and moving the pointer over the
// section stirs it: the ink swirls round the pointer and breaks into stipple where it is stirred,
// then settles again. Our own code (WebGL 1, one fragment shader), written for this page.
//
// The heading stays real text: it keeps its place, is read by screen readers and search, and can
// be selected; only its colour turns transparent once the ink has drawn its first frame. Without
// WebGL, or with reduced motion asked for, nothing changes.

const VERT = `
attribute vec2 position;
varying vec2 vUv;
void main() {
  vUv = vec2(position.x * 0.5 + 0.5, 0.5 - position.y * 0.5);  // top-left origin, like the mask
  gl_Position = vec4(position, 0.0, 1.0);
}`;

const STIRS = 10;

const FRAG = `
precision highp float;
varying vec2 vUv;
uniform sampler2D uMask;   // r: plain text, g: the <em> text (coverage, on black)
uniform vec2 uRes;         // canvas size in device pixels
uniform float uTime;
uniform float uDpr;
uniform float uScale;      // marble size: the font size in device pixels
uniform vec3 uStir[${STIRS}];    // x, y (device px, top-left), signed strength

float hash(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}
float noise(vec2 p) {
  vec2 i = floor(p), f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(mix(hash(i), hash(i + vec2(1.0, 0.0)), u.x),
             mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x), u.y);
}
float fbm(vec2 p) {
  float v = 0.0, a = 0.5;
  mat2 m = mat2(1.6, 1.2, -1.2, 1.6);
  for (int i = 0; i < 5; i++) { v += a * noise(p); p = m * p; a *= 0.5; }
  return v;
}

void main() {
  vec2 px = vUv * uRes;
  vec2 p = px;
  float stir = 0.0;
  float r = uScale * 0.42;
  for (int i = 0; i < ${STIRS}; i++) {
    vec3 s = uStir[i];
    if (abs(s.z) < 0.002) continue;
    vec2 d = p - s.xy;
    float f = exp(-dot(d, d) / (r * r));
    float ang = s.z * f * 1.7;
    float c = cos(ang), sn = sin(ang);
    p = s.xy + mat2(c, sn, -sn, c) * d;
    stir += abs(s.z) * f;
  }

  vec4 m = texture2D(uMask, p / uRes);
  float a = max(m.r, m.g);
  if (a < 0.003) { gl_FragColor = vec4(0.0); return; }
  float isEm = m.g / (m.r + m.g + 1e-4);

  vec2 q = p / (uScale * 0.62);
  float t = uTime * 0.045;
  vec2 w = vec2(fbm(q + vec2(0.0, t)), fbm(q + vec2(5.2, 1.3) - t));
  vec2 w2 = vec2(fbm(q + 3.0 * w + vec2(1.7, 9.2) + 0.7 * t), fbm(q + 3.0 * w + vec2(8.3, 2.8)));
  float n = fbm(q + 3.4 * w2);
  float v = abs(sin((q.x * 1.1 + q.y * 0.45 + 4.2 * n) * 3.2));
  float vein = 1.0 - smoothstep(0.0, 0.24, v);
  float cloud = smoothstep(0.3, 0.75, fbm(q * 0.8 + 2.5 * w2 + 3.0));

  vec3 ivory = vec3(0.949, 0.933, 0.898), ivoryVein = vec3(0.27, 0.30, 0.28);
  vec3 mint = vec3(0.384, 0.839, 0.690), mintVein = vec3(0.03, 0.30, 0.25);
  vec3 base = mix(ivory, mint, isEm);
  vec3 dark = mix(ivoryVein, mintVein, isEm);
  vec3 col = mix(base, mix(base, dark, 0.55), cloud * 0.6);
  col = mix(col, dark, vein * 0.8);

  // Stirred ink breaks into dots: one per small cell, as big as the ink is light.
  float cell = 5.0 * uDpr;
  vec2 g = mod(px, cell) - 0.5 * cell;
  float lum = dot(col, vec3(0.3, 0.59, 0.11));
  float rad = 0.5 * cell * (0.35 + 0.75 * sqrt(lum));
  float dotA = 1.0 - smoothstep(rad - 0.8, rad + 0.6, length(g));
  float alpha = a * mix(1.0, dotA, smoothstep(0.12, 0.65, stir));
  gl_FragColor = vec4(col * alpha, alpha);
}`;

function program(gl) {
  const make = (type, src) => {
    const s = gl.createShader(type);
    gl.shaderSource(s, src);
    gl.compileShader(s);
    return gl.getShaderParameter(s, gl.COMPILE_STATUS) ? s : null;
  };
  const vs = make(gl.VERTEX_SHADER, VERT);
  const fs = make(gl.FRAGMENT_SHADER, FRAG);
  if (!vs || !fs) return null;
  const p = gl.createProgram();
  gl.attachShader(p, vs);
  gl.attachShader(p, fs);
  gl.bindAttribLocation(p, 0, 'position');
  gl.linkProgram(p);
  return gl.getProgramParameter(p, gl.LINK_STATUS) ? p : null;
}

// Every character of the heading drawn where the browser put it (so spacing, kerning, italics and
// any line wrap match), red for plain text and green for text inside <em>.
function drawMask(ctx, heading, origin, dpr) {
  const { width, height } = ctx.canvas;
  ctx.globalCompositeOperation = 'source-over';
  ctx.fillStyle = '#000';
  ctx.fillRect(0, 0, width, height);
  ctx.globalCompositeOperation = 'lighter';
  ctx.textBaseline = 'alphabetic';
  const walker = document.createTreeWalker(heading, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = node.parentElement;
    const cs = getComputedStyle(el);
    const size = parseFloat(cs.fontSize);
    ctx.font = `${cs.fontStyle} ${cs.fontWeight} ${size * dpr}px ${cs.fontFamily}`;
    const m = ctx.measureText('Hg');
    const ascent = m.fontBoundingBoxAscent ?? size * dpr * 0.8;
    const descent = m.fontBoundingBoxDescent ?? size * dpr * 0.2;
    ctx.fillStyle = el.closest('em') ? '#00ff00' : '#ff0000';
    const text = node.textContent;
    for (let i = 0; i < text.length; i++) {
      if (!text[i].trim()) continue;
      range.setStart(node, i);
      range.setEnd(node, i + 1);
      const rect = range.getClientRects()[0];
      if (!rect) continue;
      const top = (rect.top - origin.top) * dpr;
      const baseline = top + (rect.height * dpr - (ascent + descent)) / 2 + ascent;
      ctx.fillText(text[i], (rect.left - origin.left) * dpr, baseline);
    }
  }
}

export function inkType(heading, area, { reduced = false } = {}) {
  if (!heading || reduced) return;
  const canvas = document.createElement('canvas');
  canvas.className = 'ink-canvas';
  canvas.setAttribute('aria-hidden', 'true');
  const gl = canvas.getContext('webgl', { premultipliedAlpha: true, antialias: false });
  if (!gl) return;
  const prog = program(gl);
  if (!prog) return;
  const mask = document.createElement('canvas').getContext('2d');
  if (!mask) return;

  gl.useProgram(prog);
  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0);
  gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
  const tex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  const at = name => gl.getUniformLocation(prog, name);
  const u = { res: at('uRes'), time: at('uTime'), dpr: at('uDpr'), scale: at('uScale'), stir: at('uStir'), mask: at('uMask') };
  gl.uniform1i(u.mask, 0);
  gl.clearColor(0, 0, 0, 0);

  const stirs = new Float32Array(STIRS * 3);
  let next = 0;
  const st = { dpr: 1, pad: 0, scale: 100, visible: false, raf: 0, last: 0, clock: 0, lastPoint: null, drawn: false, settled: false };

  const layout = () => {
    st.dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const size = parseFloat(getComputedStyle(heading).fontSize) || 100;
    st.pad = Math.round(size * 0.3);
    st.scale = size * st.dpr;
    const box = heading.getBoundingClientRect();
    const w = box.width + st.pad * 2;
    const h = box.height + st.pad * 2;
    canvas.style.left = `${-st.pad}px`;
    canvas.style.top = `${-st.pad}px`;
    canvas.style.width = `${w}px`;
    canvas.style.height = `${h}px`;
    canvas.width = mask.canvas.width = Math.max(1, Math.round(w * st.dpr));
    canvas.height = mask.canvas.height = Math.max(1, Math.round(h * st.dpr));
    drawMask(mask, heading, { left: box.left - st.pad, top: box.top - st.pad }, st.dpr);
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, mask.canvas);
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.uniform2f(u.res, canvas.width, canvas.height);
    gl.uniform1f(u.dpr, st.dpr);
    gl.uniform1f(u.scale, st.scale);
  };

  const stir = (x, y, strength) => {
    stirs.set([x, y, strength], next * 3);
    next = (next + 1) % STIRS;
  };

  const draw = () => {
    gl.uniform1f(u.time, st.clock);
    gl.uniform3fv(u.stir, stirs);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    if (!st.drawn) { st.drawn = true; heading.classList.add('inked'); }
  };

  const frame = now => {
    st.raf = 0;
    const dt = st.last ? Math.min(0.05, (now - st.last) / 1000) : 0;
    st.last = now;
    st.clock += dt;
    const fade = Math.exp(-dt / 0.7);
    for (let i = 2; i < stirs.length; i += 3) stirs[i] *= fade;
    draw();
    if (st.visible && !document.hidden) st.raf = requestAnimationFrame(frame);
  };
  const wake = () => {
    if (!st.raf && st.visible) { st.last = 0; st.raf = requestAnimationFrame(frame); }
  };

  // The pointer stirs: a swirl wherever it has moved a little way, turning the way it moves.
  area?.addEventListener('pointermove', e => {
    const box = canvas.getBoundingClientRect();
    const x = (e.clientX - box.left) * st.dpr;
    const y = (e.clientY - box.top) * st.dpr;
    if (x < -st.scale || y < -st.scale || x > canvas.width + st.scale || y > canvas.height + st.scale) return;
    const lp = st.lastPoint;
    if (lp && Math.hypot(x - lp[0], y - lp[1]) < st.scale * 0.2) return;
    const dir = lp ? Math.sign(x - lp[0]) || 1 : 1;
    st.lastPoint = [x, y];
    stir(x, y, 0.4 * dir);
    wake();
  });
  area?.addEventListener('pointerleave', () => { st.lastPoint = null; });

  heading.appendChild(canvas);  // the heading is position: relative (enhanced.css)

  // The ink settles into the letters the first time the heading comes into view.
  const settle = () => {
    if (st.settled) return;
    st.settled = true;
    const n = 5;
    for (let i = 0; i < n; i++) {
      const x = canvas.width * (0.18 + 0.64 * (i / (n - 1)));
      stir(x, canvas.height * 0.5, (i % 2 ? -1 : 1) * 0.6);
    }
  };

  const start = () => {
    layout();
    new ResizeObserver(() => { layout(); draw(); }).observe(heading);
    new IntersectionObserver(entries => {
      st.visible = entries[entries.length - 1].isIntersecting;
      if (st.visible) { settle(); wake(); }
    }).observe(heading);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) wake(); });
    canvas.addEventListener('webglcontextlost', e => { e.preventDefault(); heading.classList.remove('inked'); st.visible = false; });
  };

  // The letters must be in their real font before they are traced.
  const fonts = document.fonts;
  if (fonts?.load) {
    const cs = getComputedStyle(heading);
    Promise.all([fonts.load(`400 ${cs.fontSize} ${cs.fontFamily}`), fonts.load(`italic 400 ${cs.fontSize} ${cs.fontFamily}`)])
      .then(() => fonts.ready).then(start, start);
  } else {
    start();
  }
}
