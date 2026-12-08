"""Voice agent, single turn: mic -> Sarvam STT -> Groq LLM -> Cartesia TTS -> speaker.

Listens until you finish one utterance, speaks one reply, and prints a timestamped
log of every stage followed by a latency breakdown. Then exits.

    python main.py
"""

import asyncio
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from datetime import datetime

import numpy as np

from voice_agent.config import load_settings
from voice_agent.conversation import Conversation
from voice_agent.exit_intent import ExitMatch, detect_exit_intent
from voice_agent.facts import HONESTY, default_store
from voice_agent.goodbye import load_goodbye, pick_language, preload_goodbyes
from voice_agent.llm import GroqLLM, make_llm
from voice_agent.sanitize import ReplyFilter
from voice_agent.stt import SarvamSTT, STTEvent
from voice_agent.tts import CartesiaTTS
from voice_agent.tts_backend import make_tts

try:
    from voice_agent.audio import MicrophoneStream, SpeakerPlayer
except OSError as e:
    sys.exit(f"{e}. On Linux, install it with: sudo apt install libportaudio2")

MIC_SAMPLE_RATE = 16000

# How long you must stay quiet before Sarvam decides your turn is over. Sarvam's
# default is 1000 ms, which dominates voice-to-voice latency. Measured trade-off
# against mid-sentence pauses is in the README; 700 ms is the safe floor.
SILENCE_DURATION_MS = 700

# Speech/silence gating for the "you stopped speaking" estimate (MicLevelTracker).
NOISE_WINDOW_CHUNKS = 120   # 6 s of level history behind the noise-floor estimate
NOISE_PERCENTILE = 10       # the quiet baseline inside that window
NOISE_MULTIPLE = 3.5        # speech must sit this far above the noise floor
PEAK_FRACTION = 0.10        # ...and be this fraction of the loudest speech so far
MIN_SPEECH_RMS = 60.0       # absolute floor, for a digitally silent input
SPEECH_CHUNKS = 2           # consecutive chunks required, so one click isn't "speech"

# Sarvam reports languages like "hi-IN"; Cartesia takes "hi".
CARTESIA_LANGUAGES = {"en", "hi", "te", "ta", "kn", "ml", "bn", "mr", "gu", "pa"}

# Pipeline stages, in the order they normally happen.
MIC_OPEN = "mic open, listening"
FIRST_AUDIO = "STT connected, mic audio streaming"
SPEECH_START = "speech detected (Sarvam VAD)"
USER_STOPPED = "you stopped speaking (estimated from mic level)"
VAD_END = "end of speech detected (Sarvam VAD)"
TRANSCRIPT = "final transcript received"
EXIT_CHECK = "exit-intent check (runs before the LLM)"
LLM_REQUEST = "LLM request sent"
GOODBYE = "goodbye clip started playing (cached, no network)"
CALL_ENDED = "goodbye finished, closing connections"
LLM_FIRST = "LLM response started (first token)"
LLM_DONE = "LLM response complete (raw)"
SANITIZED = "text sent to TTS (cleaned)"
TTS_FIRST = "TTS first audio chunk received"
PLAYING = "TTS audio started playing"
TTS_DONE = "TTS synthesis complete"
PLAYBACK_DONE = "playback finished"

# Receives pipeline events as they happen, e.g. {"type": "user", "text": ...}. Used by the
# web UI (web_app.py). Purely an observer: it cannot change what the pipeline does.
EventSink = Callable[[dict], None]


class Timeline:
    """Records when each stage happened, prints it immediately, and reports it to `emit`."""

    def __init__(self, emit: EventSink | None = None) -> None:
        self._t0 = time.perf_counter()
        self._wall_t0 = time.time()
        self.marks: dict[str, float] = {}
        self.emit: EventSink = emit or (lambda event: None)

    def mark(self, stage: str, detail: str = "", at: float | None = None) -> None:
        """Record `stage` now, or at `at` (a time.perf_counter() value) if it was measured elsewhere."""
        at = time.perf_counter() if at is None else at
        self.marks[stage] = at
        wall = datetime.fromtimestamp(self._wall_t0 + (at - self._t0)).strftime("%H:%M:%S.%f")[:-3]
        print(f"[{wall}] +{(at - self._t0) * 1000:6.0f} ms  {stage}{': ' + detail if detail else ''}")
        self.emit({"type": "stage", "stage": stage, "detail": detail, "t_ms": round((at - self._t0) * 1000)})

    def ms_between(self, start: str, end: str) -> float | None:
        if start in self.marks and end in self.marks:
            return (self.marks[end] - self.marks[start]) * 1000
        return None


class MicLevelTracker:
    """Passes mic audio through while estimating when the user last spoke.

    Sarvam only reports end of speech after its silence timeout, so this is how the
    log shows the time spent waiting for that timeout. Accurate to about one 50 ms chunk.

    A chunk counts as speech only if it is clearly above the room's noise floor, which
    is re-estimated continuously as a low percentile of recent levels. Comparing against
    a fraction of the loudest chunk alone is not enough: in a room with any background
    noise that threshold sits below the noise itself, so every chunk looks like speech,
    `last_sound_at` keeps advancing through the silence, and the reported end-of-speech
    wait collapses to a few tens of milliseconds -- below Sarvam's configured threshold,
    which is impossible.
    """

    def __init__(self, mic: MicrophoneStream, timeline: Timeline) -> None:
        self._mic = mic
        self._timeline = timeline
        self._peak_rms = 0.0
        self._recent: deque[float] = deque(maxlen=NOISE_WINDOW_CHUNKS)
        self._consecutive = 0
        self.noise_floor = 0.0
        self.last_sound_at: float | None = None

    def _is_speech(self, rms: float) -> bool:
        self._recent.append(rms)
        if len(self._recent) >= 20:  # under ~1 s of history the percentile is unreliable
            self.noise_floor = float(np.percentile(self._recent, NOISE_PERCENTILE))
        threshold = max(
            self.noise_floor * NOISE_MULTIPLE,
            self._peak_rms * PEAK_FRACTION,
            MIN_SPEECH_RMS,
        )
        self._consecutive = self._consecutive + 1 if rms > threshold else 0
        return self._consecutive >= SPEECH_CHUNKS

    async def chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._mic:
            now = time.perf_counter()
            if FIRST_AUDIO not in self._timeline.marks:
                self._timeline.mark(FIRST_AUDIO)
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
            rms = float(np.sqrt(np.mean(samples**2))) if samples.size else 0.0
            self._peak_rms = max(self._peak_rms, rms)
            if self._is_speech(rms):
                self.last_sound_at = now
            yield chunk


async def listen_for_utterance(stt: SarvamSTT, timeline: Timeline) -> STTEvent:
    """Stream the mic to STT until one non-empty final transcript arrives."""
    async with MicrophoneStream(sample_rate=MIC_SAMPLE_RATE) as mic:
        timeline.mark(MIC_OPEN, "speak now")
        tracker = MicLevelTracker(mic, timeline)
        async with aclosing(stt.stream(tracker.chunks())) as events:
            async for event in events:
                if event.kind == "speech_start":
                    timeline.mark(SPEECH_START)
                elif event.kind == "speech_end":
                    vad_end = time.perf_counter()
                    # Sarvam fires this silence_duration_ms after the speaker goes quiet,
                    # so they cannot have stopped any later than this, whatever the mic
                    # level says. Clamping to that bound is what stops a noisy room (or a
                    # television) from producing a wait shorter than the configured
                    # threshold, which is physically impossible.
                    latest_possible = vad_end - SILENCE_DURATION_MS / 1000
                    measured = tracker.last_sound_at
                    if measured is None:
                        stopped_at, detail = latest_possible, "no speech seen on the mic; using the VAD floor"
                    elif measured > latest_possible:
                        stopped_at, detail = latest_possible, (
                            "mic level still active at end of speech (background noise); "
                            "clamped to the VAD floor"
                        )
                    else:
                        stopped_at, detail = measured, "from mic level"
                    timeline.mark(USER_STOPPED, detail, at=stopped_at)
                    timeline.mark(VAD_END, at=vad_end)
                elif event.kind == "final" and event.text.strip():
                    timeline.mark(TRANSCRIPT, f"[{event.language}] {event.text}")
                    timeline.emit({"type": "user", "text": event.text, "language": event.language})
                    return event
    raise RuntimeError("STT stream ended without a transcript")


async def respond(
    transcript: STTEvent,
    llm: GroqLLM,
    tts: CartesiaTTS,
    speaker: SpeakerPlayer,
    timeline: Timeline,
    conversation: Conversation,
) -> None:
    """Stream the LLM reply into TTS and the speaker, with the call's earlier turns in context.

    The exchange is added to `conversation` only once the reply has finished playing.
    """
    store = default_store()
    hits = store.given(transcript.text)
    timeline.emit({"type": "facts", "facts": [h.as_dict() for h in hits]})
    messages = conversation.messages(transcript.text) + [
        {"role": "system", "content": store.prompt(hits)},
        {"role": "system", "content": HONESTY},
    ]
    context = f"{conversation.turns} earlier turns of this call in context (~{conversation.history_tokens} tokens)"
    if conversation.dropped:
        context += f"; {conversation.dropped} older turns dropped to stay within the limits"
    timeline.mark(LLM_REQUEST, context)
    reply: list[str] = []
    spoken: list[str] = []

    async def reply_text() -> AsyncIterator[str]:
        # Sits between the LLM and Cartesia: strips markdown, and holds back the final
        # sentence once truncation is close so a cut-off clause is never voiced.
        text_filter = ReplyFilter(max_tokens=llm.max_tokens)
        timeline.emit({"type": "agent_start"})
        async with aclosing(llm.stream_reply(messages)) as deltas:
            async for delta in deltas:
                if not reply:
                    timeline.mark(LLM_FIRST)
                reply.append(delta)
                ready = text_filter.feed(delta)
                if ready:
                    spoken.append(ready)
                    timeline.emit({"type": "agent_delta", "text": ready})
                    yield ready
        truncated = llm.last_finish_reason == "length"
        tail = text_filter.finish(truncated=truncated)
        if tail:
            spoken.append(tail)
            timeline.emit({"type": "agent_delta", "text": tail})
            yield tail

        raw = "".join(reply).strip()
        said = "".join(spoken).strip()
        timeline.emit({"type": "agent_done", "spoken": said, "raw": raw, "truncated": truncated})
        timeline.mark(LLM_DONE, raw)
        if text_filter.dropped_reasoning:
            timeline.mark(SANITIZED, f"leaked LLM reasoning cut out, not spoken: {text_filter.dropped_reasoning!r}")
        if text_filter.dropped_repeat:
            timeline.mark(SANITIZED, f"repeated sentence cut out, not spoken: {text_filter.dropped_repeat!r}")
        if text_filter.asides:
            timeline.mark(SANITIZED, f"bracketed aside cut out, not spoken: {text_filter.asides!r}")
        if said != raw:
            note = "hit the token cap, trimmed to the last complete sentence; " if truncated else ""
            timeline.mark(SANITIZED, note + said)

    async def mark_playback_start() -> None:
        timeline.mark(PLAYING, at=await speaker.wait_until_started())

    base_language = (transcript.language or "").split("-")[0]
    language = base_language if base_language in CARTESIA_LANGUAGES else None

    playback_watcher = asyncio.create_task(mark_playback_start())
    try:
        async with aclosing(tts.synthesize_stream(reply_text(), language=language)) as audio:
            async for chunk in audio:
                if TTS_FIRST not in timeline.marks:
                    timeline.mark(TTS_FIRST)
                speaker.play(chunk)
        timeline.mark(TTS_DONE)
        await speaker.wait_until_done()
        timeline.mark(PLAYBACK_DONE)
        conversation.record(transcript.text, "".join(spoken).strip())
    finally:
        playback_watcher.cancel()


async def play_goodbye(
    transcript: STTEvent, exit_match: ExitMatch, speaker: SpeakerPlayer, timeline: Timeline
) -> None:
    """Play the pre-synthesized goodbye in the caller's language. No Groq, no Cartesia."""
    language = pick_language(transcript.language, exit_match.language)
    clip = load_goodbye(language, speaker.sample_rate)
    timeline.emit({"type": "goodbye", "language": language, "played": clip is not None})
    if clip is None:
        timeline.mark(CALL_ENDED, f"no cached {language!r} goodbye clip; hanging up without one")
        return
    speaker.play(clip)
    started = await speaker.wait_until_started()
    timeline.mark(GOODBYE, f"{language}, {len(clip) / 2 / speaker.sample_rate:.2f} s", at=started)
    await speaker.wait_until_done()
    timeline.mark(CALL_ENDED)


LATENCY_ROWS = [
    ("Waiting for end-of-speech timeout", USER_STOPPED, VAD_END),
    ("STT: end of speech -> final transcript", VAD_END, TRANSCRIPT),
    ("LLM: transcript -> first token", TRANSCRIPT, LLM_FIRST),
    ("TTS: first token -> first audio chunk", LLM_FIRST, TTS_FIRST),
    ("Speaker: first audio chunk -> playing", TTS_FIRST, PLAYING),
]


def print_breakdown(
    timeline: Timeline, output_latency_s: float, history_turns: int, prompt_tokens: int | None
) -> None:
    rows = [(label, timeline.ms_between(start, end)) for label, start, end in LATENCY_ROWS]
    total = timeline.ms_between(USER_STOPPED, PLAYING)
    timeline.emit({
        "type": "latency",
        "rows": [[label, None if ms is None else round(ms)] for label, ms in rows],
        "voice_to_voice_ms": None if total is None else round(total),
        "output_latency_ms": round(output_latency_s * 1000),
        "history_turns": history_turns,
        "prompt_tokens": prompt_tokens,
    })
    print("\nLatency breakdown")
    for label, ms in rows:
        print(f"  {label:<42} {'n/a' if ms is None else f'{ms:6.0f} ms'}")
    print(f"  {'-' * 51}")
    if total is None:
        print("  Voice-to-voice: n/a (couldn't estimate when you stopped speaking)")
    else:
        print(f"  {'Voice-to-voice: you stop -> agent speaks':<42} {total:6.0f} ms")
    print(f"  (plus ~{output_latency_s * 1000:.0f} ms for the audio device to reach the speaker)")
    tokens = "n/a" if prompt_tokens is None else f"{prompt_tokens} prompt tokens"
    print(f"  Context: {history_turns} earlier turns of this call, {tokens}")


async def run_turn(emit: EventSink | None = None, conversation: Conversation | None = None) -> bool:
    """Run one exchange. Returns False if the user asked to end the call.

    `emit`, if given, receives every pipeline event as it happens (see EventSink).
    `conversation` carries memory across the turns of one call; pass the same object
    to every turn of the call. Without it the turn starts from no history.
    """
    if conversation is None:
        conversation = Conversation()
    settings = load_settings()
    stt = SarvamSTT(
        settings.sarvam_api_key, sample_rate=MIC_SAMPLE_RATE, silence_duration_ms=SILENCE_DURATION_MS
    )
    llm = make_llm(settings)  # LLM_PROVIDER, LLM_MODEL, LLM_TEMPERATURE
    print(
        f"STT: Sarvam {stt.model} ({stt.mode}, silence {stt.silence_duration_ms} ms) | "
        f"LLM: {llm.provider} {llm.model} (temperature {llm.temperature:g}) | TTS: {make_tts(settings).label}"
    )

    try:
        # Open the TTS websocket and speaker before listening, so their setup isn't part of the turn.
        async with make_tts(settings) as tts, SpeakerPlayer(
            sample_rate=tts.sample_rate
        ) as speaker:
            # Goodbye clips go into memory now, so hanging up needs neither network nor disk.
            missing = preload_goodbyes(speaker.sample_rate)
            if missing:
                print(f"warning: no goodbye clip for {missing}; run generate_goodbyes.py")
            timeline = Timeline(emit)
            transcript = await listen_for_utterance(stt, timeline)

            # Hanging up is decided here, by string match, before the LLM is called.
            # Leaving it to the LLM would cost a round trip and still not close a socket.
            exit_match = detect_exit_intent(transcript.text)
            if exit_match is not None:
                timeline.emit({"type": "hangup", "reason": "voice", "phrase": exit_match.phrase})
                timeline.mark(
                    EXIT_CHECK,
                    f"MATCHED {exit_match.phrase!r} ({exit_match.tier}) -> ending call, LLM not called",
                )
                await play_goodbye(transcript, exit_match, speaker, timeline)
                # Returning here closes the TTS websocket and speaker via the
                # `async with` above, and the Groq client in `finally` below.
                return False
            timeline.mark(EXIT_CHECK, "no end-call phrase -> continuing to LLM")

            history_turns = conversation.turns
            await respond(transcript, llm, tts, speaker, timeline, conversation)
            prompt_tokens = llm.last_usage.prompt_tokens if llm.last_usage else None
            print_breakdown(timeline, speaker.output_latency, history_turns, prompt_tokens)
            return True
    finally:
        await llm.aclose()


def main() -> None:
    try:
        if not asyncio.run(run_turn()):
            print("Call ended: you asked to hang up.")
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
