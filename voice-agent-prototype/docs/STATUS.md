# Status — what is built and verified

_Updated 2026-09-16._ Everything below runs locally on one machine. No telephony, no
users, no deployment.

Stack: Sarvam `saaras:v4` (codemix STT) → Groq `openai/gpt-oss-120b` → Cartesia `sonic-3.6`,
audio through the local mic and speaker.

## Done

- [x] **Core pipeline** — mic → STT → LLM → TTS → speaker, streaming end to end
  - Voice-to-voice **~1.8 s median** (range 1.6–2.3 s) over an 11-turn live-mic call
  - LLM first token ~600 ms · TTS first audio ~150 ms · speaker start ~5 ms
  - Verified with a real microphone, in the terminal
  - The first measurements were wrong (mic-level tracker counted room noise as speech and
    reported an impossible 52 ms end-of-speech wait); ~1.8 s is the corrected figure

- [x] **End-of-speech tuning** — `SILENCE_DURATION_MS = 700`
  - Sarvam's 1000 ms default was the single largest latency component
  - 400 ms splits a sentence at a 600 ms pause; 700 ms survives 800 ms pauses
  - A split is worse than slow: the agent answers the first fragment and discards the rest

- [x] **Exit intent** — hang-up detected by string match **before** the LLM is called
  - Two tiers: strong phrases anywhere, weak words ("stop", "బస") only in a short utterance
  - English / Hindi / Telugu, in native script, romanized, and mixed script
  - **38 tests**, offline (`test_exit_intent.py`) — you said 32; it has grown since
  - Matching is token-based: Python's `\w` deletes Indic vowel signs, which made
    "किसने call काटी थी?" (a question) match the command `call काटो`

- [x] **Goodbye on hang-up** — pre-synthesized clip in the caller's language
  - Cached WAVs in the agent's own voice; no Groq or Cartesia call in the exit path
  - Verified EN/HI/TE: 0 LLM calls, 0 TTS messages, audible 1–5 ms after the check

- [x] **Capability honesty** — the prompt states what it cannot do (reminders, calls, live data)
  - Fixes fabrications like "I'll remind you at six", which it has no way to do
  - Discussing an action is still allowed; only doing it is refused

- [x] **Output sanitization** — what reaches TTS is cleaned in code, not by asking the prompt
  - Markdown (bullets, numbers, bold, headers, links) stripped before Cartesia
  - A reply cut off at the token cap is trimmed to the last complete sentence, never
    spoken mid-word; on the phone, so is any reply that stops mid-sentence (8 Dec 2026)
  - An empty phone reply is asked for once more, then the say-again line is spoken
  - Works on the stream, so first-audio latency is unchanged (196 → 214 ms)

- [x] **Multi-turn memory** — one `Conversation` per call, reset on every Start
  - Capped at **20 turns or ~1200 estimated tokens**, whichever comes first
  - Recall verified live: "Delhi से वहाँ की दूरी?" resolved "there" to Jaipur named
    **4 turns earlier**, with unrelated turns in between
  - Reset verified: a fresh call asks which place you mean
  - No latency cost inside a normal call (first token 514–832 ms as the prompt grew
    589 → 1429 tokens)

- [x] **Local web UI** — FastAPI + WebSocket, `./venv/bin/python web_app.py`
  - Start/Stop, live transcript bubbles, streaming replies, per-turn latency, pipeline log
  - Stop uses the same hang-up path as a spoken one, cancelling any in-flight reply
  - Bound to 127.0.0.1 and origin-locked, since a localhost WebSocket that opens the mic
    is reachable from any website otherwise
  - Verified in headless Chrome (light/dark, 400 px) and against the real backend
  - **Audio is the server's mic and speaker** — the page is a view of the call, not a
    browser audio client

## Not done

- [ ] **Web UI with a live microphone** — every UI test used recorded caller audio
- [ ] Terminal `main.py` is still single-turn (memory only applies to the web call loop)

## Known constraint

Groq's on-demand tier allows **8,000 tokens/minute** and 1,000 requests/day. Uncapped
history froze a simulated call from turn 15 (31–37 s waits). The memory cap exists to stay
under it. A paid tier would raise the ceiling.

## Test commands

```bash
python test_exit_intent.py     # 38 cases          | offline
python test_sanitize.py        # markdown + trim   | offline
python test_goodbye.py         # clip selection    | offline
python test_conversation.py    # memory + caps     | offline
python test_stt.py             # live mic → text   | needs mic
python test_llm.py             # sample prompts    | needs Groq
python test_tts.py             # speaks a sample   | needs Cartesia
```
