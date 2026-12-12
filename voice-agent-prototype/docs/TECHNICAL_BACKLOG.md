# Technical backlog

_Updated 2026-09-16._ Ordered roughly by what unblocks a demo first.
Effort: tiny (<1 h) · small (<1 day) · medium (days) · large (weeks+).

## High priority

- [ ] **Fix English-switching** — *not started · High · small*
  - The most visible flaw in a demo. In a Telugu call, every "I'm not able to do that yet"
    came back in English, and once one reply switched, the following ones stayed English.
  - Cause is likely the prompt listing the English refusal first; history then reinforces it.
  - Fix in the prompt, then verify per language; consider forcing the reply language from
    Sarvam's detected language instead of leaving it to the model.

- [ ] **Live-mic test of the web UI** — *not started · High · tiny*
  - Everything in the UI was tested with recorded audio. Nobody has pressed Start and talked.
  - Just: run `web_app.py`, hold a real conversation, watch for anything the scripted tests
    could not catch (mic device selection, echo from the speaker, long silences).

- [ ] **Hallucination / wrong facts** — *not started · High · large, open-ended*
  - Confirmed wrong in testing: Delhi–Jaipur "about 500 km" (~280 km by road); train booking
    "120 days ahead" (cut to 60 days in Nov 2024); beaches invented in landlocked Hyderabad.
  - Prompting will not fix this. Needs grounding: retrieval over a trusted source, or
    restricting the agent to a domain where the answers come from a real system of record.
  - **This is the item that decides whether the product is sellable.** A confident wrong
    answer on a customer call is worse than no answer.
  - Narrowing the use case (see VALIDATION.md) shrinks this problem enormously.

- [ ] **Concurrency / multi-tenancy** — *not started · High · large*
  - Today: one call, one process, server-side audio device. That is a demo, not a service.
  - Needs per-call session isolation, no shared global state, a call registry, and load
    testing for N simultaneous calls.
  - Blocked in practice by telephony (below): without real calls, concurrency has no shape.

- [ ] **Telephony / SIP** — *not started · High · large · BLOCKED*
  - Blocked on incorporation: a real DID number and SIP trunk require a registered entity
    (see LICENSING.md).
  - Work when unblocked: SIP trunk, RTP audio in/out instead of the local device, 8 kHz
    codec path, DTMF, call transfer, recording.
  - Latency will get worse over a phone line; the current ~1.8 s is a local-network figure.

- [ ] **A restart hangs 90 s while an /ops dashboard tab is open** — *not started · High · small*
  - On 8 Dec both restarts timed out on SIGTERM and were SIGKILLed after systemd's 90 s
    (`State 'stop-sigterm' timed out`), and the line was down for that time. Each time, a
    browser had /ops open through an SSH tunnel.
  - Likely cause: `/ops/stream` (voice_agent/ops.py) is a server-sent event stream that never
    ends, and uvicorn waits for open connections to close before it exits, with no time
    limit (`timeout_graceful_shutdown` is unset in `uvicorn.run`). The browser reconnects
    to each new process, so every restart waits.
  - Fix options: set `timeout_graceful_shutdown` to a few seconds; end the event streams on
    shutdown; lower `TimeoutStopSec` in deploy/trana-agent.service.

- [ ] **Pre-flight check before a restart** — *not started · High · small*
  - On 8 Dec a server-only .env change (EMPLOYEE=powerastra) crash-looped the agent at
    start-up for about 30 s: the employee loaded, but its greeting clip path failed.
  - Before restarting the service, start the new code and config in a dry-run process (the
    app's lifespan, as user trana, no port), and restart only if it starts cleanly.

- [ ] **`deploy.sh push` must wait for health and fail loudly** — *not started · High · tiny*
  - Today it runs `status` 2 s after the restart and exits 0 whatever it shows. On 7 Dec that
    status showed the agent DOWN (crash-looping on 200/CHDIR for 80 s), and push still
    succeeded.
  - Wait for /health (with a time limit) after the restart, and exit non-zero, with a clear
    message and the last log lines, if it never comes up.

## Medium priority

- [ ] **Model-triggered hang-up** — *not started · Medium · small*
  - The model cannot end a call. The solar enquiry prompt says "wrong number or a sales call:
    say so politely and end the call", but the line stays open until the caller hangs up,
    says goodbye (exit intent), or stays silent through two nudges.
  - Needs a way for the model to ask for it (a tool, or a marker the sanitizer strips), then
    the goodbye clip and `hang_up()` as on the caller's goodbye; never mid-reply, and logged.
  - Added 2026-12-07; not to be built yet.

- [ ] **Back out of a language request on an English turn Sarvam mislabels** — *not started · Medium · small*
  - After a caller asks for a language ("Telugu lo cheppandi"), the call stays in it until
    they say 3+ words in another language. But a mostly English turn that Sarvam labels with
    an Indian language (the 3 Dec "Okay Okay आप Okay cut the call.", labelled hi-IN) fails the
    script check, so it never counts as those 3 words: the caller stays in the requested
    language and hears its goodbye.
  - Possible fix: after a request, read a rejected label's Latin-script turn of 3+ words as
    English. Needs a replay of both calls first.
  - Added 2026-12-07 (solar step 4 report); not to be built yet.

- [ ] **Reply length control** — *not started · Medium · small*
  - The prompt asks for one or two sentences; "packing tips?" produced a 7-step list that hit
    the token cap. One reply played for ~35 s.
  - Long replies also eat the memory budget, so old turns get dropped sooner.
  - Try: a hard sentence limit in the prompt, a lower `max_tokens`, or cutting the reply at
    the first paragraph for speech and offering "want more detail?".

- [ ] **Stray refusal line** — *not started · Medium · small*
  - "I'm not able to do that yet." was appended to an ordinary train-booking answer that
    needed no refusal.
  - The capability guard is over-triggering; tighten it so refusal only fires on an actual
    action request.

- [ ] **Barge-in / interruption** — *phone (Vobiz) done Dec 2026 · web UI and Exotel open · Medium*
  - Phone calls on Vobiz: done (README, "Barge-in"). A local detector pauses the reply after
    0.4 s of the caller's voice, Sarvam's words decide whether it stops, and memory keeps only
    what was heard.
  - Open: re-measure the echo on a speakerphone and on an Exotel line before turning it on
    there (`BARGE_IN=vobiz,exotel`); a native speaker's review of the acknowledgement and
    stop-word lists; tuning the 0.4 s rule from real calls' logged levels.
  - The web UI and `main.py` still close the mic while the agent speaks. There the hard part
    is acoustic: the mic hears the speaker, so the agent interrupts itself. That needs echo
    cancellation (or a headset). Cancelling an in-flight reply already exists for Stop.

- [ ] **Deploy to a VPS** — *not started · Medium · medium*
  - Needed before anyone outside this laptop can try it.
  - No audio device on a server, so this only makes sense together with telephony, or with
    browser-side audio (WebRTC) instead of the server's mic.

## Low priority

- [ ] **Memory summarization for dropped turns** — *not started · Low · medium*
  - The cap drops the oldest turns outright, and the model does not know something is gone.
    After ~8–15 exchanges a city named at the start stops resolving.
  - Fix: summarize dropped turns into a short running note, or pin key facts (names, places,
    times) that survive trimming.

- [ ] **Negation in exit intent** — *not started · Low · small*
  - "don't stop" ends the call (two words, so the weak tier fires), and "call cut చెయ్యకు"
    ("don't cut the call") matches the strong phrase `call cut`.
  - Needs negation handling, not more phrases.

- [ ] **test_vobiz_call.py crashes when the agent hangs up first** — *not started · Low · tiny*
  - Seen 12 Dec 2026 against the live agent: the caller audio is the goodbye clip, so the agent
    plays its goodbye and closes the socket (code 1000) after ~13 s, while the script is still
    sending its trailing quiet noise. `ws.send` raises ConnectionClosedOK, the script exits with
    a traceback and its second run (the stop-event ending) never happens.
  - The agent side was right. Fix in the script: treat a server close during the trailing noise
    as the call ending, check it, and go on to the second run.
  - The script spends Sarvam credit: ask before every run, even to check the fix.

## Also noticed, not yet tracked as work

- Groq throttling is invisible: the SDK retries quietly, so the agent appears to freeze for
  30 s with no error shown. Worth surfacing in the UI if it ever happens to a user.
- `main.py` in the terminal is still single-turn; the multi-turn loop lives in `web_app.py`.
