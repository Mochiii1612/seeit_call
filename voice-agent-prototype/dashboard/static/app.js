// Small touches on top of pages that work without it: the phone menu, the six code boxes, voice
// previews, suggested names,
// and the resend countdown. Loaded from here only (the Content-Security-Policy allows no inline script).
document.documentElement.classList.add("js");

// The sidebar on a phone: a menu button opens and closes the links.
for (const button of document.querySelectorAll(".nav-toggle")) {
  button.addEventListener("click", () => {
    const sidebar = button.closest(".sidebar");
    const open = sidebar.classList.toggle("open");
    button.setAttribute("aria-expanded", String(open));
  });
}

// The code boxes: one digit each, the cursor moves on, a pasted code fills them all.
const boxes = Array.from(document.querySelectorAll(".code-digits input"));
function fill(from, digits) {
  let i = from;
  for (const d of digits) {
    if (i >= boxes.length) break;
    boxes[i].value = d;
    boxes[i].classList.add("filled");
    i += 1;
  }
  boxes[Math.min(i, boxes.length - 1)].focus();
  if (boxes.every((b) => /^[0-9]$/.test(b.value))) boxes[0].form.requestSubmit();
}
boxes.forEach((box, i) => {
  box.addEventListener("input", () => {
    const digits = box.value.replace(/[^0-9]/g, "");
    box.value = "";
    box.classList.remove("filled");
    if (digits) fill(i, digits);
  });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Backspace" && !box.value && i > 0) {
      boxes[i - 1].value = "";
      boxes[i - 1].classList.remove("filled");
      boxes[i - 1].focus();
      event.preventDefault();
    }
  });
  box.addEventListener("paste", (event) => {
    const digits = (event.clipboardData.getData("text") || "").replace(/[^0-9]/g, "");
    if (digits) {
      event.preventDefault();
      fill(i, digits);
    }
  });
});

// "Resend in 0:24": counts down, then the resend button wakes up.
const resend = document.querySelector("[data-resend-after]");
if (resend) {
  let left = Number(resend.dataset.resendAfter) || 0;
  const label = resend.querySelector(".resend-label");
  const button = resend.querySelector("button");
  const tick = () => {
    if (left <= 0) {
      button.disabled = false;
      label.textContent = "";
      return;
    }
    button.disabled = true;
    label.textContent = ` in 0:${String(left).padStart(2, "0")}`;
    left -= 1;
    setTimeout(tick, 1000);
  };
  tick();
}

// An employee's tabs and the Pipeline's tabs scroll sideways on a phone: bring the open one into view.
for (const tab of document.querySelectorAll('.tabs a[aria-current="page"], .plx-tabs a[aria-current="page"]')) {
  const bar = tab.parentElement;
  bar.scrollLeft += tab.getBoundingClientRect().left - bar.getBoundingClientRect().left - (bar.clientWidth - tab.offsetWidth) / 2;
}

// Voice previews: ▶ plays the voice's recorded sample (one at a time); pressing it again stops it.
let playing = null;
for (const button of document.querySelectorAll("button.voice-play[data-src]")) {
  button.addEventListener("click", (event) => {
    event.preventDefault();
    if (playing && playing.button === button) {
      playing.audio.pause(); button.classList.remove("playing"); playing = null; return;
    }
    if (playing) { playing.audio.pause(); playing.button.classList.remove("playing"); }
    const audio = new Audio(button.dataset.src);
    playing = { audio, button };
    button.classList.add("playing");
    audio.addEventListener("ended", () => { button.classList.remove("playing"); playing = null; });
    audio.play().catch(() => { button.classList.remove("playing"); playing = null; });
  });
}

// Review's suggested names: a click fills the name in (no reload), and the names offered follow
// the voice chosen. A suggested name left as it was changes with the voice, as the server does.
const nameInput = document.getElementById("employee-name");
const nameSets = Array.from(document.querySelectorAll(".name-set"));
if (nameInput && nameSets.length) {
  const mark = () => {
    for (const chip of document.querySelectorAll(".name-chip")) {
      chip.classList.toggle("name-chip-on", chip.value === nameInput.value.trim());
    }
  };
  for (const chip of document.querySelectorAll(".name-chip")) {
    chip.addEventListener("click", (event) => { event.preventDefault(); nameInput.value = chip.value; mark(); });
  }
  nameInput.addEventListener("input", mark);
  for (const radio of document.querySelectorAll('.voices input[name="voice"]')) {
    radio.addEventListener("change", () => {
      const gender = radio.closest(".voice").dataset.gender;
      const shown = nameSets.find((set) => !set.hidden);
      const wasSuggested = shown && Array.from(shown.querySelectorAll(".name-chip")).some((c) => c.value === nameInput.value.trim());
      for (const set of nameSets) set.hidden = set.dataset.gender !== gender;
      const next = nameSets.find((set) => !set.hidden);
      if (wasSuggested && shown !== next && next) nameInput.value = next.querySelector(".name-chip").value;
      mark();
    });
  }
}

// A call's page (17 Dec 2026 design): the player (play, the time, the waveform, the speed, the volume,
// one ⋮ to download), the turn being heard lit and kept in view, a click on a turn plays from there;
// the tabs (Conversation, AI Summary, Key Details, Timeline); the list beside it searched and filtered.
const player = document.getElementById("call-player");
const transcript = player && document.querySelector('.transcript[data-follows="call-player"]');
if (player && transcript) {
  const scroller = transcript.closest(".cvp-panel") || transcript;
  const turns = Array.from(transcript.querySelectorAll(".turn[data-start]"))
    .map((li) => ({ li, start: parseFloat(li.dataset.start) }))
    .filter((t) => !Number.isNaN(t.start));
  let lit = null;
  const light = () => {
    const now = player.currentTime;
    let found = null;
    for (const t of turns) {
      if (t.start <= now + 0.05) found = t.li;
      else break;
    }
    if (player.paused && now === 0) found = null;  // nothing played yet
    if (found === lit) return;
    if (lit) lit.classList.remove("turn-playing");
    lit = found;
    if (!lit) return;
    lit.classList.add("turn-playing");
    if (!player.paused && lit.offsetParent) {
      // Kept in view: inside the conversation's own box when it scrolls by itself (a wide window), else the page.
      const box = lit.getBoundingClientRect();
      const own = scroller.scrollHeight > scroller.clientHeight + 1 && getComputedStyle(scroller).overflowY === "auto";
      const area = own ? scroller.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
      if (box.top < area.top || box.bottom > area.bottom) {
        if (own) scroller.scrollBy({ top: box.top - area.top - (area.bottom - area.top - box.height) / 2, behavior: "smooth" });
        else lit.scrollIntoView({ block: "center", behavior: "smooth" });
      }
    }
  };
  for (const event of ["timeupdate", "seeked", "play"]) player.addEventListener(event, light);
  for (const t of turns) {
    t.li.querySelector(".turn-text")?.addEventListener("click", () => {
      player.currentTime = t.start;
      player.play();
    });
  }
  // The page's own controls in place of the browser's (which stay for no script).
  const controls = document.querySelector("[data-controls]");
  if (controls) {
    player.controls = false;
    controls.hidden = false;
    const box = player.closest("[data-player]");
    const wave = controls.querySelector("[data-wave]");
    const bars = Array.from(wave.querySelectorAll("rect"));
    const nowText = controls.querySelector("[data-now]");
    const totalText = controls.querySelector("[data-total]");
    const fallback = Number(wave.getAttribute("aria-valuemax")) || 0;
    const length = () => (player.duration && isFinite(player.duration) ? player.duration : fallback);
    const mss = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
    const draw = () => {
      const whole = length();
      const part = whole ? Math.min(1, player.currentTime / whole) : 0;
      const heard = Math.round(part * bars.length);
      bars.forEach((b, i) => b.classList.toggle("is-heard", i < heard));
      nowText.textContent = mss(player.currentTime);
      wave.setAttribute("aria-valuenow", String(Math.round(player.currentTime)));
      wave.setAttribute("aria-valuetext", `${mss(player.currentTime)} of ${mss(whole)}`);
    };
    const seekTo = (seconds) => {
      const go = () => { player.currentTime = Math.max(0, Math.min(length() || 0, seconds)); draw(); };
      if (player.readyState > 0) go(); else player.addEventListener("loadedmetadata", go, { once: true });
    };
    controls.querySelector("[data-play]").addEventListener("click", () => { if (player.paused) player.play(); else player.pause(); });
    player.addEventListener("play", () => box.classList.add("is-playing"));
    player.addEventListener("pause", () => box.classList.remove("is-playing"));
    player.addEventListener("ended", () => box.classList.remove("is-playing"));
    player.addEventListener("timeupdate", draw);
    player.addEventListener("seeked", draw);
    player.addEventListener("loadedmetadata", () => { if (player.duration && isFinite(player.duration)) totalText.textContent = mss(player.duration); });
    wave.addEventListener("click", (e) => {
      const rect = wave.getBoundingClientRect();
      const whole = length();
      if (whole) seekTo(((e.clientX - rect.left) / rect.width) * whole);
      if (player.paused) player.play();
    });
    wave.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 5, ArrowLeft: -5, Home: -Infinity, End: Infinity }[e.key];
      if (step === undefined) return;
      e.preventDefault();
      seekTo(Number.isFinite(step) ? player.currentTime + step : (step > 0 ? length() : 0));
    });
    const mute = controls.querySelector("[data-mute]");
    mute?.addEventListener("click", () => { player.muted = !player.muted; });
    player.addEventListener("volumechange", () => {
      box.classList.toggle("is-muted", player.muted);
      mute?.setAttribute("aria-pressed", player.muted ? "true" : "false");
      mute?.setAttribute("aria-label", player.muted ? "Unmute" : "Mute");
    });
  }
  // The speed pill (1x ⌄) and the ⋮: each closes on a click outside, on Escape, and once used.
  const pops = Array.from(document.querySelectorAll(".player-menu, .cv-speed"));
  document.addEventListener("click", (e) => { for (const p of pops) if (p.open && !p.contains(e.target)) p.removeAttribute("open"); });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    for (const p of pops) if (p.open) { p.removeAttribute("open"); p.querySelector("summary").focus(); }
  });
  for (const item of document.querySelectorAll(".player-menu .menu-item")) {
    item.addEventListener("click", () => item.closest("details").removeAttribute("open"));
  }
  const speeds = document.querySelector(".speeds");
  if (speeds) {
    speeds.hidden = false;
    const buttons = Array.from(speeds.querySelectorAll("button[data-rate]"));
    const shown = document.querySelector("[data-rate-shown]");
    for (const button of buttons) {
      button.addEventListener("click", () => {
        player.playbackRate = parseFloat(button.dataset.rate);
        button.closest("details")?.removeAttribute("open");
      });
    }
    // Keep the buttons and the pill in step with the speed, however it was changed.
    player.addEventListener("ratechange", () => {
      for (const b of buttons) {
        const on = parseFloat(b.dataset.rate) === player.playbackRate;
        b.classList.toggle("speed-on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      }
      if (shown) shown.textContent = `${player.playbackRate}x`;
    });
  }
}

(function () {
  // The tabs: one panel at a time (all of them, one under the other, without script).
  const bar = document.querySelector("[data-cvp-tabs]");
  if (!bar) return;
  const links = Array.from(bar.querySelectorAll("a[role=tab]"));
  const show = (id) => {
    for (const link of links) {
      const on = link.getAttribute("aria-controls") === id;
      link.setAttribute("aria-selected", on ? "true" : "false");
      const panel = document.getElementById(link.getAttribute("aria-controls"));
      if (panel) panel.hidden = !on;
    }
  };
  for (const link of links) link.addEventListener("click", (e) => { e.preventDefault(); show(link.getAttribute("aria-controls")); });
  // Links into a tab (the snapshot's "7 details", a turn's "Where it was said") open it first.
  for (const go of document.querySelectorAll("[data-tab-go]")) {
    go.addEventListener("click", () => show(go.dataset.tabGo));
  }
  for (const chip of document.querySelectorAll(".picked .pchip[href^='#t']")) chip.addEventListener("click", () => show("cv-talk"));
  const target = window.location.hash.slice(1);
  show(links.some((l) => l.getAttribute("aria-controls") === target) ? target : "cv-talk");
  // Edit this lead, from the Next action ⋯: opens the form under the lead's details.
  for (const open of document.querySelectorAll("[data-open-edit]")) {
    open.addEventListener("click", () => {
      const edit = document.getElementById("lead-edit");
      if (edit) { edit.open = true; open.closest("details")?.removeAttribute("open"); }
    });
  }
  // Reschedule and the ⋯ beside it: one open at a time, closed by a click outside or Escape.
  const pops = Array.from(document.querySelectorAll(".cvp-pop"));
  for (const pop of pops) pop.addEventListener("toggle", () => { if (pop.open) for (const o of pops) if (o !== pop) o.removeAttribute("open"); });
  document.addEventListener("click", (e) => { for (const p of pops) if (p.open && !p.contains(e.target)) p.removeAttribute("open"); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") for (const p of pops) p.removeAttribute("open"); });
})();

(function () {
  // The list beside the call: search it, and All / Leads / Booked / Callback.
  const tools = document.querySelector("[data-cl-tools]");
  if (!tools) return;
  tools.hidden = false;
  const items = Array.from(document.querySelectorAll("[data-cl-item]"));
  const none = document.querySelector("[data-cl-none]");
  const search = tools.querySelector("[data-cl-search]");
  const pills = Array.from(tools.querySelectorAll("[data-cl-filter]"));
  let kind = "all";
  const apply = () => {
    const words = search.value.trim().toLowerCase();
    let shown = 0;
    for (const li of items) {
      const fits = (kind === "all" || (kind === "lead" ? li.dataset.lead === "1" : li.dataset.outcome === kind))
        && (!words || li.textContent.toLowerCase().includes(words));
      li.hidden = !fits;
      if (fits) shown += 1;
    }
    if (none) none.hidden = shown > 0 || !items.length;
  };
  search.addEventListener("input", apply);
  for (const pill of pills) {
    pill.addEventListener("click", () => {
      kind = pill.dataset.clFilter;
      for (const p of pills) { p.classList.toggle("is-on", p === pill); p.setAttribute("aria-pressed", p === pill ? "true" : "false"); }
      apply();
    });
  }
})();

// A call's page: its list scrolls to the open call (only the list, not the page).
const openItem = document.querySelector(".call-items .is-open");
if (openItem) {
  const list = openItem.closest(".call-items");
  list.scrollTop = openItem.offsetTop - list.offsetTop - list.clientHeight / 3;
}

// Light or dark: the two buttons in the menu change the page at once and remember
// it (cv_theme, which the server reads for the next page). Without script, the form posts to /theme.
for (const form of document.querySelectorAll("[data-theme-switch]")) {
  const buttons = Array.from(form.querySelectorAll("button[name=theme]"));
  for (const button of buttons) {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      const theme = button.value === "dark" ? "dark" : "light";
      document.documentElement.dataset.theme = theme;
      document.cookie = `cv_theme=${theme}; path=/; max-age=34560000; SameSite=Lax${location.protocol === "https:" ? "; Secure" : ""}`;
      for (const b of buttons) b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
  }
}

// List filters: a menu applies as soon as it changes (the Apply button is for no script).
for (const form of document.querySelectorAll("form[data-autosubmit]")) {
  for (const control of form.querySelectorAll("select, input[type=checkbox]")) {
    control.addEventListener("change", () => form.requestSubmit());
  }
}

// An employee card's ⋮ menu: one open at a time; closes on a click outside it or on Escape.
const cardMenus = Array.from(document.querySelectorAll(".card-menu, .cal-menu, .plx-menu, .plx-more"));  // and the Calendar's Show menu, People's row menus and More filters
if (cardMenus.length) {
  for (const menu of cardMenus) {
    menu.addEventListener("toggle", () => {
      if (menu.open) for (const other of cardMenus) if (other !== menu) other.removeAttribute("open");
    });
  }
  document.addEventListener("click", (e) => {
    for (const menu of cardMenus) if (!menu.contains(e.target)) menu.removeAttribute("open");
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    for (const menu of cardMenus) {
      if (menu.open) { menu.removeAttribute("open"); menu.querySelector("summary").focus(); }
    }
  });
}

// Pipeline tables (People, To-do): a row's menu opens over the page, below its button (above it near the
// window's foot), so the table's sideways scroll box doesn't cut it off; it closes when the page scrolls.
(() => {
  const menus = Array.from(document.querySelectorAll(".plx-table-wrap .plx-menu"));
  if (!menus.length) return;
  const place = (menu) => {
    const list = menu.querySelector(".plx-menu-list");
    if (!list) return;
    const button = menu.querySelector("summary").getBoundingClientRect();
    list.style.position = "fixed";
    list.style.right = "auto";
    list.style.left = Math.max(8, Math.min(button.right - list.offsetWidth, window.innerWidth - list.offsetWidth - 8)) + "px";
    const below = button.bottom + 4;
    list.style.top = (below + list.offsetHeight > window.innerHeight - 8 && button.top - list.offsetHeight - 4 > 8
      ? button.top - list.offsetHeight - 4 : below) + "px";
  };
  for (const menu of menus) menu.addEventListener("toggle", () => { if (menu.open) place(menu); });
  // Not while someone is typing in it: a phone's keyboard opening resizes the window and scrolls the box into view.
  const closeAll = (e) => {
    for (const menu of menus) if (menu.open && !(e && menu.contains(e.target)) && !menu.contains(document.activeElement)) menu.removeAttribute("open");
  };
  window.addEventListener("scroll", closeAll, { capture: true, passive: true });
  window.addEventListener("resize", () => closeAll());
})();

// A link to a closed <details> (e.g. a campaign's "Change name or type" at the foot of its page) opens it.
(function () {
  function openTarget() {
    var id = decodeURIComponent(location.hash.slice(1));
    var el = id && document.getElementById(id);
    if (el && el.tagName === "DETAILS" && !el.open) { el.open = true; el.scrollIntoView({block: "start"}); }
  }
  window.addEventListener("hashchange", openTarget);
  openTarget();
})();

// Hire: the new employee interviews the owner, one question at a time (18 Dec 2026 designs: "Question
// 3 of 8" and a bar above the chat). Each answer is written into the form's own field (hidden here;
// without this script the form shows as it is), shows as the owner's message (click one to change it),
// and the next question follows. An example (or a form sent back) arrives answered: the chat starts at
// the end, Draft ready.
// The third question offers a document (a brochure, price list or notes), as does the clip in the
// answer box at any time: /hire/read says what it answers, which fills the boxes and shows as one
// message (tap a line to change it); only what it doesn't say is asked after it. The file stays in the
// form's own file box and goes with the answers on Draft.
for (const form of document.querySelectorAll("[data-hire-chat]")) {
  if (form.dataset.can !== "1") continue;
  const qs = [...form.querySelectorAll("[data-q]")];
  const thread = form.querySelector("[data-thread]");
  const composer = form.querySelector("[data-composer]");
  const foot = form.querySelector("[data-foot]");
  const docInput = form.querySelector("[data-doc]");
  const count = form.querySelector("[data-count]");
  const bar = form.querySelector("[data-progress-bar]");
  const langs = form.querySelector("[data-langs]");
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  const svg = (paths) => {
    const ns = "http://www.w3.org/2000/svg";
    const s = document.createElementNS(ns, "svg");
    for (const [k, v] of Object.entries({ width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
      "stroke-width": 1.9, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" })) s.setAttribute(k, v);
    for (const d of paths) {
      const p = document.createElementNS(ns, "path");
      p.setAttribute("d", d);
      s.append(p);
    }
    return s;
  };
  const PLUS = ["M12 5v14M5 12h14"];
  const SEND = ["M21 3 10.5 13.5M21 3l-6.5 18-4-7.5L3 9.5Z"];
  const UPLOAD = ["M12 15V4M7.5 8.5 12 4l4.5 4.5", "M4 15v3.5A1.5 1.5 0 0 0 5.5 20h13a1.5 1.5 0 0 0 1.5-1.5V15"];
  const isPick = (q) => q.tagName === "FIELDSET";
  const isDoc = (q) => q.dataset.q === "doc";
  const docAt = qs.findIndex(isDoc);
  // The website answer, checked as the server does (dashboard/knowledge.py site_url, means_no_site).
  const SITE = /^(https?:\/\/)?[a-z0-9-]+(\.[a-z0-9-]+)+(:(80|443))?(\/\S*)?$/i;
  const NO_SITE = new Set(["no", "nope", "none", "nil", "na", "n/a", "nothing", "nahi", "nahin", "nai", "ledu", "illa",
                           "illai", "లేదు", "లేవు", "नहीं", "नही", "இல்லை", "ಇಲ್ಲ", "ഇല്ല"]);
  const noSite = (typed) => {
    const text = typed.trim().toLowerCase();
    if (!text || text.replace(/[.!]+$/, "").includes(".")) return false;
    return text.split(/[\s,!?।.]+/).some((w) => NO_SITE.has(w))
      || ["don't have", "dont have", "do not have", "not yet", "no website", "not available"].some((p) => text.includes(p));
  };
  const keyOf = (q) => q.dataset.q;
  const answerOf = (q) => {
    if (isDoc(q)) return doc ? doc.name : "";
    if (!isPick(q)) return q.querySelector("input, textarea").value.trim();
    const picked = [...q.querySelectorAll("input[type=checkbox]:checked")].map((b) => b.dataset.label);
    const more = q.querySelector("[data-more]");
    if (more && more.value.trim()) picked.push(more.value.trim());
    return picked.join(", ");
  };
  // The questions asked, as indexes into qs: all of them, or after a document only what it lacks.
  let order = qs.map((_, i) => i);
  // A form sent back with an error starts at the question it is about (the website, say), else the first.
  const invalid = qs.findIndex((q) => q.querySelector("[aria-invalid]"));
  let at = invalid >= 0 ? invalid : form.dataset.ready ? order.length : 0;
  let doc = null;            // { name, passages, file, shown: keys it answered, missing: keys it didn't }
  let reading = "";          // the name of a file being read
  let docError = "";
  const touched = new Set(); // questions the owner answered here: a document doesn't overwrite them
  const fromDoc = new Set(); // boxes the document filled: a new document replaces them
  const DOC_ASKS = ["biz", "offer", "hours", "lang", "ask"]; // website and "anything else": the document stands in
  const SHORT = { biz: "Business", offer: "Services and prices", hours: "Open", lang: "Languages", ask: "Asks callers for",
                  website: "Website", words: "Rules" };
  form.classList.add("is-chat");
  thread.hidden = false;
  composer.hidden = false;
  if (langs) langs.hidden = false;
  // The new employee's face (templates/_avatar.html), beside each of its messages.
  const faceTemplate = form.closest(".hc")?.querySelector("template[data-hc-face]");
  const withFace = (li) => {
    if (faceTemplate) li.prepend(faceTemplate.content.cloneNode(true));
    return li;
  };

  const them = (text, fresh) => {
    const li = el("li", "hc-msg hc-them" + (fresh ? " is-new" : ""));
    li.append(el("span", "hc-bubble", text));
    return withFace(li);
  };
  const me = (text, n) => {
    const li = el("li", "hc-msg hc-me");
    const b = el("button", "hc-bubble" + (text ? "" : " is-skip"), text || "Skipped");
    b.type = "button";
    b.title = "Change this answer";
    b.addEventListener("click", () => { at = n; render({ focus: true }); });
    li.append(b);
    return li;
  };
  const hint = (text) => {
    composer.querySelector(".hc-hint")?.remove();
    composer.append(el("p", "hc-hint", text));
  };
  const next = () => {
    touched.add(keyOf(qs[order[at]]));
    at += 1;
    render({ typing: true });
    setTimeout(() => render({ focus: true, scroll: true }), 450);
  };

  const applyDoc = (data, file) => {
    const found = data.found || {};
    for (const name of fromDoc) if (form.elements[name]) form.elements[name].value = "";
    fromDoc.clear();
    for (const name of ["biz", "offer", "hours", "website", "words", "ask_more"]) {
      const f = form.elements[name];
      if (f && found[name] && !f.value.trim() && !touched.has(name)) { f.value = found[name]; fromDoc.add(name); }
    }
    for (const name of ["lang", "ask"]) {
      if (!(found[name] || []).length || touched.has(name)) continue;
      for (const box of form.querySelectorAll(`input[type=checkbox][name=${name}]`)) box.checked = found[name].includes(box.value);
    }
    const has = (key) => key === "lang" ? (found.lang || []).length > 0
                       : key === "ask" ? (found.ask || []).length > 0 || !!found.ask_more
                       : !!found[key];
    const known = (q) => touched.has(keyOf(q)) || (isPick(q) ? has(keyOf(q)) : !!answerOf(q));
    const shown = qs.filter((q) => !isDoc(q) && !touched.has(keyOf(q)) && has(keyOf(q))).map(keyOf);
    const missing = qs.filter((q) => DOC_ASKS.includes(keyOf(q)) && !known(q)).map(keyOf);
    doc = { name: data.name || file.name, passages: data.passages || 0, file, shown, missing };
    // What was answered before stays as it was; then the document; then only what it doesn't say.
    const before = qs.map((_, i) => i).filter((i) => i !== docAt && touched.has(keyOf(qs[i])));
    const after = qs.map((_, i) => i).filter((i) => missing.includes(keyOf(qs[i])) && !before.includes(i));
    order = [...before, docAt, ...after];
    at = before.length + 1;
    touched.add("doc");
  };

  const reopen = (i) => {
    if (!order.includes(i)) order = [...order, i].sort((a, b) => a - b);
    at = order.indexOf(i);
    render({ focus: true });
  };

  // What the document answered, one line a question; a line reopens its question.
  const found = () => {
    const li = el("li", "hc-msg hc-them");
    const box = el("div", "hc-bubble hc-found");
    const lines = qs.map((q, i) => [q, i]).filter(([q]) => doc.shown.includes(keyOf(q)) && answerOf(q));
    box.append(el("p", null, lines.length
      ? `I read ${doc.name}. Here's what I picked up (tap a line to change it):`
      : `I read ${doc.name}. I'll use it to answer callers' questions.`));
    if (lines.length) {
      const list = el("dl", "hc-found-list");
      for (const [q, i] of lines) {
        const row = el("div", "hc-found-row");
        const b = el("button", "hc-found-v", answerOf(q));
        b.type = "button";
        b.title = "Change this";
        b.addEventListener("click", () => reopen(i));
        const dd = el("dd");
        dd.append(b);
        row.append(el("dt", null, SHORT[keyOf(q)] || q.querySelector(".hc-label").firstChild.textContent.trim()), dd);
        list.append(row);
      }
      box.append(list);
    }
    const left = doc.missing.filter((k) => !touched.has(k)).length;
    if (left) box.append(el("p", null, left === 1 ? "Just one thing it doesn't say." : `${left} things it doesn't say, then we're done.`));
    li.append(box);
    return withFace(li);
  };

  const fileBubble = (name) => {
    const li = el("li", "hc-msg hc-me");
    const b = el("button", "hc-bubble hc-file", name);
    b.type = "button";
    b.title = "Use a different file";
    b.addEventListener("click", () => docInput.click());
    li.append(b);
    return li;
  };

  docInput?.addEventListener("change", async () => {
    const file = docInput.files[0];
    if (!file) return;
    docError = "";
    reading = file.name;
    render({ scroll: true });
    const body = new FormData();
    body.append("csrf", form.elements.csrf.value);
    body.append("doc", file, file.name);
    let data;
    try {
      const r = await fetch("/hire/read", { method: "POST", body, credentials: "same-origin" });
      data = await r.json().catch(() => ({ ok: false, error: "Something went wrong. Try again." }));
    } catch {
      data = { ok: false, error: "That didn't reach us. Check your connection and try again." };
    }
    reading = "";
    if (!data.ok) {
      docError = `I couldn't read ${file.name}. ${data.error || ""}`.trim();
      const keep = new DataTransfer(); // the document read before, if any, stays the one sent
      if (doc && doc.file) keep.items.add(doc.file);
      docInput.files = keep.files;
      render({ focus: true, scroll: true });
      return;
    }
    applyDoc(data, file);
    render({ focus: true, scroll: true });
  });

  // "Question 3 of 8" and the bar under it.
  const progress = () => {
    if (!count || !bar) return;
    const total = order.length;
    const done = at >= total;
    count.hidden = false;
    bar.hidden = false;
    count.textContent = done ? "All done" : `Question ${at + 1} of ${total}`;
    bar.querySelector("[data-progress]").style.width = `${Math.round(100 * Math.min(at, total) / Math.max(total, 1))}%`;
  };

  // The box at the foot: what is typed, the clip for a document, and send (or Continue for a pick).
  const inputBar = (q, onSend, label) => {
    const row = el("div", "hc-bar");
    let input = null;
    const field = q && !isPick(q) && !isDoc(q) ? q.querySelector("input, textarea")
                : q && isPick(q) ? q.querySelector("[data-more]") : null;
    if (field) {
      input = el("input", "hc-input");
      input.placeholder = field.placeholder || "Type your answer…";
      input.value = field.value;
      input.maxLength = field.maxLength > 0 ? field.maxLength : 400;
      if (field.inputMode) input.inputMode = field.inputMode;
      input.setAttribute("aria-label", q.querySelector(".hc-label")?.textContent.trim() || "Your answer");
      input.addEventListener("input", () => { field.value = input.value; });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); send.click(); } });
    } else {
      input = el("input", "hc-input");
      input.placeholder = q && isDoc(q) ? "Upload a document, or skip for now" : q && isPick(q) ? "Pick above, then continue" : "Type your answer…";
      input.disabled = true;
      input.setAttribute("aria-label", "Your answer");
    }
    if (docInput) {  // "+" on the left, as in ChatGPT: opens the file picker
      const plus = el("button", "hc-iconbtn hc-plus");
      plus.type = "button";
      plus.title = "Add a file: a brochure, price list or notes";
      plus.setAttribute("aria-label", plus.title);
      plus.append(svg(PLUS));
      plus.addEventListener("click", () => docInput.click());
      row.append(plus);
    }
    row.append(input);
    const send = el("button", label ? "hc-send hc-send-text" : "hc-send");
    send.type = "button";
    if (label) send.textContent = label;
    else { send.append(svg(SEND)); send.setAttribute("aria-label", "Send"); send.title = "Send"; }
    send.disabled = !onSend;
    if (onSend) send.addEventListener("click", () => onSend(input));
    row.append(send);
    return { row, input, send };
  };

  const compose = (focus) => {
    composer.replaceChildren();
    progress();
    foot.hidden = at < order.length || !!reading;
    if (reading) { composer.append(inputBar(null, null).row); return; }
    if (at >= order.length) { if (docError) hint(docError); return; }
    const q = qs[order[at]];
    let made;
    if (isDoc(q)) {
      const card = el("div", "hc-doccard");
      const icon = el("span", "hc-doccard-icon");
      icon.append(svg(["M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z", "M14 3v5h5", "M12 17v-6M9.5 13.5 12 11l2.5 2.5"]));
      const text = el("div", "hc-doccard-text");
      text.append(el("strong", null, "Share business documents"), el("span", null, "Optional. Upload a brochure, price list or service document."));
      const actions = el("div", "hc-doccard-actions");
      const up = el("button", "btn btn-primary hc-doccard-up");
      up.type = "button";
      up.append(svg(UPLOAD), " Upload document");
      up.addEventListener("click", () => docInput.click());
      const skip = el("button", "btn btn-quiet hc-doccard-skip", doc ? "Keep this one" : "Skip for now");
      skip.type = "button";
      skip.addEventListener("click", () => next());
      actions.append(up, skip);
      text.append(actions);
      card.append(icon, text);
      composer.append(card);
      made = inputBar(q, null);
      composer.append(made.row);
      if (docError) hint(docError);
      if (focus) up.focus({ preventScroll: true });
      return;
    }
    if (isPick(q)) {
      const opts = el("div", "hc-opts");
      for (const box of q.querySelectorAll("input[type=checkbox]")) {
        const b = el("button", "hc-chip hc-toggle" + (box.checked ? " is-on" : ""), box.dataset.label);
        b.type = "button";
        b.setAttribute("aria-pressed", String(box.checked));
        b.addEventListener("click", () => {
          box.checked = !box.checked;
          b.classList.toggle("is-on", box.checked);
          b.setAttribute("aria-pressed", String(box.checked));
        });
        opts.append(b);
      }
      composer.append(opts);
      made = inputBar(q, () => {
        if (q.dataset.q === "lang" && !q.querySelector("input:checked")) return hint("Pick at least one language.");
        next();
      }, "Continue");
    } else {
      const field = q.querySelector("input, textarea");
      made = inputBar(q, (input) => {
        if (!("optional" in q.dataset) && !input.value.trim()) { input.focus(); return hint("I need this one to get started."); }
        if (q.dataset.q === "website" && input.value.trim()) {
          if (noSite(input.value)) { field.value = ""; input.value = ""; }  // "no", "లేదు": skipped
          else if (!SITE.test(input.value.trim())) {
            input.focus();
            return hint("That doesn't look like a website address, like yourbusiness.in. Type it again, or press Skip.");
          }
        }
        next();
      });
    }
    composer.append(made.row);
    if ("optional" in q.dataset) {
      const skip = el("button", "hc-skip", "Skip this question");
      skip.type = "button";
      skip.addEventListener("click", () => { q.querySelector("input, textarea").value = ""; next(); });
      composer.append(skip);
    }
    if (docError) hint(docError);
    if (focus) ((made.input && !made.input.disabled) ? made.input : made.send).focus({ preventScroll: true });
  };

  const typingDots = () => {
    const dots = el("li", "hc-msg hc-them");
    const bubble = el("span", "hc-bubble hc-typing", "");
    bubble.append(el("i"), el("i"), el("i"));
    dots.append(bubble);
    return withFace(dots);
  };

  function render({ focus = false, typing = false, scroll = false } = {}) {
    thread.replaceChildren();
    // While a file is read: what was asked so far, the file, and dots.
    const readingAt = reading ? (order.includes(docAt) && order.indexOf(docAt) <= at ? order.indexOf(docAt) : at) : -1;
    order.forEach((i, n) => {
      if (n > at || (reading && n > readingAt)) return;
      if (n === at && typing) return;
      const q = qs[i];
      const text = doc && doc.missing.includes(keyOf(q)) && n > order.indexOf(docAt) ? (q.dataset.docAsk || q.dataset.ask) : q.dataset.ask;
      thread.append(them(text, n === at && !reading));
      if (isDoc(q)) {
        if (reading && n === readingAt) { thread.append(fileBubble(reading), typingDots()); return; }
        if (n < at) {
          if (doc) thread.append(fileBubble(doc.name), found());
          else thread.append(me("", n));
        }
        return;
      }
      if (n < at) thread.append(me(answerOf(q), n));
    });
    if (reading && !isDoc(qs[order[readingAt]] || {dataset: {}})) thread.append(fileBubble(reading), typingDots());
    if (reading) { compose(false); return; }
    if (typing) {
      thread.append(typingDots());
      composer.replaceChildren();
      thread.scrollTop = thread.scrollHeight;
      return;
    }
    if (at >= order.length) {
      thread.append(them("Thanks, that's everything I need! Press Draft and I'll write up how I'll answer, for you to check. "
                         + "Tap any of your answers to change it.", true));
    }
    compose(focus);
    thread.scrollTop = thread.scrollHeight;  // the newest message in view; the box stays at the card's foot
    if (scroll) foot.hidden ? composer.scrollIntoView({ block: "nearest", behavior: "smooth" })
                            : foot.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
  render();
}

// Home's Call backs: Done, Later (snooze or a picked time) and "Reschedule all" save in the
// background, then the panel is fetched again so its order and counts stay right. Without
// script they are plain forms that come back to Home.
(() => {
  const panelOf = () => document.querySelector("[data-callbacks]");
  if (!panelOf()) return;
  const toast = (text, undo) => {
    const t = panelOf().querySelector("[data-cb-toast]");
    if (!t) return;
    t.textContent = text;
    if (undo) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "cb-undo";
      b.textContent = "Undo";
      b.addEventListener("click", undo, { once: true });
      t.append(" ", b);
    }
    t.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { t.hidden = true; }, 7000);
  };
  const send = async (action, body) => {
    const r = await fetch(action, { method: "POST", body: new URLSearchParams(body), credentials: "same-origin",
                                    headers: { "X-Requested-With": "fetch" } });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) throw new Error(data.error || "That didn't save. Try again.");
    return data;
  };
  const refresh = async () => {
    const r = await fetch("/", { credentials: "same-origin" });
    const fresh = new DOMParser().parseFromString(await r.text(), "text/html").querySelector("[data-callbacks]");
    const old = panelOf();
    if (!fresh || !old) return;
    const staleOpen = old.querySelector(".cb-stale")?.open;
    old.replaceWith(fresh);
    const stale = fresh.querySelector(".cb-stale");
    if (stale && staleOpen) stale.open = true;
  };
  document.addEventListener("submit", async (e) => {
    const form = e.target.closest("[data-callbacks] form[data-cb-action]");
    if (!form) return;
    e.preventDefault();
    const kind = form.dataset.cbAction;
    const row = form.closest("[data-cb-row]");
    const name = row ? row.dataset.cbName : "";
    const body = new FormData(form, e.submitter);
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((b) => { b.disabled = true; });
    row?.classList.add("is-leaving");
    try {
      const data = await send(form.action, body);
      let message = "";
      let undo = null;
      if (kind === "done") {
        message = `${name} marked done.`;
        undo = async () => {
          const again = new FormData(form);
          again.set("done", "0");
          try {
            await send(form.action, again);
            await refresh();
            toast(`${name} is back on the list.`);
          } catch (err) { toast(err.message); }
        };
      } else if (kind === "moved") {
        message = `${name}'s call-back moved: ${data.when}.`;
      } else {
        message = `${data.moved} call-back${data.moved === 1 ? "" : "s"} moved to tomorrow, 10 am.`;
      }
      await refresh();
      toast(message, undo);
    } catch (err) {
      row?.classList.remove("is-leaving");
      buttons.forEach((b) => { b.disabled = false; });
      toast(err.message);
    }
  });
  // One Later menu open at a time: a click elsewhere or Escape closes it.
  document.addEventListener("click", (e) => {
    for (const d of document.querySelectorAll(".cb-later[open]")) if (!d.contains(e.target)) d.open = false;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    for (const d of document.querySelectorAll(".cb-later[open]")) {
      d.open = false;
      d.querySelector("summary").focus();
    }
  });
})();

// Leads (17 Dec 2026): a click anywhere on a row opens that lead in the panel (its links and
// boxes keep their own clicks); ticked rows show "N selected · Mark done"; the panel's tabs
// switch without a reload; its recording plays with the waveform filling; Escape closes Add lead.
(function () {
  for (const row of document.querySelectorAll("tr[data-row-href]")) {
    row.addEventListener("click", (e) => {
      if (e.target.closest("a, button, input, label, details, summary, form")) return;
      window.location.href = row.dataset.rowHref;
    });
  }

  const bulk = document.querySelector("form[data-bulk]");
  const checks = Array.from(document.querySelectorAll("input[data-check]"));
  const all = document.querySelector("input[data-check-all]");
  if (bulk && checks.length) {
    const ids = bulk.querySelector("[data-bulk-ids]");
    const count = bulk.querySelector("[data-bulk-n]");
    const sync = () => {
      const on = checks.filter((c) => c.checked);
      ids.value = on.map((c) => c.value).join(",");
      count.textContent = `${on.length} selected`;
      // On Leads one tick is the lead open beside the list (its own actions are there); the Calendar shows it at one.
      bulk.hidden = on.length < (Number(bulk.dataset.bulkMin) || 2);
      if (all) { all.checked = on.length === checks.length; all.indeterminate = on.length > 1 && on.length < checks.length; }
    };
    for (const c of checks) c.addEventListener("change", sync);
    if (all) all.addEventListener("change", () => { for (const c of checks) c.checked = all.checked; sync(); });
    bulk.querySelector("[data-bulk-clear]").addEventListener("click", () => { for (const c of checks) c.checked = false; sync(); });
    sync();
  }

  const tabs = document.querySelector("[data-tabs]");
  if (tabs) {
    const links = Array.from(tabs.querySelectorAll("a[role=tab]"));
    const show = (link) => {
      for (const other of links) {
        const on = other === link;
        other.setAttribute("aria-selected", on ? "true" : "false");
        const panel = document.getElementById(other.getAttribute("aria-controls"));
        if (panel) panel.hidden = !on;
      }
    };
    for (const link of links) link.addEventListener("click", (e) => { e.preventDefault(); show(link); });
    show(links[0]);
  }

})();

// The Leads page's pop-overs, the Calendar's and Outbound campaigns' ⋮, and the menu's workspace and ⋮ menus: one open at a time; a click
// outside or Escape closes them.
(function () {
  // .row-menu: Outbound campaigns' ⋮ (it stayed open on a click outside, 17 Dec 2026).
  const pops = Array.from(document.querySelectorAll(".lp-more, .lp-row-menu, .lp-resched, .ws-switch, .user-menu, .row-menu"));
  if (!pops.length) return;
  for (const pop of pops) {
    pop.addEventListener("toggle", () => { if (pop.open) for (const other of pops) if (other !== pop) other.removeAttribute("open"); });
  }
  document.addEventListener("click", (e) => { for (const pop of pops) if (pop.open && !pop.contains(e.target)) pop.removeAttribute("open"); });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    for (const pop of pops) if (pop.open) { pop.removeAttribute("open"); pop.querySelector("summary").focus(); }
  });
})();

// The Calendar's Needs your attention (17 Dec 2026): its tabs (Overdue, Due today, Upcoming) switch
// without a reload; ticks belong to the tab shown, so switching clears them.
(function () {
  const box = document.querySelector("[data-attn]");
  if (!box) return;
  const tabs = Array.from(box.querySelectorAll("[data-attn-tab]"));
  const when = box.querySelector("[data-attn-when]");
  const all = box.querySelector("input[data-check-all]");
  const show = (tab) => {
    for (const t of tabs) t.setAttribute("aria-selected", t === tab ? "true" : "false");
    for (const panel of box.querySelectorAll("[data-attn-panel]")) panel.hidden = panel.dataset.attnPanel !== tab.dataset.attnTab;
    if (when) when.textContent = tab.dataset.attnTab === "overdue" ? "Overdue by" : "Due";
    for (const c of box.querySelectorAll("input[data-check]:checked")) { c.checked = false; c.dispatchEvent(new Event("change")); }
  };
  for (const t of tabs) t.addEventListener("click", () => show(t));
  if (all) {
    // Tick every row of the tab shown only (the Leads handler ticks them all; this runs after it).
    all.addEventListener("change", () => {
      for (const c of box.querySelectorAll("[data-attn-panel][hidden] input[data-check]")) { c.checked = false; }
      const first = box.querySelector("[data-attn-panel]:not([hidden]) input[data-check]");
      if (first) first.dispatchEvent(new Event("change"));
    });
  }
})();

// Pop-up forms (.lp-modal): Add lead on Leads, Schedule callback on the Calendar. Opened by a
// [data-open-modal] link (a Calendar day's + sets the form's date from data-cb-date) or by the
// address (#add-lead: an error coming back, or a link from another page), which shows it through
// :target. Only a move to another fragment clears :target (history.replaceState alone left the
// card open after Cancel, 17 Dec 2026), so it is held open by the class and its # dropped at once.
// Cancel, the cross, the backdrop and Escape close it.
(function () {
  for (const modal of document.querySelectorAll(".lp-modal[id]")) {
    const hash = "#" + modal.id;
    const dropTarget = () => {
      if (!modal.matches(":target") && window.location.hash !== hash) return;
      window.location.replace("#");
      history.replaceState(null, "", window.location.pathname + window.location.search);
    };
    const open = (from) => {
      const date = modal.querySelector("input[name=callback_date]");
      const time = modal.querySelector("input[name=callback_time]");
      if (date && from && from.dataset.cbDate) {
        date.value = from.dataset.cbDate;
        // A later day starts at 10 am; today keeps the page's own start (the next hour once 10 am has gone).
        if (time) time.value = from.dataset.cbDate > date.min ? "10:00" : time.defaultValue;
      }
      modal.classList.add("is-open");
      const first = modal.querySelector("input[name=name]");
      if (first) first.focus();
    };
    const close = () => {
      dropTarget();
      if (modal.contains(document.activeElement)) document.activeElement.blur();
      modal.classList.remove("is-open");
    };
    if (window.location.hash === hash) { open(); dropTarget(); }
    for (const link of modal.querySelectorAll("[data-close-modal]")) link.addEventListener("click", (e) => { e.preventDefault(); close(); });
    for (const link of document.querySelectorAll(`[data-open-modal="${modal.id}"]`)) {
      link.addEventListener("click", (e) => { e.preventDefault(); open(link); });
    }
    window.addEventListener("hashchange", () => { if (window.location.hash === hash) { open(); dropTarget(); } });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && modal.classList.contains("is-open")) close(); });
  }
})();

// After a number moves to an employee (templates/employee.html): the notice bottom-right stays until
// its × is pressed (the owner's wish, 18 Dec 2026); a reload doesn't bring it back.
(() => {
  for (const toast of document.querySelectorAll("[data-move-toast]")) {
    const close = toast.querySelector("[data-move-toast-close]");
    if (close) close.addEventListener("click", () => { toast.hidden = true; });
    const url = new URL(window.location.href);
    if (url.searchParams.has("moved_from")) {
      url.searchParams.delete("moved_from");
      history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  }
})();

// The cart on Numbers & credits (templates/billing.html, 18 Dec 2026): the total follows the minutes
// and the number chosen, with no reload. Without this file the form still works (GET /billing).
(() => {
  const cart = document.querySelector("[data-cart]");
  if (!cart) return;
  const rate = Number(cart.dataset.rate);
  const least = Number(cart.dataset.least);  // rupees: the least credit one payment buys
  const most = Number(cart.dataset.most);    // rupees
  const $ = (id) => document.getElementById(id);
  const rupees = (paise) => {  // as voice_agent/pricing.py rupees(): Indian grouping, paise only when there are any
    const whole = Math.floor(paise / 100), part = paise % 100;
    return "₹" + whole.toLocaleString("en-IN") + (part ? "." + String(part).padStart(2, "0") : "");
  };
  const ownRadio = cart.querySelector("[data-own]");
  const ownInput = cart.querySelector('input[name="amount"]');
  const ownAbout = $("own-minutes");
  const numberField = cart.querySelector("[data-number-field]");
  let number = null;  // {e164, label, first, monthly}
  const chosenButton = cart.querySelector("[data-number][aria-pressed='true']");
  if (chosenButton) number = { ...chosenButton.dataset };

  // What the cart buys: {minutes} for a pack, or {amount} (whole rupees) typed in "Your amount"; null when
  // the amount is missing or out of range.
  function choice() {
    const on = cart.querySelector('input[name="minutes"]:checked');
    if (!on) return null;
    if (on === ownRadio) {
      const text = ownInput.value.trim();
      const n = Number(text);
      return /^[0-9]+$/.test(text) && n >= least && n <= most ? { amount: n } : null;
    }
    return { minutes: Number(on.value) };
  }
  const creditOf = (c) => (c ? (c.amount !== undefined ? c.amount * 100 : c.minutes * rate) : 0);
  const aboutMin = (paise) => Math.floor(paise / rate).toLocaleString("en-IN");

  function update() {
    const c = choice();
    const credit = creditOf(c);
    for (const label of cart.querySelectorAll(".pack")) {
      label.classList.toggle("is-on", label.querySelector('input[type="radio"]').checked);
    }
    if (ownAbout) {
      ownAbout.textContent = c && c.amount !== undefined ? `about ${aboutMin(credit)} min`
        : ownRadio.checked && ownInput.value.trim() ? `at least ₹${least.toLocaleString("en-IN")}` : "any amount";
    }
    $("sum-min").textContent = !c ? (ownRadio.checked ? `Amount (at least ₹${least.toLocaleString("en-IN")})` : "Minutes")
      : c.amount !== undefined ? `Call credit (about ${aboutMin(credit)} min)` : `${c.minutes.toLocaleString("en-IN")} minutes`;
    $("sum-min-price").textContent = c ? rupees(credit) : "—";
    const row = $("sum-number");
    row.hidden = !number;
    if ($("one-number")) $("one-number").hidden = !number;
    if (number) {
      $("sum-number-label").textContent = number.label;
      $("sum-number-monthly").textContent = rupees(Number(number.monthly));
      $("sum-number-price").textContent = rupees(Number(number.first));
    }
    numberField.value = number ? number.number : "";
    numberField.disabled = !number;
    for (const b of cart.querySelectorAll("button[data-number]")) {
      const on = number && b.dataset.number === number.number;
      b.textContent = on ? "In cart" : "Add to cart";
      b.classList.toggle("btn-primary", !on);
      b.classList.toggle("btn-quiet", on);
      b.setAttribute("aria-pressed", String(Boolean(on)));
      b.closest(".number-row").classList.toggle("is-chosen", Boolean(on));
    }
    const total = credit + (number ? Number(number.first) : 0);
    $("sum-total").textContent = c || number ? rupees(total) : "—";
    $("pay-total").textContent = c || number ? rupees(total) : "";
    const url = new URL(window.location.href);
    url.searchParams.delete("minutes");
    url.searchParams.delete("amount");
    if (c && c.amount !== undefined) url.searchParams.set("amount", String(c.amount));
    else if (c) url.searchParams.set("minutes", String(c.minutes));
    if (number) url.searchParams.set("number", number.number); else url.searchParams.delete("number");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  }

  cart.addEventListener("change", update);
  if (ownInput) {
    ownInput.addEventListener("input", () => { ownRadio.checked = true; update(); });
    ownInput.addEventListener("focus", () => { ownRadio.checked = true; update(); });
  }
  cart.addEventListener("click", (e) => {
    const add = e.target.closest("button[data-number]");
    const remove = e.target.closest("[data-remove-number]");
    if (add) {
      e.preventDefault();
      number = number && number.number === add.dataset.number ? null : { ...add.dataset };
      update();
    } else if (remove) {
      e.preventDefault();
      number = null;
      update();
    }
  });

  // Pay (dashboard/payments.py): the server prices the cart and makes a Razorpay order, Razorpay's checkout
  // (checkout.js, loaded by billing.html) takes the payment, and the server adds the credits once Razorpay's
  // signature checks out. The page only ever has the key id.
  const pay = $("pay");
  if (!pay || !pay.hasAttribute("data-pay")) return;
  const payError = $("pay-error");
  const say = (text) => { payError.textContent = text; payError.hidden = !text; };
  const ready = () => { pay.disabled = false; pay.removeAttribute("aria-busy"); };
  const post = async (url, fields) => {
    const r = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ csrf: pay.dataset.csrf, ...fields }),
    });
    let data = {};
    try { data = await r.json(); } catch { /* not JSON: a proxy's error page */ }
    if (!r.ok) throw new Error(data.error || "Something went wrong. Please try again.");
    return data;
  };
  pay.addEventListener("click", async () => {
    say("");
    const c = choice();
    if (!c) { say(`Pick minutes, or type an amount of at least ₹${least.toLocaleString("en-IN")} in whole rupees.`); return; }
    if (typeof window.Razorpay !== "function") {
      say("The payment window couldn’t load. Check your connection, reload the page and try again.");
      return;
    }
    pay.disabled = true;
    pay.setAttribute("aria-busy", "true");
    let order;
    try {
      order = await post("/billing/pay", { ...(c.amount !== undefined ? { amount: String(c.amount) } : { minutes: String(c.minutes) }),
                                           number: number ? number.number : "" });
    } catch (err) {
      say(err.message);
      ready();
      return;
    }
    let failed = "";
    const checkout = new window.Razorpay({
      key: order.key, order_id: order.order_id, amount: order.amount, currency: order.currency,
      name: "Callvilo", description: order.description,
      theme: { color: getComputedStyle(document.documentElement).getPropertyValue("--teal").trim() || "#4162F1" },
      handler: async (paid) => {
        say("");
        try {
          const done = await post("/billing/pay/verify", {
            razorpay_order_id: paid.razorpay_order_id || "",
            razorpay_payment_id: paid.razorpay_payment_id || "",
            razorpay_signature: paid.razorpay_signature || "",
          });
          window.location.assign(done.next);
        } catch (err) {
          say(err.message);
          ready();
        }
      },
      modal: { ondismiss: () => { say(failed || "Payment cancelled. Nothing was charged."); ready(); } },
    });
    // A failed try keeps the window open for another; what went wrong shows once it is closed.
    checkout.on("payment.failed", (resp) => {
      const why = resp && resp.error && resp.error.description;
      failed = `The payment didn’t go through${why ? `: ${why}` : ""}. Nothing was charged; you can try again.`;
    });
    checkout.open();
  });
})();

// Tabs inside one form (the hire review, 18 Dec 2026 designs): [data-tabs] buttons show one
// [data-tab-panel] at a time ([data-tab-with] parts go with their tab), and the form's [data-tab-field]
// says which, so saving comes back to it (web.py: #<tab>). A link to an id inside a panel opens that
// panel. Without script every panel shows, one under another.
(() => {
  for (const form of document.querySelectorAll("[data-tab-form]")) {
    const bar = form.querySelector("[data-tabs]");
    if (!bar) continue;
    const tabs = [...bar.querySelectorAll("[data-tab]")];
    const panels = [...form.querySelectorAll("[data-tab-panel]")];
    const withs = [...form.querySelectorAll("[data-tab-with]")];
    const field = form.querySelector("[data-tab-field]");
    const show = (key, focusTab) => {
      if (!tabs.some((t) => t.dataset.tab === key)) key = tabs[0].dataset.tab;
      for (const t of tabs) {
        const on = t.dataset.tab === key;
        t.setAttribute("aria-selected", String(on));
        t.tabIndex = on ? 0 : -1;
        if (on && focusTab) t.focus();
      }
      for (const p of panels) p.hidden = p.dataset.tabPanel !== key;
      for (const w of withs) w.hidden = w.dataset.tabWith !== key;
      if (field) field.value = key;
    };
    const panelOf = (id) => {
      const target = id && document.getElementById(id);
      const holder = target && (target.closest("[data-tab-panel]") || target.closest("[data-tab-with]"));
      return holder ? (holder.dataset.tabPanel || holder.dataset.tabWith) : "";
    };
    bar.hidden = false;
    show(panelOf(decodeURIComponent(location.hash.slice(1))) || tabs[0].dataset.tab);
    tabs.forEach((t, i) => {
      t.addEventListener("click", () => show(t.dataset.tab));
      t.addEventListener("keydown", (e) => {
        const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (!step) return;
        e.preventDefault();
        show(tabs[(i + step + tabs.length) % tabs.length].dataset.tab, true);
      });
    });
    for (const a of form.querySelectorAll("[data-open-tab]")) {
      a.addEventListener("click", (e) => { e.preventDefault(); show(a.dataset.openTab); document.getElementById(a.dataset.openTab)?.scrollIntoView({ block: "start", behavior: "smooth" }); });
    }
    for (const a of form.querySelectorAll("[data-focus]")) {
      a.addEventListener("click", (e) => {
        const target = document.getElementById(a.dataset.focus);
        if (!target) return;
        e.preventDefault();
        show(panelOf(a.dataset.focus));
        target.scrollIntoView({ block: "center", behavior: "smooth" });
        target.focus({ preventScroll: true });
      });
    }
    window.addEventListener("hashchange", () => { const key = panelOf(decodeURIComponent(location.hash.slice(1))); if (key) show(key); });
  }
  // A textarea that grows with what is in it (the review's facts).
  for (const box of document.querySelectorAll("textarea[data-grow]")) {
    const fit = () => { box.style.height = "auto"; box.style.height = `${box.scrollHeight + 2}px`; };
    box.addEventListener("input", fit);
    fit();
    new ResizeObserver(fit).observe(box);
  }
})();

// The live employee page's greeting player (templates/_employee_head.html): plays the clip callers
// hear first, with a moving time; pressed again, stops it.
(() => {
  const button = document.querySelector("[data-greeting]");
  if (!button) return;
  const label = button.querySelector("[data-greeting-label]");
  const row = button.closest("[data-greeting-row]");
  const clock = row?.querySelector("[data-greeting-time]");
  const mmss = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
  let audio = null;
  const show = (playing) => {
    button.setAttribute("aria-pressed", playing ? "true" : "false");
    row?.classList.toggle("is-playing", playing);
    if (label) label.textContent = playing ? "Stop" : "Play greeting";
  };
  const tick = () => {
    if (clock && audio) clock.textContent = Number.isFinite(audio.duration) ? `${mmss(audio.currentTime)} / ${mmss(audio.duration)}` : mmss(audio.currentTime);
  };
  button.addEventListener("click", () => {
    if (audio && !audio.paused) {
      audio.pause();
      audio.currentTime = 0;
      show(false);
      return;
    }
    audio = audio || new Audio(button.dataset.greeting);
    audio.ontimeupdate = tick;
    audio.onended = () => show(false);
    audio.onerror = () => { show(false); if (label) label.textContent = "Couldn't play it"; };
    audio.play().then(() => { show(true); tick(); }).catch(() => show(false));
  });
})();

// The employee page (19 Dec 2026 designs). Buttons that open a folded part ("Edit script", "Add
// field", "Edit" booking hours), choices that save as they are made, the voice's preview, and a link
// to a part inside a folded one opens it.
(() => {
  const open = (id) => {
    const part = document.getElementById(id);
    if (!(part instanceof HTMLDetailsElement)) return;
    part.open = true;
    part.scrollIntoView({ behavior: "smooth", block: "center" });
    part.querySelector("input:not([type=hidden]), textarea, select")?.focus({ preventScroll: true });
  };
  for (const button of document.querySelectorAll("[data-open-details]")) {
    button.addEventListener("click", () => open(button.dataset.openDetails));
  }
  for (const button of document.querySelectorAll("[data-confirm]")) {
    button.addEventListener("click", (event) => { if (!confirm(button.dataset.confirm)) event.preventDefault(); });
  }
  for (const input of document.querySelectorAll("[data-autosubmit]")) {
    input.addEventListener("change", () => input.form?.requestSubmit());
  }
  // The facts: a switch or an edited text saves without leaving the page (the first change of a draft
  // reloads once, so the "Changes aren't live yet" bar shows).
  for (const form of document.querySelectorAll("form[data-live-save]")) {
    form.addEventListener("change", async (event) => {
      const row = event.target.closest(".kn-fact");
      if (event.target.type === "checkbox") row?.classList.toggle("is-off", !event.target.checked);
      try {
        const body = new URLSearchParams(new FormData(form));
        const reply = await fetch(form.action, { method: "POST", body, credentials: "same-origin", redirect: "manual" });
        if (!(reply.ok || reply.type === "opaqueredirect")) throw new Error(String(reply.status));
        if (!document.querySelector(".ep-draft")) location.reload();
      } catch {
        form.requestSubmit();
      }
    });
  }
  // The facts' drag handles (or the arrow keys on one): the order is saved as it is dropped.
  for (const list of document.querySelectorAll("[data-fact-list]")) {
    // Ten facts a page: the others stay in the form (hidden), so a save still sends them all.
    const box = list.closest("[data-fact-box]");
    const count = box?.querySelector("[data-fact-count]");
    const pager = box?.querySelector("[data-fact-pager]");
    const perPage = Number(box?.dataset.perPage) || 10;
    const storeKey = "facts-page-" + location.pathname;
    const pagesOf = () => Math.max(1, Math.ceil(list.children.length / perPage));
    let page = Math.min(pagesOf(), Math.max(1, Number(sessionStorage.getItem(storeKey)) || 1));
    const show = (n, keep) => {
      page = Math.min(pagesOf(), Math.max(1, n));
      sessionStorage.setItem(storeKey, String(page));
      const total = list.children.length;
      Array.from(list.children).forEach((li, i) => { li.hidden = Math.floor(i / perPage) + 1 !== page; });
      if (!keep) list.scrollTop = 0;
      if (count) count.textContent = pagesOf() > 1
        ? `Showing ${(page - 1) * perPage + 1}–${Math.min(total, page * perPage)} of ${total} facts`
        : `${total} fact${total === 1 ? "" : "s"}`;
      if (!pager) return;
      pager.hidden = pagesOf() < 2;
      const arrow = (to, label, name, on) => on
        ? `<a href="#" data-to="${to}" aria-label="${label}"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${name}</svg></a>`
        : `<span class="is-off" aria-hidden="true"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${name}</svg></span>`;
      let html = arrow(page - 1, "Previous page", '<path d="m15 6-6 6 6 6"/>', page > 1);
      for (let n = 1; n <= pagesOf(); n++) {
        html += n === page ? `<span class="is-on" aria-current="page">${n}</span>` : `<a href="#" data-to="${n}" aria-label="Page ${n}">${n}</a>`;
      }
      pager.innerHTML = html + arrow(page + 1, "Next page", '<path d="m9 6 6 6-6 6"/>', page < pagesOf());
    };
    pager?.addEventListener("click", (event) => {
      const link = event.target.closest("a[data-to]");
      if (!link) return;
      event.preventDefault();
      show(Number(link.dataset.to));
    });
    if (box) show(page, true);
    const save = () => fetch(list.dataset.order, {
      method: "POST", credentials: "same-origin",
      body: new URLSearchParams({ csrf: list.dataset.csrf, order: Array.from(list.children, (li) => li.dataset.id).join(",") }),
    });
    let dragged = null;
    for (const item of list.children) {
      const grip = item.querySelector(".kn-grip");
      grip?.addEventListener("pointerdown", () => { item.draggable = true; });
      grip?.addEventListener("keydown", (event) => {
        const other = event.key === "ArrowUp" ? item.previousElementSibling : event.key === "ArrowDown" ? item.nextElementSibling : null;
        if (!other) return;
        event.preventDefault();
        if (event.key === "ArrowUp") list.insertBefore(item, other); else list.insertBefore(other, item);
        if (box) show(Math.floor(Array.from(list.children).indexOf(item) / perPage) + 1, true);
        grip.focus();
        save();
      });
      item.addEventListener("dragstart", (event) => {
        dragged = item;
        item.classList.add("is-dragging");
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", item.dataset.id);
      });
      item.addEventListener("dragend", () => {
        item.draggable = false;
        item.classList.remove("is-dragging");
        if (dragged) save();
        dragged = null;
      });
      item.addEventListener("dragover", (event) => {
        if (!dragged || dragged === item) return;
        event.preventDefault();
        const box = item.getBoundingClientRect();
        list.insertBefore(dragged, event.clientY > box.top + box.height / 2 ? item.nextSibling : item);
      });
    }
  }
  const select = document.querySelector("[data-voice-select]");
  const play = document.querySelector("[data-voice-play]");
  if (select && play) {
    const note = document.querySelector("[data-voice-note]");
    let audio = null;
    const sync = () => {
      const chosen = select.selectedOptions[0];
      play.disabled = !chosen?.dataset.src;
      play.title = play.disabled ? "Its preview isn't recorded yet" : "";
      if (note && chosen) note.textContent = [chosen.dataset.desc, chosen.dataset.price].filter(Boolean).join(" · ");
      if (audio) { audio.pause(); audio = null; play.classList.remove("playing"); }
    };
    select.addEventListener("change", sync);
    play.addEventListener("click", () => {
      if (audio) { audio.pause(); audio = null; play.classList.remove("playing"); return; }
      const src = select.selectedOptions[0]?.dataset.src;
      if (!src) return;
      audio = new Audio(src);
      play.classList.add("playing");
      audio.addEventListener("ended", () => { audio = null; play.classList.remove("playing"); });
      audio.play().catch(() => { audio = null; play.classList.remove("playing"); });
    });
    sync();
  }
  const inside = location.hash && document.getElementById(location.hash.slice(1));
  for (let part = inside?.parentElement; part; part = part.parentElement) {
    if (part instanceof HTMLDetailsElement) part.open = true;
  }
})();

// A campaign (19 Dec 2026 designs). The Upload step sends the list as soon as a file is chosen or
// dropped on it; the Script step shows one section at a time (all of them without script), and the
// long fields count their characters.
for (const form of document.querySelectorAll("form[data-upload-auto]")) {
  const input = form.querySelector('input[type="file"]');
  const zone = form.querySelector(".cw-drop-zone");
  input?.addEventListener("change", () => { if (input.files.length) form.requestSubmit(); });
  for (const type of ["dragenter", "dragover"]) zone?.addEventListener(type, () => zone.classList.add("is-over"));
  for (const type of ["dragleave", "drop"]) zone?.addEventListener(type, () => zone.classList.remove("is-over"));
}
(function () {
  const form = document.querySelector("[data-cw-sections]");
  if (!form) return;
  const links = Array.from(form.querySelectorAll("[data-cw-part]"));
  const panels = Array.from(form.querySelectorAll("[data-cw-panel]"));
  const show = (key) => {
    for (const p of panels) p.hidden = p.dataset.cwPanel !== key;
    for (const a of links) {
      a.classList.toggle("is-on", a.dataset.cwPart === key);
      if (a.dataset.cwPart === key) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current");
    }
  };
  for (const a of links) a.addEventListener("click", (e) => { e.preventDefault(); show(a.dataset.cwPart); });
  // A refused save shows the first section with a field the browser won't accept.
  form.addEventListener("invalid", (e) => {
    const panel = e.target.closest("[data-cw-panel]");
    if (panel && panel.hidden) show(panel.dataset.cwPanel);
  }, true);
  const wanted = location.hash.replace("#part-", "");
  show(panels.some((p) => p.dataset.cwPanel === wanted) ? wanted : links[0]?.dataset.cwPart);
  form.classList.add("is-tabbed");
})();
for (const field of document.querySelectorAll("textarea[data-count]")) {
  const out = document.querySelector(`[data-count-for="${field.id}"]`);
  const max = field.getAttribute("maxlength");
  const update = () => { if (out) out.textContent = `${field.value.length} / ${max}`; };
  field.addEventListener("input", update);
  update();
}

// A new campaign's purpose tiles (21 Dec 2026): the line under them says what the chosen one does.
for (const group of document.querySelectorAll(".cw-kind-pick")) {
  const line = group.querySelector("[data-kind-desc]");
  group.addEventListener("change", (event) => {
    const input = event.target.closest('input[name="kind"]');
    if (!input || !line) return;
    const strong = document.createElement("strong");
    strong.textContent = `${input.dataset.label}.`;
    line.replaceChildren(strong, ` ${input.dataset.desc}`);
    if (input.dataset.promo === "1") {
      const note = document.createElement("em");
      note.textContent = "Needs a 140-series number.";
      line.append(" ", note);
    }
  });
}

// The Setup form's "quick checks" tick as each answer is chosen.
for (const form of document.querySelectorAll("form#cw-setup")) {
  const ticks = form.querySelectorAll(".cw-checks li");
  const sync = () => {
    const chosen = [
      !!form.querySelector('input[name="kind"]:checked'),
      !!form.elements.employee_id?.value,
      !!form.elements.list_source?.value,
    ];
    ticks.forEach((li, i) => li.classList.toggle("is-done", chosen[i]));
  };
  form.addEventListener("change", sync);
  sync();
}

// "Insert variable" in a campaign's script (21 Dec 2026): a list of the words the agent really fills in
// (dashboard/campaign_scripts.py VARIABLES). A choice goes in at the cursor of the text it belongs to,
// the text around it untouched; arrow keys move through the list, Escape closes it and gives the
// focus back to the button; it stays out of a text that would then be too long.
for (const menu of document.querySelectorAll("details[data-insert-variable]")) {
  const area = document.getElementById(`script-${menu.dataset.insertVariable}`);
  const items = Array.from(menu.querySelectorAll(".cw-var-item"));
  const summary = menu.querySelector("summary");
  if (!area || !items.length) continue;
  let note = null;
  const say = (text) => {
    note?.remove();
    note = document.createElement("p");
    note.className = "cw-var-note";
    note.setAttribute("role", "status");
    note.textContent = text;
    menu.after(note);
    setTimeout(() => note?.remove(), 4000);
  };
  const close = (back) => { menu.open = false; if (back) summary.focus(); };
  // What was selected in the text when it lost the focus (clicking the button takes it away).
  let from = area.value.length, to = area.value.length;
  const remember = () => { from = area.selectionStart ?? from; to = area.selectionEnd ?? to; };
  for (const event of ["keyup", "mouseup", "select", "blur", "input"]) area.addEventListener(event, remember);
  summary.addEventListener("mousedown", remember);
  for (const item of items) {
    item.addEventListener("click", () => {
      const word = item.dataset.var;
      const room = area.maxLength > 0 ? area.maxLength - (area.value.length - (to - from)) : Infinity;
      if (word.length > room) {
        say("There isn't room for that in this text.");
        return;
      }
      area.focus();
      area.setRangeText(word, from, to, "end");
      from = to = area.selectionStart;
      area.dispatchEvent(new Event("input", { bubbles: true }));  // the character count
      close(false);
      area.focus();
    });
  }
  menu.addEventListener("toggle", () => { if (menu.open) items[0].focus({ preventScroll: true }); });
  menu.addEventListener("keydown", (event) => {
    const at = items.indexOf(document.activeElement);
    if (event.key === "Escape") { event.preventDefault(); close(true); }
    else if (event.key === "ArrowDown") { event.preventDefault(); items[(at + 1) % items.length].focus(); }
    else if (event.key === "ArrowUp") { event.preventDefault(); items[(at - 1 + items.length) % items.length].focus(); }
    else if (event.key === "Home") { event.preventDefault(); items[0].focus(); }
    else if (event.key === "End") { event.preventDefault(); items[items.length - 1].focus(); }
  });
  document.addEventListener("click", (event) => { if (menu.open && !menu.contains(event.target)) close(false); });
}

// One WhatsApp chat: open with the newest message in view (the messages scroll in their own box).
(() => {
  const thread = document.querySelector(".wa-fit .wa-thread");
  if (thread) thread.scrollTop = thread.scrollHeight;
})();

// The menu's red rent countdown (app.html, dashboard/auto_release.py): ticks every second down to its
// deadline. Without script it shows the deadline's time instead.
(() => {
  const box = document.querySelector("[data-release-timer]");
  if (box) {  // its panel closes on a click outside it, or Escape
    document.addEventListener("click", (event) => { if (box.open && !box.contains(event.target)) box.open = false; });
    document.addEventListener("keydown", (event) => { if (event.key === "Escape" && box.open) box.open = false; });
  }
  const clock = document.querySelector("[data-release-timer] .rt-clock[data-deadline]");
  if (!clock) return;
  const deadline = Date.parse(clock.dataset.deadline);
  if (Number.isNaN(deadline)) return;
  const two = (n) => String(n).padStart(2, "0");
  const tick = () => {
    const left = Math.max(0, Math.floor((deadline - Date.now()) / 1000));
    if (left === 0) { clock.textContent = clock.dataset.done || "Time is up"; return false; }
    const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), s = left % 60;
    clock.textContent = `${two(h)}:${two(m)}:${two(s)}`;
    clock.setAttribute("aria-label", `${h} hours ${m} minutes left`);
    return true;
  };
  if (tick()) {
    const timer = setInterval(() => { if (!tick()) clearInterval(timer); }, 1000);
  }
})();

// Receipts (billing.html's Credit history, receipt.html): a Receipt link opens the receipt in a window over the
// page (GET with X-Part: receipt); without script it opens the receipt's own page. "Print or save as PDF" prints
// the receipt alone (app.css @media print, body.print-receipt).
(() => {
  for (const button of document.querySelectorAll("[data-print]")) {
    button.addEventListener("click", () => {
      document.body.classList.add("print-receipt");
      window.print();
    });
  }
  window.addEventListener("afterprint", () => document.body.classList.remove("print-receipt"));
  const dialog = document.getElementById("receipt-dialog");
  const body = document.getElementById("receipt-body");
  if (!dialog || !body || typeof dialog.showModal !== "function") return;
  document.body.appendChild(dialog);  // straight under body, so printing can hide the rest of the page
  dialog.querySelector("[data-receipt-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (e) => { if (e.target === dialog) dialog.close(); });  // the dimmed edge
  let opener = null;
  dialog.addEventListener("close", () => { body.replaceChildren(); if (opener) opener.focus(); });
  document.addEventListener("click", async (e) => {
    const link = e.target.closest("a[data-receipt]");
    if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    opener = link;
    try {
      const r = await fetch(link.href, { credentials: "same-origin", headers: { "X-Part": "receipt" } });
      if (!r.ok) throw new Error(String(r.status));
      // The dashboard's own rendered receipt (same origin, escaped by its templates).
      body.innerHTML = await r.text();
    } catch {
      window.location.href = link.href;  // the receipt's own page says what went wrong
      return;
    }
    dialog.showModal();
    dialog.querySelector("[data-print]").focus();
  });
})();

// Pipeline Live calling (29 Dec 2026): the call timer ticks every second; while the run is running or paused the
// body is fetched again every 5 seconds (X-Part: live), and the page reloads when the run's state changes, so its
// Pause / Resume / Stop buttons are right
(() => {
  const box = document.querySelector("[data-live]");
  if (!box) return;
  const tick = () => {
    for (const el of box.querySelectorAll("[data-since]")) {
      const s = Math.max(0, Math.floor((Date.now() - Date.parse(el.dataset.since)) / 1000));
      el.textContent = `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
    }
  };
  tick();
  setInterval(tick, 1000);
  if (box.dataset.liveOn !== "1") return;
  setInterval(async () => {
    if (document.hidden) return;
    try {
      const r = await fetch(box.dataset.live, { credentials: "same-origin", headers: { "X-Part": "live" } });
      if (!r.ok) return;
      const html = await r.text();
      const part = new DOMParser().parseFromString(html, "text/html").querySelector(".plx-live-body");
      if (!part) return;
      if (part.dataset.state !== box.dataset.state) { window.location.reload(); return; }
      box.replaceChildren(document.adoptNode(part));
      tick();
    } catch (err) { /* offline for a moment: the next turn tries again */ }
  }, 5000);
})();

// The report's day strip scrolls sideways on a phone: start at its end, the latest days.
for (const strip of document.querySelectorAll(".plx-report-days")) strip.scrollLeft = strip.scrollWidth;

// Task history: while a filter or "Older" is loading, the list dims and says so (no script: the page just loads).
for (const scope of document.querySelectorAll("[data-loading-scope]")) {
  const loading = scope.querySelector(".tk-loading");
  const start = () => { scope.classList.add("is-loading"); scope.setAttribute("aria-busy", "true"); if (loading) loading.hidden = false; };
  for (const form of scope.querySelectorAll("form[data-loading-form]")) form.addEventListener("submit", start);
  for (const link of scope.querySelectorAll("a[data-loads]")) link.addEventListener("click", start);
}
