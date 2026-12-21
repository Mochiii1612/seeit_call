// A browser test call (TEST_CALLS; dashboard/test_calls.py, the agent's /test-call/ws): the
// microphone to the agent as 16 kHz PCM, its replies played as they come, the transcript as it
// goes. The messages are voice_agent/telephony.py BrowserTelephony's.
(() => {
  const card = document.querySelector("[data-test-call]");
  if (!card) return;
  const startButton = card.querySelector("[data-test-call-start]");
  const endButton = card.querySelector("[data-test-call-end]");
  const status = card.querySelector("[data-test-call-status]");
  const timer = card.querySelector("[data-test-call-timer]");
  const turnsList = card.querySelector("[data-test-call-turns]");
  if (!startButton) return;
  const name = card.dataset.name || "The employee";
  const RATE = 16000;
  // The hiring page's test call (18 Dec 2026 designs, data-live-ui): the timer counts up, mute and
  // speaker buttons, the transcript with each line's time, and its checklist ticked as the call goes.
  const live = "liveUi" in card.dataset;
  const muteButton = card.querySelector("[data-test-call-mute]");
  const speakerButton = card.querySelector("[data-test-call-speaker]");
  const liveBadge = card.querySelector("[data-live]");
  const going = card.querySelector("[data-in-progress]");
  const faceTemplate = card.querySelector("template[data-tc-face]");
  const checks = document.querySelector("[data-tc-checks]");
  const doneButton = document.querySelector("[data-test-call-done]");
  const againButton = document.querySelector("[data-test-call-again]");
  const spokeTime = document.querySelector("[data-spoke-time]");
  const SPOKE_S = 15;
  // The campaign practice page's "Call summary" (data-tc-summary): what the call just made came to,
  // from the call itself (its length, how often each side spoke), then the saved call's own link and
  // what it noted. Pages without it (the hiring page) are untouched.
  const summary = document.querySelector("[data-tc-summary]");
  const sum = (key) => summary?.querySelector(`[data-sum="${key}"]`);
  const times = (n) => `${n} time${n === 1 ? "" : "s"}`;
  const summarise = (patch) => {
    if (!summary) return;
    summary.querySelector("[data-sum-empty]").hidden = true;
    summary.querySelector("[data-sum-body]").hidden = false;
    const state = summary.querySelector("[data-sum-state]");
    if ("state" in patch) { state.textContent = patch.state; state.classList.toggle("is-warn", !!patch.warn); }
    for (const key of ["length", "limit", "you", "it"]) if (key in patch && sum(key)) sum(key).textContent = patch[key];
    if (patch.reset) {
      summary.querySelector("[data-sum-link]").hidden = true;
      summary.querySelector("[data-sum-noted]").hidden = true;
    }
  };
  const tick = (key, on = true) => checks?.querySelector(`[data-check="${key}"]`)?.classList.toggle("is-done", on);

  function say(text) {
    status.textContent = text;
  }

  if (!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.AudioWorkletNode && window.WebSocket)) {
    say("This browser can't make test calls. Try a recent Chrome, Edge, Firefox or Safari.");
    return;
  }
  say("");
  startButton.disabled = false;

  function toBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let text = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(text);
  }

  function fromBase64(text) {
    const raw = atob(text);
    const samples = new Float32Array(raw.length >> 1);
    for (let i = 0; i < samples.length; i += 1) {
      let v = raw.charCodeAt(2 * i) | (raw.charCodeAt(2 * i + 1) << 8);
      if (v >= 0x8000) v -= 0x10000;
      samples[i] = v / 32768;
    }
    return samples;
  }

  const seen = new Map(); // "n:who" -> when it first showed, in seconds from the call's start
  let began = 0;
  let callerSpoke = false;
  let agentSpoke = false;
  const elapsed = () => (began ? (performance.now() - began) / 1000 : 0);
  const mmss = (seconds) => {
    const s = Math.max(0, Math.round(seconds));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  };

  function showLiveTurns(turns) {
    turnsList.replaceChildren();
    turns.forEach((turn, n) => {
      for (const [who, text, mine] of [["You", turn.caller, true], [name, turn.agent, false]]) {
        if (!text) continue;
        const key = `${n}:${mine ? "you" : "it"}`;
        if (!seen.has(key)) seen.set(key, elapsed());
        const item = document.createElement("li");
        item.className = mine ? "tc-turn is-you" : "tc-turn is-it";
        const face = document.createElement("span");
        face.className = "tc-turn-av";
        if (mine) face.textContent = "You".slice(0, 1);
        else if (faceTemplate) face.append(faceTemplate.content.cloneNode(true));
        const body = document.createElement("div");
        body.className = "tc-turn-body";
        const head = document.createElement("span");
        head.className = "tc-turn-head";
        const who_ = document.createElement("strong");
        who_.textContent = mine ? "You" : name;
        const at = document.createElement("time");
        at.textContent = mmss(seen.get(key));
        head.append(who_, at);
        const bubble = document.createElement("p");
        bubble.className = "tc-turn-text";
        bubble.textContent = text;
        body.append(head, bubble);
        item.append(face, body);
        turnsList.append(item);
        if (mine) callerSpoke = true;
        else agentSpoke = true;
      }
    });
    if (agentSpoke) tick("answered");
    turnsList.scrollTop = turnsList.scrollHeight;
  }

  function showTurns(turns) {
    if (live) return showLiveTurns(turns);
    turnsList.replaceChildren();
    for (const turn of turns) {
      for (const [who, text, kind] of [["You", turn.caller, "turn-you"], [name, turn.agent, "turn-agent"]]) {
        if (!text) continue;
        const item = document.createElement("li");
        item.className = kind;
        const label = document.createElement("span");
        label.className = "turn-who";
        label.textContent = who;
        item.append(label, " ", text);
        turnsList.append(item);
      }
    }
    turnsList.hidden = turns.length === 0;
  }

  function clock(seconds) {
    const s = Math.max(0, Math.round(seconds));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }

  class Call {
    constructor(context, mic, started) {
      this.context = context;
      this.mic = mic;
      this.started = started;
      this.next = 0; // when the queued audio ends, on the context's clock
      this.sources = new Set();
      this.marks = new Map(); // timeout -> marker name
      this.ending = false;
      this.closed = false;
      this.out = context.createGain(); // the speaker button turns this down to nothing
      this.out.connect(context.destination);
    }

    send(message) {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(message));
    }

    async open() {
      await this.context.audioWorklet.addModule(card.dataset.worklet);
      const source = this.context.createMediaStreamSource(this.mic);
      this.node = new AudioWorkletNode(this.context, "pcm16k");
      const silent = this.context.createGain();
      silent.gain.value = 0;
      source.connect(this.node).connect(silent).connect(this.context.destination);
      this.node.port.onmessage = (event) => this.send({ event: "media", pcm: toBase64(event.data) });

      const socket = this.started.socket || "/test-call/ws";
      const base = socket.startsWith("/")
        ? `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}${socket}` : socket;
      this.ws = new WebSocket(`${base}?t=${encodeURIComponent(this.started.token)}`);
      this.ws.onopen = () => {
        this.send({ event: "start" });
        say(`Connected. ${name} is answering…`);
        this.tick();
        if (live) {
          tick("started");
          if (liveBadge) liveBadge.hidden = false;
          if (going) going.hidden = false;
          for (const b of [muteButton, speakerButton]) if (b) b.disabled = false;
        }
      };
      this.ws.onmessage = (event) => this.receive(event.data);
      this.ws.onclose = () => this.finish();
      this.ws.onerror = () => say("The test call couldn't connect. Try again in a minute.");
    }

    tick() {
      began = performance.now();
      timer.hidden = false;
      timer.classList.remove("is-idle");
      const update = () => {
        const gone = (performance.now() - began) / 1000;
        if (live) {
          timer.textContent = mmss(gone);
          if (callerSpoke && gone >= SPOKE_S) tick("spoke");
          if (spokeTime) spokeTime.textContent = `${Math.round(gone)}s${callerSpoke && gone >= SPOKE_S ? " ✓" : ""}`;
          return;
        }
        const left = this.started.seconds - gone;
        timer.textContent = `${clock(left)} left`;
      };
      update();
      this.timerId = setInterval(update, 1000);
    }

    receive(data) {
      let message;
      try {
        message = JSON.parse(data);
      } catch {
        return;
      }
      if (message.event === "play" && typeof message.pcm === "string") this.play(fromBase64(message.pcm));
      else if (message.event === "mark") this.mark(String(message.name || ""));
      else if (message.event === "clear") this.clear();
      else if (message.event === "turns" && Array.isArray(message.turns)) showTurns(message.turns);
      else if (message.event === "hangup") this.hangUp();
    }

    play(samples) {
      if (!samples.length) return;
      const buffer = this.context.createBuffer(1, samples.length, RATE);
      buffer.copyToChannel(samples, 0);
      const source = this.context.createBufferSource();
      source.buffer = buffer;
      source.connect(this.out);
      const at = Math.max(this.context.currentTime + 0.03, this.next);
      source.start(at);
      this.next = at + buffer.duration;
      this.sources.add(source);
      source.onended = () => this.sources.delete(source);
    }

    untilPlayed() {
      return Math.max(0, this.next - this.context.currentTime) * 1000;
    }

    mark(marker) {
      const id = setTimeout(() => {
        this.marks.delete(id);
        this.send({ event: "played", name: marker });
      }, this.untilPlayed());
      this.marks.set(id, marker);
    }

    clear() {
      for (const source of this.sources) {
        try {
          source.stop();
        } catch {
          // already stopped
        }
      }
      this.sources.clear();
      this.next = 0;
      for (const [id, marker] of this.marks) {
        clearTimeout(id);
        this.send({ event: "played", name: marker });
      }
      this.marks.clear();
      this.send({ event: "cleared" });
    }

    hangUp() {
      // The goodbye plays to its end, then the call closes.
      this.ending = true;
      setTimeout(() => this.end(false), this.untilPlayed() + 300);
    }

    end(byOwner) {
      if (byOwner) this.send({ event: "stop" });
      if (this.ws && this.ws.readyState <= WebSocket.OPEN) this.ws.close();
      else this.finish();
    }

    finish() {
      if (this.closed) return;
      this.closed = true;
      clearInterval(this.timerId);
      for (const id of this.marks.keys()) clearTimeout(id);
      for (const track of this.mic.getTracks()) track.stop();
      if (this.node) this.node.port.onmessage = null;
      setTimeout(() => this.context.close(), this.untilPlayed() + 100);
      const gone = elapsed();
      if (live && summary) { timer.classList.add("is-idle"); if (began) timer.textContent = mmss(gone); } else timer.hidden = true;
      endButton.hidden = true;
      startButton.hidden = false;
      startButton.disabled = false;
      if (live) {
        startButton.querySelector("span:last-child").textContent = "Call again";
        tick("ended");
        if (liveBadge) liveBadge.hidden = true;
        if (going) going.hidden = true;
        for (const b of [muteButton, speakerButton]) if (b) { b.disabled = true; b.setAttribute("aria-pressed", "false"); }
        const passed = callerSpoke && agentSpoke && gone >= SPOKE_S;
        if (passed && doneButton) doneButton.disabled = false;
        say(passed ? "Call ended. That counts as your test call." : `Call ended. Talk for at least ${SPOKE_S} seconds for it to count.`);
        if (summary) {
          if (!began) {
            summarise({ state: "The call didn't connect. Try again.", warn: true, length: "—", limit: "—", you: "—", it: "—" });
          } else {
            const keys = Array.from(seen.keys());
            const max = Number(summary.dataset.maxSeconds) || 0;
            summarise({
              state: passed ? "Call completed" : `A short call: talk for at least ${SPOKE_S} seconds for it to count`, warn: !passed,
              length: mmss(gone), limit: `${max && gone > max ? "Over" : "Within"} ${summary.dataset.maxMinutes} min`,
              you: times(keys.filter((k) => k.endsWith(":you")).length), it: times(keys.filter((k) => k.endsWith(":it")).length),
            });
            this.showSummary(0);
          }
        }
        call = null;
        return;
      }
      startButton.textContent = "Start another test call";
      say("Call ended.");
      call = null;
      this.showSaved(0);
    }

    // The summary's link to the saved call, and what the call noted, once the agent has written its end.
    async showSummary(attempt) {
      await new Promise((resolve) => setTimeout(resolve, 1500 * (attempt + 1)));
      try {
        const url = `${summary.dataset.result}${this.started.id}`;
        const response = await fetch(`${url}?part=1`, { credentials: "same-origin" });
        if (!response.ok) return;
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const result = page.querySelector("[data-test-call-result]");
        if (!result) return;
        if (result.dataset.ended !== "1" && attempt < 2) {
          this.showSummary(attempt + 1);
          return;
        }
        const link = summary.querySelector("[data-sum-link]");
        link.href = url;
        link.hidden = false;
        const rows = Array.from(result.querySelectorAll(".test-call-noted > div"));
        const noted = summary.querySelector("[data-sum-noted]");
        summary.querySelector(".tc-sum-noted").replaceChildren(...rows.map((row) => row.cloneNode(true)));
        noted.hidden = rows.length === 0;
      } catch {
        // the summary stays as the call left it
      }
    }

    // The transcript as saved (once the agent has written the call's end), in place of the live one.
    async showSaved(attempt) {
      await new Promise((resolve) => setTimeout(resolve, 1500 * (attempt + 1)));
      try {
        const response = await fetch(`${card.dataset.result}${this.started.id}?part=1`, { credentials: "same-origin" });
        if (!response.ok) return;
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const result = page.querySelector("[data-test-call-result]");
        if (!result) return;
        if (result.dataset.ended !== "1" && attempt < 2) {
          this.showSaved(attempt + 1);
          return;
        }
        const old = card.querySelector("[data-test-call-result]");
        if (old) old.replaceWith(result);
        else turnsList.after(result);
        turnsList.hidden = true;
        say("Call ended. Here's what was said.");
      } catch {
        // the live transcript stays
      }
    }
  }

  // The review page: what is on the screen is saved first (its form's own "save"), so the call is
  // of that. A new fact typed in is added once, then its box is emptied.
  async function saveForm() {
    const form = card.dataset.saveForm && document.getElementById(card.dataset.saveForm);
    if (!form) return;
    say("Saving your changes…");
    const fields = new URLSearchParams(new FormData(form));
    fields.set("action", "save");
    // getAttribute: form.action would be its <button name="action">, not its address.
    const response = await fetch(form.getAttribute("action"), {
      method: "POST", credentials: "same-origin", redirect: "manual",
      headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: fields,
    });
    if (!(response.type === "opaqueredirect" || response.ok)) {
      throw new Error("Your changes couldn't be saved. Save the page, then start the test call.");
    }
    const added = form.querySelector('[name="new_fact"]');
    if (added) added.value = "";
    say("Starting…");
  }

  let call = null;

  startButton.addEventListener("click", async () => {
    if (call) return;
    startButton.disabled = true;
    say("Starting…");
    const old = card.querySelector("[data-test-call-result]");
    if (old) old.remove();
    seen.clear();
    callerSpoke = false;
    agentSpoke = false;
    began = 0;
    if (live) for (const key of ["started", "spoke", "answered", "ended"]) tick(key, false);
    if (spokeTime) spokeTime.textContent = "";
    showTurns([]);
    // Made inside the click, so the browser lets it play.
    const context = new AudioContext();
    let mic;
    try {
      mic = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch {
      context.close();
      say("Allow the microphone for this page, then start the test call again.");
      startButton.disabled = false;
      return;
    }
    let started;
    try {
      await saveForm();
      const response = await fetch(card.dataset.start, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ csrf: card.dataset.csrf }),
      });
      started = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(started.error || "The test call couldn't be started. Try again in a minute.");
    } catch (error) {
      for (const track of mic.getTracks()) track.stop();
      context.close();
      say(error.message || "The test call couldn't be started. Try again in a minute.");
      startButton.disabled = false;
      return;
    }
    say("Connecting…");
    if (summary) {
      timer.textContent = "00:00";
      timer.classList.add("is-idle");
      summarise({ state: "Call in progress…", warn: false, length: "—", limit: "—", you: "—", it: "—", reset: true });
    }
    call = new Call(context, mic, started);
    startButton.hidden = true;
    endButton.hidden = false;
    try {
      await call.open();
    } catch {
      say("The test call couldn't be started in this browser.");
      call.finish();
    }
  });

  endButton.addEventListener("click", () => {
    if (call) call.end(true);
  });

  muteButton?.addEventListener("click", () => {
    if (!call) return;
    const muted = muteButton.getAttribute("aria-pressed") !== "true";
    for (const track of call.mic.getAudioTracks()) track.enabled = !muted;
    muteButton.setAttribute("aria-pressed", String(muted));
    muteButton.querySelector("[data-label]").textContent = muted ? "Unmute" : "Mute";
  });

  speakerButton?.addEventListener("click", () => {
    if (!call) return;
    const off = speakerButton.getAttribute("aria-pressed") !== "true";
    call.out.gain.value = off ? 0 : 1;
    speakerButton.setAttribute("aria-pressed", String(off));
    speakerButton.querySelector("[data-label]").textContent = off ? "Speaker off" : "Speaker";
  });

  againButton?.addEventListener("click", () => {
    if (call) return;
    startButton.scrollIntoView({ block: "center", behavior: "smooth" });
    startButton.click();
  });
})();
