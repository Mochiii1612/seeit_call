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

// An employee's tabs on a phone scroll sideways: bring the open one into view.
for (const tab of document.querySelectorAll('.tabs a[aria-current="page"]')) {
  const bar = tab.parentElement;
  bar.scrollLeft = tab.offsetLeft - (bar.clientWidth - tab.offsetWidth) / 2;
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

// A call's recording on the Conversation page: the turn being heard is lit (and kept in view),
// a click on a turn plays the call from there, and the ⋮ menu sets how fast it plays.
const player = document.getElementById("call-player");
const transcript = player && document.querySelector('.transcript[data-follows="call-player"]');
if (player && transcript) {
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
    if (!player.paused) {
      const box = lit.getBoundingClientRect();
      const top = document.querySelector(".player-box")?.getBoundingClientRect().bottom ?? 0;
      if (box.top < top || box.bottom > window.innerHeight) lit.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  };
  for (const event of ["timeupdate", "seeked", "play"]) player.addEventListener(event, light);
  for (const t of turns) {
    t.li.querySelector(".turn-text")?.addEventListener("click", () => {
      player.currentTime = t.start;
      player.play();
    });
  }
  // The ⋮ menu beside the player closes on a click outside it, on Escape, and once used.
  const menu = document.querySelector(".player-menu");
  if (menu) {
    document.addEventListener("click", (e) => { if (!menu.contains(e.target)) menu.removeAttribute("open"); });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && menu.open) { menu.removeAttribute("open"); menu.querySelector("summary").focus(); }
    });
    menu.querySelector(".menu-item")?.addEventListener("click", () => menu.removeAttribute("open"));
  }
  const speeds = document.querySelector(".speeds");
  if (speeds) {
    speeds.hidden = false;
    const buttons = Array.from(speeds.querySelectorAll("button[data-rate]"));
    for (const button of buttons) {
      button.addEventListener("click", () => {
        player.playbackRate = parseFloat(button.dataset.rate);
        for (const b of buttons) {
          b.classList.toggle("speed-on", b === button);
          b.setAttribute("aria-pressed", b === button ? "true" : "false");
        }
        menu?.removeAttribute("open");
      });
    }
    // The browser's own menu can change the speed too: keep the buttons in step.
    player.addEventListener("ratechange", () => {
      for (const b of buttons) {
        const on = parseFloat(b.dataset.rate) === player.playbackRate;
        b.classList.toggle("speed-on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      }
    });
  }
}

// A call's page: its list scrolls to the open call (only the list, not the page).
const openItem = document.querySelector(".call-items .is-open");
if (openItem) {
  const list = openItem.closest(".call-items");
  list.scrollTop = openItem.offsetTop - list.offsetTop - list.clientHeight / 3;
}

// The sidebar folded to icons (wide screens): remembered in a cookie, so the next page comes
// folded too (the server reads it; no jump while the page loads).
// Folded is the default. Pointing at the fold button slides the full menu out over the page (it
// folds again when the pointer leaves the menu); clicking it pins the menu open. Going to a page
// from the menu folds it, so the page gets the room.
const railCookie = (rail) => { document.cookie = `cv_rail=${rail ? "1" : "0"}; path=/; max-age=31536000; SameSite=Lax`; };
for (const button of document.querySelectorAll("[data-rail-toggle]")) {
  const shell = button.closest(".shell");
  const sidebar = button.closest(".sidebar");
  const label = (rail) => {
    button.setAttribute("aria-pressed", String(rail));
    button.title = rail ? "Show the menu" : "Fold the menu to icons";
  };
  let leave;
  button.addEventListener("mouseenter", () => {
    clearTimeout(leave);
    if (shell.classList.contains("is-rail")) {
      shell.classList.remove("is-rail");
      shell.classList.add("is-peek");
    }
  });
  sidebar.addEventListener("mouseenter", () => clearTimeout(leave));
  sidebar.addEventListener("mouseleave", () => {
    if (!shell.classList.contains("is-peek")) return;
    leave = setTimeout(() => { shell.classList.remove("is-peek"); shell.classList.add("is-rail"); }, 250);
  });
  button.addEventListener("click", () => {
    if (shell.classList.contains("is-peek")) {  // pin it open
      shell.classList.remove("is-peek");
      label(false); railCookie(false);
      return;
    }
    const rail = shell.classList.toggle("is-rail");
    label(rail); railCookie(rail);
  });
  for (const link of sidebar.querySelectorAll(".nav a")) {
    link.addEventListener("click", () => railCookie(true));
  }
}

// List filters: a menu applies as soon as it changes (the Apply button is for no script).
for (const form of document.querySelectorAll("form[data-autosubmit]")) {
  for (const control of form.querySelectorAll("select, input[type=checkbox]")) {
    control.addEventListener("change", () => form.requestSubmit());
  }
}

// An employee card's ⋮ menu: one open at a time; closes on a click outside it or on Escape.
const cardMenus = Array.from(document.querySelectorAll(".card-menu"));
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
