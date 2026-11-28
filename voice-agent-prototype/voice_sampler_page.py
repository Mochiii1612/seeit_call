"""The listening page for voice_sampler.py: one self-contained HTML file, audio embedded."""

from __future__ import annotations

import json
from pathlib import Path
from statistics import median

TODAY = {"speaker": "priya", "pace": 1.0, "pauses": "tight"}  # what callers hear on 20 Sep


def _stats(screen: list[dict]) -> dict:
    """Per speaker: mean brightness, speed against the median speaker, pitch, clarity."""
    keys = [k for k in ("greeting", "te", "ta") if screen and k in screen[0]]
    total = {r["speaker"]: sum(r[k]["speech_s"] for k in keys) for r in screen}
    mid = median(total.values()) if total else 1
    out = {}
    for r in screen:
        bright = [r[k]["brightness_db"] for k in keys if r[k]["brightness_db"] is not None]
        pitch = [r[k]["pitch_hz"] for k in keys if r[k]["pitch_hz"]]
        out[r["speaker"]] = {
            "bright": round(sum(bright) / len(bright), 1) if bright else None,
            "speed": round((mid / total[r["speaker"]] - 1) * 100),  # + is faster than the median
            "pitch": round(median(pitch)) if pitch else None,
            "clarity": round((1 - sum(r[k]["cer"] for k in keys) / len(keys)) * 100),
        }
    return out


def write_page(clips: list[dict], speakers: list[str], paces: list[float], lines: list, notes: dict,
               path: Path) -> Path:
    screen_file = path.parent / "screen.json"
    screen = json.loads(screen_file.read_text()) if screen_file.exists() else []
    stats = _stats(screen)
    data = {
        "today": TODAY,
        "speakers": [{"id": s, "note": notes.get(s, ""), **stats.get(s, {})} for s in speakers],
        "paces": paces,
        "lines": [{"key": k, "lang": lang, "text": text, "label": label} for k, lang, text, label in lines],
        "clips": {f"{c['speaker']}|{c['pace']:g}|{c['line']}|{c['pauses']}": {
            "mp3": c["mp3"], "s": c["seconds"], "peaks": c["peaks"]} for c in clips},
        "all": sorted(({"id": s, **v} for s, v in stats.items()), key=lambda r: r["bright"] or 0),
    }
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    path.write_text(TEMPLATE.replace("__DATA__", blob), encoding="utf-8")
    return path


TEMPLATE = r"""<title>Trana Voice Audition</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Schibsted+Grotesk:wght@500;700;800&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&family=Noto+Sans+Telugu:wght@400;500&family=Noto+Sans+Tamil:wght@400;500&family=Noto+Sans+Devanagari:wght@400;500&display=swap">
<style>
:root {
  --ground: #edf0ed;
  --surface: #fbfcfa;
  --raised: #ffffff;
  --ink: #17201c;
  --muted: #58665f;
  --faint: #8a9690;
  --line: #d3dad5;
  --accent: #244f8f;
  --accent-soft: #dde6f4;
  --today: #a8650a;
  --today-soft: #f6ead6;
  --wave: #b9c3bd;
  --soft-end: #3d8a6a;
  --bright-end: #c2512b;
  --display: "Schibsted Grotesk", "IBM Plex Sans", system-ui, sans-serif;
  --body: "IBM Plex Sans", "Noto Sans Telugu", "Noto Sans Tamil", "Noto Sans Devanagari", system-ui, sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --ground: #111513; --surface: #181e1b; --raised: #1f2622; --ink: #e3e9e5;
    --muted: #9daba4; --faint: #6f7c76; --line: #2c3531; --accent: #93b5ee; --accent-soft: #1f2c42;
    --today: #e9a947; --today-soft: #33280f; --wave: #3d4843; --soft-end: #6cc29b; --bright-end: #ec7d57;
  }
}
:root[data-theme="dark"] {
  --ground: #111513; --surface: #181e1b; --raised: #1f2622; --ink: #e3e9e5;
  --muted: #9daba4; --faint: #6f7c76; --line: #2c3531; --accent: #93b5ee; --accent-soft: #1f2c42;
  --today: #e9a947; --today-soft: #33280f; --wave: #3d4843; --soft-end: #6cc29b; --bright-end: #ec7d57;
}
* { box-sizing: border-box; }
body { background: var(--ground); color: var(--ink); font: 15px/1.55 var(--body); }
.wrap { max-width: 1120px; margin: 0 auto; padding-inline: 20px; padding-block: 28px 64px; }
header { display: grid; gap: 10px; margin-bottom: 26px; max-width: 70ch; }
.eyebrow { font: 500 12px/1 var(--mono); letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
h1 { font: 800 clamp(28px, 4.2vw, 40px)/1.05 var(--display); letter-spacing: -.02em; margin: 0; text-wrap: balance; }
.lede { margin: 0; color: var(--muted); }
.quote { margin: 4px 0 0; padding: 10px 14px; border-left: 3px solid var(--today); background: var(--today-soft);
  border-radius: 0 8px 8px 0; font-size: 14px; }
.quote span { display: block; color: var(--muted); font-size: 13px; }
h2 { font: 700 13px/1 var(--mono); letter-spacing: .08em; text-transform: uppercase; color: var(--muted); margin: 0 0 12px; }
.layout { display: grid; grid-template-columns: minmax(0, 340px) minmax(0, 1fr); gap: 28px; align-items: start; }
@media (max-width: 820px) { .layout { grid-template-columns: minmax(0, 1fr); } }

.voices { display: grid; gap: 8px; }
.voice { position: relative; display: grid; gap: 6px; padding: 12px 14px; border: 1px solid var(--line);
  border-radius: 10px; background: var(--surface); cursor: pointer; }
.voice input { position: absolute; opacity: 0; pointer-events: none; }
.voice:has(input:checked) { border-color: var(--accent); background: var(--accent-soft); }
.voice:has(input:focus-visible) { outline: 2px solid var(--accent); outline-offset: 2px; }
.vtop { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.vname { font: 700 18px/1.1 var(--display); text-transform: capitalize; }
.chip { font: 500 11px/1 var(--mono); padding: 4px 6px; border-radius: 4px; letter-spacing: .03em; }
.chip.today { color: var(--today); background: var(--today-soft); }
.vmeta { font: 400 12px/1.4 var(--mono); color: var(--muted); font-variant-numeric: tabular-nums; }
.vnote { font-size: 13px; color: var(--ink); }
.meter { display: grid; grid-template-columns: auto 1fr auto; gap: 8px; align-items: center; font: 400 11px/1 var(--mono); color: var(--faint); }
.track { position: relative; height: 6px; border-radius: 3px;
  background: linear-gradient(90deg, var(--soft-end), var(--wave) 50%, var(--bright-end)); opacity: .55; }
.pin { position: absolute; top: -4px; width: 3px; height: 14px; border-radius: 2px; background: var(--ink); transform: translateX(-1px); }
.pin.ref { background: var(--today); height: 10px; top: -2px; }

.panel { display: grid; gap: 22px; }
.controls { display: flex; flex-wrap: wrap; gap: 18px 28px; padding: 16px; background: var(--surface);
  border: 1px solid var(--line); border-radius: 12px; }
fieldset { border: 0; margin: 0; padding: 0; display: grid; gap: 8px; }
legend { font: 600 13px/1 var(--body); margin-bottom: 8px; padding: 0; }
.seg { display: inline-flex; justify-self: start; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; background: var(--raised); }
.seg label { position: relative; }
.seg input { position: absolute; opacity: 0; }
.seg span { display: block; padding: 8px 12px; font: 500 13px/1 var(--mono); cursor: pointer; color: var(--muted);
  border-right: 1px solid var(--line); font-variant-numeric: tabular-nums; }
.seg label:last-child span { border-right: 0; }
.seg input:checked + span { background: var(--accent); color: var(--surface); }
.seg input:focus-visible + span { outline: 2px solid var(--accent); outline-offset: -2px; }
.hint { font-size: 12px; color: var(--faint); }

.lines { display: grid; gap: 10px; }
.line { display: grid; gap: 10px; padding: 14px 16px; background: var(--surface); border: 1px solid var(--line); border-radius: 12px; }
.lhead { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; align-items: baseline; }
.llabel { font: 600 13px/1.2 var(--body); }
.ldur { font: 400 12px/1 var(--mono); color: var(--muted); font-variant-numeric: tabular-nums; }
.ltext { font-size: 17px; line-height: 1.6; }
.lrow { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 12px; align-items: center; }
canvas { width: 100%; height: 44px; display: block; }
button { font: 600 13px/1 var(--body); border-radius: 8px; padding: 10px 14px; cursor: pointer; border: 1px solid transparent; }
button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.play { background: var(--accent); color: var(--surface); min-width: 92px; }
.ref { background: transparent; color: var(--today); border-color: var(--today); }
.playall { background: var(--ink); color: var(--surface); }
@media (max-width: 520px) {
  .lrow { grid-template-columns: 1fr 1fr; }
  .lrow canvas { grid-column: 1 / -1; grid-row: 1; }
}

.pick { display: grid; gap: 12px; padding: 16px; border-radius: 12px; border: 1px dashed var(--accent); background: var(--surface); }
.pick pre { margin: 0; padding: 12px 14px; background: var(--raised); border: 1px solid var(--line); border-radius: 8px;
  font: 500 13px/1.6 var(--mono); overflow-x: auto; }
.pick p { margin: 0; }
.pick strong { font-weight: 600; }
.pickrow { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }

details { margin-top: 36px; background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; }
summary { cursor: pointer; font-weight: 600; }
details p { color: var(--muted); max-width: 72ch; }
.tablewrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font: 400 13px/1.3 var(--mono); font-variant-numeric: tabular-nums; }
th, td { text-align: right; padding: 6px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
th:first-child, td:first-child { text-align: left; text-transform: capitalize; }
th { color: var(--muted); font-weight: 500; }
tr.short td { color: var(--accent); font-weight: 500; }
tr.today td { color: var(--today); font-weight: 500; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>

<div class="wrap">
  <header>
    <div class="eyebrow">Trana phone agent · Bulbul v3 · 8 kHz, as the phone line carries it</div>
    <h1>Pick the voice callers will hear</h1>
    <p class="lede">Choose a voice, a speed and a pause style, then play the lines. <em>Today's voice</em> plays the same line as callers hear it now, for comparison.</p>
    <p class="quote">“ఎందుకంత harshగా మాట్లాడుతున్నావు, కొంచెం smoothగా నెమ్మదిగా మాట్లాడు.”
      <span>What you told the agent on the 20 Sep call, 01:32: “Why so harsh? Talk a bit smoother and slower.”</span></p>
  </header>

  <div class="layout">
    <section aria-labelledby="h-voices">
      <h2 id="h-voices">Voice</h2>
      <div class="voices" id="voices"></div>
    </section>

    <section class="panel" aria-label="Speed, pauses and sample lines">
      <div class="controls">
        <fieldset>
          <legend>Speed</legend>
          <div class="seg" id="paces"></div>
          <span class="hint">Lower is slower. 1.0 is today's speed.</span>
        </fieldset>
        <fieldset>
          <legend>Pauses between phrases</legend>
          <div class="seg" id="pauses">
            <label><input type="radio" name="pauses" id="pauses-tight" value="tight"><span>tight (today)</span></label>
            <label><input type="radio" name="pauses" id="pauses-natural" value="natural"><span>natural</span></label>
          </div>
          <span class="hint">Tight caps pauses at 0.4 s. Natural keeps up to 0.7 s.</span>
        </fieldset>
      </div>

      <div>
        <div class="lhead" style="margin-bottom:12px">
          <h2 style="margin:0">Lines</h2>
          <button class="playall" id="playall" type="button">Play all</button>
        </div>
        <div class="lines" id="lines"></div>
      </div>

      <div class="pick" aria-live="polite">
        <h2 style="margin:0">Your pick</h2>
        <pre id="env"></pre>
        <p id="tell"></p>
      </div>
    </section>
  </div>

  <details>
    <summary>How the shortlist was chosen: all 37 Bulbul voices, measured</summary>
    <p>Every voice said the greeting, the Telugu line and the Tamil line at speed 1.0. <strong>Brightness</strong> is the energy in the 2–4 kHz band compared with 0.3–2 kHz, in dB; a higher number sounds sharper on a phone. <strong>Speed</strong> is the speaking time on the same text compared with the middle voice. <strong>Clarity</strong> is how much of the text Whisper wrote back correctly. Sorted from softest to brightest.</p>
    <div class="tablewrap"><table id="all"><thead><tr><th>Voice</th><th>Brightness</th><th>Speed</th><th>Pitch</th><th>Clarity</th></tr></thead><tbody></tbody></table></div>
  </details>
</div>

<script type="application/json" id="data">__DATA__</script>
<script>
(function () {
  const D = JSON.parse(document.getElementById("data").textContent);
  const T = D.today;
  const state = { speaker: T.speaker, pace: D.paces.includes(T.pace) ? T.pace : D.paces[D.paces.length - 1], pauses: T.pauses };
  const audio = new Audio();
  let playing = null;   // {line, key, kind}
  let queue = [];

  const key = (s, p, line, pa) => `${s}|${+p}|${line}|${pa}`;
  const pickKey = (line) => key(state.speaker, state.pace, line, state.pauses);
  const todayKey = (line) => key(T.speaker, T.pace, line, T.pauses);
  const fmtPct = (v) => v === 0 ? "average" : `${Math.abs(v)}% ${v > 0 ? "faster" : "slower"}`;
  const BMIN = -26, BMAX = -8;
  const pos = (b) => Math.max(0, Math.min(100, (b - BMIN) / (BMAX - BMIN) * 100));
  const todayStats = D.all.find((r) => r.id === T.speaker) || {};

  // Voices
  const vbox = document.getElementById("voices");
  D.speakers.forEach((s) => {
    const el = document.createElement("label");
    el.className = "voice";
    const isToday = s.id === T.speaker;
    el.innerHTML = `
      <input type="radio" name="voice" id="voice-${s.id}" value="${s.id}">
      <div class="vtop"><span class="vname">${s.id}</span>${isToday ? '<span class="chip today">on calls today</span>' : ""}</div>
      ${s.bright != null ? `<div class="meter" title="Brightness ${s.bright} dB"><span>softer</span>
        <div class="track"><span class="pin" style="left:${pos(s.bright)}%"></span>${!isToday && todayStats.bright != null ? `<span class="pin ref" style="left:${pos(todayStats.bright)}%" title="today's voice"></span>` : ""}</div>
        <span>brighter</span></div>` : ""}
      <div class="vmeta">${s.bright != null ? `${s.bright} dB · ${fmtPct(s.speed)} · ${s.pitch} Hz · clarity ${s.clarity}%` : ""}</div>
      ${s.note ? `<div class="vnote">${s.note}</div>` : ""}`;
    el.querySelector("input").checked = s.id === state.speaker;
    el.querySelector("input").addEventListener("change", () => { state.speaker = s.id; update(); });
    vbox.appendChild(el);
  });

  // Speeds
  const pbox = document.getElementById("paces");
  D.paces.forEach((p) => {
    const l = document.createElement("label");
    l.innerHTML = `<input type="radio" name="pace" id="pace-${p}" value="${p}"><span>${(+p).toFixed(2).replace(/0$/, "")}</span>`;
    l.querySelector("input").checked = +p === +state.pace;
    l.querySelector("input").addEventListener("change", () => { state.pace = +p; update(); });
    pbox.appendChild(l);
  });
  document.querySelectorAll('input[name="pauses"]').forEach((i) => {
    i.checked = i.value === state.pauses;
    i.addEventListener("change", () => { state.pauses = i.value; update(); });
  });

  // Lines
  const lbox = document.getElementById("lines");
  const rows = {};
  D.lines.forEach((ln) => {
    const el = document.createElement("article");
    el.className = "line";
    el.lang = ln.lang;
    el.innerHTML = `
      <div class="lhead"><span class="llabel">${ln.label}</span><span class="ldur"></span></div>
      <div class="ltext">${ln.text}</div>
      <div class="lrow">
        <button class="play" type="button">Play pick</button>
        <canvas aria-hidden="true"></canvas>
        <button class="ref" type="button">Today's voice</button>
      </div>`;
    const r = { el, dur: el.querySelector(".ldur"), canvas: el.querySelector("canvas"),
                play: el.querySelector(".play"), ref: el.querySelector(".ref") };
    r.play.addEventListener("click", () => { queue = []; toggle(ln.key, "pick"); });
    r.ref.addEventListener("click", () => { queue = []; toggle(ln.key, "today"); });
    rows[ln.key] = r;
    lbox.appendChild(el);
  });

  document.getElementById("playall").addEventListener("click", () => {
    queue = D.lines.map((l) => l.key);
    start(queue.shift(), "pick");
  });

  function toggle(line, kind) {
    if (playing && playing.line === line && playing.kind === kind && !audio.paused) { stop(); return; }
    start(line, kind);
  }
  function start(line, kind) {
    const k = kind === "pick" ? pickKey(line) : todayKey(line);
    const clip = D.clips[k];
    if (!clip) return;
    stop(true);
    playing = { line, key: k, kind };
    audio.src = "data:audio/mpeg;base64," + clip.mp3;
    audio.play().catch(() => {});
    labels();
    tick();
  }
  function stop(silent) {
    audio.pause();
    const was = playing;
    playing = null;
    if (was && !silent) { labels(); draw(was.line); }
    if (was && silent) draw(was.line);
  }
  audio.addEventListener("ended", () => {
    const was = playing; playing = null;
    if (was) { draw(was.line); }
    labels();
    if (queue.length) start(queue.shift(), "pick");
  });

  function labels() {
    D.lines.forEach((ln) => {
      const r = rows[ln.key];
      const on = playing && playing.line === ln.key;
      r.play.textContent = on && playing.kind === "pick" ? "Stop" : "Play pick";
      r.ref.textContent = on && playing.kind === "today" ? "Stop" : "Today's voice";
    });
  }

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function draw(line, progress) {
    const r = rows[line];
    const c = r.canvas;
    const dpr = window.devicePixelRatio || 1;
    const w = c.clientWidth, h = c.clientHeight;
    if (!w) return;
    if (c.width !== Math.round(w * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
    const g = c.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const kind = playing && playing.line === line ? playing.kind : "pick";
    const clip = D.clips[kind === "pick" ? pickKey(line) : todayKey(line)];
    if (!clip) return;
    // One time scale for every line: the longest clip on the page fills the width.
    const peaks = clip.peaks, bar = w / MAXBINS;
    const on = kind === "today" ? css("--today") : css("--accent");
    const off = css("--wave");
    const done = progress == null ? -1 : progress * peaks.length;
    for (let i = 0; i < peaks.length; i++) {
      const v = Math.max(1.5, peaks[i] / 99 * (h - 4));
      g.fillStyle = i < done ? on : (progress == null && kind === "pick" ? css("--muted") : off);
      g.fillRect(i * bar, (h - v) / 2, Math.max(1, bar - 1), v);
    }
  }
  const MAXBINS = Math.max(...Object.values(D.clips).map((c) => c.peaks.length));
  function tick() {
    if (!playing) return;
    const p = audio.duration ? audio.currentTime / audio.duration : 0;
    draw(playing.line, p);
    requestAnimationFrame(tick);
  }

  function update() {
    D.lines.forEach((ln) => {
      const pick = D.clips[pickKey(ln.key)], today = D.clips[todayKey(ln.key)];
      rows[ln.key].dur.textContent = pick ? `${pick.s.toFixed(1)} s` + (today && pickKey(ln.key) !== todayKey(ln.key) ? ` · today ${today.s.toFixed(1)} s` : "") : "";
      if (!playing || playing.line !== ln.key) draw(ln.key);
    });
    document.getElementById("env").textContent =
      `SARVAM_TTS_SPEAKER=${state.speaker}\nSARVAM_TTS_PACE=${(+state.pace).toFixed(2)}\nSARVAM_TTS_PAUSES=${state.pauses}`;
    const same = state.speaker === T.speaker && +state.pace === +T.pace && state.pauses === T.pauses;
    document.getElementById("tell").innerHTML = same
      ? "This is what callers hear today. Pick something else to compare."
      : `Tell Claude: <strong>“${state.speaker}, speed ${(+state.pace).toFixed(2)}, ${state.pauses} pauses”</strong>. The greeting and goodbye clips are then re-recorded in that voice, so the whole call matches.`;
  }

  // All voices table
  const tb = document.querySelector("#all tbody");
  const short = new Set(D.speakers.map((s) => s.id));
  D.all.forEach((r) => {
    const tr = document.createElement("tr");
    if (r.id === T.speaker) tr.className = "today"; else if (short.has(r.id)) tr.className = "short";
    tr.innerHTML = `<td>${r.id}${r.id === T.speaker ? " (today)" : short.has(r.id) ? " ·" : ""}</td><td>${r.bright} dB</td><td>${fmtPct(r.speed)}</td><td>${r.pitch} Hz</td><td>${r.clarity}%</td>`;
    tb.appendChild(tr);
  });

  update();
  window.addEventListener("resize", () => D.lines.forEach((l) => draw(l.key)));
  if (window.matchMedia) {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    mq.addEventListener && mq.addEventListener("change", () => D.lines.forEach((l) => draw(l.key)));
  }
  new MutationObserver(() => D.lines.forEach((l) => draw(l.key)))
    .observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
})();
</script>
"""
