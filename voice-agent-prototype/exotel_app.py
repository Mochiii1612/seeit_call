"""Exotel Voicebot (AgentStream) endpoint: phone calls in, the voice agent out.

    ./deploy.sh setup | push | env | status | logs | url    on the VPS (82.112.234.56)

    venv/bin/python exotel_app.py --mode agent        # or run it by hand, on 127.0.0.1:8080

Exotel's Voicebot applet opens a websocket per call to
wss://82.112.234.56/exotel/stream/<EXOTEL_STREAM_SECRET>, where Caddy terminates TLS and
proxies to this process. Anything without the secret (path, ?token= or Basic auth) is
refused with a 401 before any audio is processed.

Modes:
  agent       the real pipeline: Sarvam STT (8 kHz, language guard) -> exit-intent check
              -> Groq with per-call memory -> sanitizer -> Cartesia at 8 kHz -> Exotel
  transcribe  STT only, for measuring end-of-speech behaviour over a real phone line
  loopback    plays the caller's own words back; proves audio flows both ways

Nothing is resampled on the live path: Exotel, Sarvam and Cartesia all run at 8 kHz.

Vobiz calls arrive the same way through a second provider: its answer webhook
(/vobiz/answer/<VOBIZ_STREAM_SECRET>) is answered with XML that opens a stream to
/vobiz/stream/<secret>. The call logic below talks to both through voice_agent/telephony.py.

Every call leaves recordings/<exotel|vobiz>/<time>_<call id>_{in,out}.wav and, in logs/, a
per-turn latency breakdown and a call summary (chunk sizes, arrival gaps, timestamp
continuity, playback confirmations).
"""

import argparse
import asyncio
import json
import logging
import os
import re
import time
import wave
from collections import Counter, deque
from functools import lru_cache
from contextlib import aclosing, asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

import numpy as np
import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket

from voice_agent import exotel, telephony, vobiz
from voice_agent.config import load_exotel_settings, load_settings, load_vobiz_settings
from voice_agent.clock import time_note
from voice_agent.conversation import Conversation
from voice_agent.employee import (GREETING_CLIP, GREETING_TEXT, NUDGE_CLIP, NUDGE_TEXT, EmployeeConfig,
                                  default_employee)
from voice_agent.exit_intent import detect_exit_intent
from voice_agent.facts import claim_kind, honesty
from voice_agent.goodbye import FALLBACK_LANGUAGE, clips_voice, load_goodbye, pick_language
from voice_agent.location import CITY_ANSWER, CallerLocation
from voice_agent.ops import bus, mount_ops
from voice_agent.language import SCRIPTS, LanguageTracker, base_language, script_of, voice_language
from voice_agent.search import TOOL_NAME, CallSearch, SearchOutcome, search_provider, tool_messages
from voice_agent.style import (LANGUAGE_NAMES, NUDGE_TEXTS, SEARCH_FAILED, SEARCH_FILLER, english_fallbacks,
                               language_note)
from voice_agent.llm import GroqLLM, ToolCall
from voice_agent.resample import resample_pcm
from voice_agent.sanitize import ReplyFilter
from voice_agent.tts_backend import VoiceConfig

HOST = "127.0.0.1"
DEFAULT_PORT = 8080
STREAM_PATH = "/exotel/stream"
RESOLVE_PATH = "/exotel/resolve"
# Vobiz: its answer webhook gets XML pointing at the stream (voice_agent/vobiz.py). Both
# paths end in VOBIZ_STREAM_SECRET.
VOBIZ_ANSWER_PATH = "/vobiz/answer"
VOBIZ_STREAM_PATH = "/vobiz/stream"
SECRET_IN_PATH = re.compile(r"^((?:exotel/(?:stream|resolve)|vobiz/(?:answer|stream))/)[^/?]+")

ROOT = Path(__file__).parent
RECORDINGS_ROOT = ROOT / "recordings"  # one folder per provider: recordings/exotel/, recordings/vobiz/
PROMPT_RATE = 24000
PROMPTS = {
    "loopback": (
        ROOT / "voice_agent" / "assets" / "phone_test_prompt.wav",
        "This is the Trana test line. Say something, then pause, and I'll play it back to you.",
    ),
    "agent": (ROOT / "voice_agent" / "assets" / GREETING_CLIP, GREETING_TEXT),
    "transcribe": (
        ROOT / "voice_agent" / "assets" / "phone_pause_prompt.wav",
        "This is the Trana test line. Say one sentence, but pause in the middle for about one "
        "second before you finish it. I will listen, but I will not say anything back.",
    ),
}
# In agent mode the greeting and nudge come from the call's employee (voice_agent/employee.py).
# PROMPTS["agent"] and NUDGE name the same lines for generate_goodbyes.py and --mode.
NUDGE = (ROOT / "voice_agent" / "assets" / NUDGE_CLIP, NUDGE_TEXT)
NUDGE_AFTER_S = 8.0  # of silence, measured from when the agent stopped speaking
# Phrases that mark a guard having done its job, for the ops dashboard. The refusals come
# from the capability rule in the system prompt, the others from voice_agent/facts.py.
REFUSALS = ("not able to do that", "नहीं कर सकत", "చేయలేను", "என்னால் முடியாது", "பண்ண முடியாது",
            "ಮಾಡೋಕೆ ಆಗಲ್ಲ", "ചെയ്യാൻ പറ്റില്ല")
NO_FACT = ("don't have that information", "do not have that information", "जानकारी नहीं है",
           "సమాచారం లేదు", "தகவல் இல்லை", "information இல்ல", "ನನ್ನ ಹತ್ರ ಇಲ್ಲ", "എന്റെ കയ്യിൽ ഇല്ല")
NUDGES_BEFORE_GOODBYE = 2

# Same end-of-speech wait as the local pipeline (main.py), so the phone result is comparable.
SILENCE_DURATION_MS = 700

# The phone brief that keeps replies short is part of each employee's system prompt
# (PHONE_STYLE in voice_agent/employee.py); the token cap below backs it up.
PHONE_MAX_TOKENS = 300
# Reply length. A real call on 20 Sep averaged 12.6 s per reply and reached 20 s, with the
# length rule only in the system prompt. Two fixes, measured on that call's questions:
#   * reply_reminder() goes last in every request, right before the answer, where the
#     model heeds it: median reply 125 -> 75 characters (~9 s -> ~5 s), longest 192 -> 98.
#   * the reply cleaner stops at the end of a sentence once there are two sentences or ~90
#     characters (~6 s of Bulbul speech), as a backstop. It never cuts a sentence in half.


def reply_reminder(language: str, languages: tuple[str, ...] = tuple(LANGUAGE_NAMES)) -> str:
    """The last thing the model reads before it answers, so it lands on both rules.

    Naming the language matters more than it looks. The pipeline already decides which
    language to answer in (voice_agent/language.py) and tells the TTS, but the model was
    only ever shown the transcript, and it drifted: on real calls 11 of 54 Telugu turns
    (20%) were answered in English, and in a probe 5 of 8 English questions came back in
    Hindi, word for word from the Hindi example in the honesty rule. Naming the language
    removes the guess.

    A caller who asks for another of the agent's languages gets it. The rule used to be
    "never answer in another language", and on a real Vobiz call on 3 Dec "Can you speak
    in Tamil?" got "I'm not able to do that yet." (10 of 10 replays refused). The voice
    already follows the reply's script (voice_language), so a Tamil reply is spoken in Tamil.
    """
    name = LANGUAGE_NAMES.get(language, "the caller's language")
    script = f", in the {name} script" if language in {code for code, _, _ in SCRIPTS} else ""
    offered = [LANGUAGE_NAMES[code] for code in languages if code in LANGUAGE_NAMES]
    can_speak = ", ".join(offered[:-1]) + f" and {offered[-1]}" if len(offered) > 1 else "".join(offered)
    return (f"The caller is speaking {name}. Reply in {name}{script}, keeping the English words "
            f"people normally mix in. Do not switch language on your own. You can speak "
            f"{can_speak}: if the caller asks you to speak one of them, reply in that language, "
            f"in its own script. 1-2 short spoken sentences, about 20 words in total, with at "
            f"most one question. No lists.")

PHONE_MAX_SENTENCES = 2
PHONE_SOFT_MAX_CHARS = 90


def turn_instructions(store, hits, language: str, languages: tuple[str, ...], context: str = "") -> list[dict]:
    """The system messages that go after the caller's words, on this request only: the facts,
    the honesty rule, how to sound in the caller's language, this moment (the time in India,
    the caller's city, searches left), and the reminder, read last.

    They change every turn, so they come after the call's history: the system prompt and the
    history before them stay the same from one request to the next, which is what Groq's
    prompt cache needs."""
    notes = (store.prompt(hits), honesty(language, getattr(store, "employee", "the business")),
             language_note(language), context, reply_reminder(language, languages))
    return [{"role": "system", "content": note} for note in notes if note]


async def _one(text: str):
    """A fixed line as a text stream, for the TTS."""
    yield text


_END = object()


async def _drain(source, queue: asyncio.Queue) -> None:
    """Run an async generator in the background, handing its items (or its error) over."""
    try:
        async with aclosing(source):
            async for item in source:
                await queue.put(item)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - re-raised by whoever reads the queue
        await queue.put(exc)
        return
    await queue.put(_END)

FRAME_MS = 20
END_SILENCE_MS = 700  # same end-of-speech wait as the local pipeline
MIN_SPEECH_MS = 300
MAX_CAPTURE_MS = 8000
PREROLL_MS = 300
KEEP_TRAILING_MS = 200
MIN_SPEECH_RMS = 250.0  # floor; the live threshold also rises with background noise
NOISE_MULTIPLIER = 3.0

SEND_LEAD_S = 0.2  # send this far ahead of real time so Exotel's buffer never runs dry
MARK_GRACE_S = 2.0  # if a mark never comes back, resume listening this long after playback
# After answering Exotel's lookup, its media server normally connects within a second. On
# 19 Sep three calls in a row got the lookup answer and never connected, and nothing on this
# side showed it. If no stream arrives this long after a lookup, say so loudly.
LOOKUP_CONNECT_WINDOW_S = 8.0
MISSED_BEFORE_ADVICE = 2  # dropped calls in a row before the log spells out the remedy

LISTEN_FALLBACK_S = 8.0  # if nothing counts as speech for this long, echo anyway (once)
FALLBACK_ECHO_MS = 3000
LEVEL_LOG_EVERY_S = 2.0

log = logging.getLogger("exotel")


def rms(pcm: bytes) -> float:
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


class UtteranceDetector:
    """Energy-based "said something, then paused", for the loopback test only.

    The real pipeline will use Sarvam's server-side VAD, as the local one does.
    """

    def __init__(self, sample_rate: int) -> None:
        self.frame_bytes = sample_rate * 2 * FRAME_MS // 1000
        self._noise: deque[float] = deque(maxlen=2000 // FRAME_MS)
        self._recent: deque[bytes] = deque(maxlen=FALLBACK_ECHO_MS // FRAME_MS)
        self.peak_rms = 0.0
        self.reset()

    def reset(self) -> None:
        self._carry = bytearray()
        self._preroll: deque[bytes] = deque(maxlen=PREROLL_MS // FRAME_MS)
        self._speech = bytearray()
        self.in_speech = False
        self._voiced_ms = 0
        self._silent_ms = 0

    @property
    def threshold(self) -> float:
        if len(self._noise) < 10:
            return MIN_SPEECH_RMS
        return max(MIN_SPEECH_RMS, NOISE_MULTIPLIER * float(np.percentile(self._noise, 20)))

    def recent(self) -> bytes:
        return b"".join(self._recent)

    def feed(self, pcm: bytes) -> bytes | None:
        self._carry.extend(pcm)
        max_bytes = MAX_CAPTURE_MS // FRAME_MS * self.frame_bytes

        while len(self._carry) >= self.frame_bytes:
            frame = bytes(self._carry[: self.frame_bytes])
            del self._carry[: self.frame_bytes]
            self._recent.append(frame)

            level = rms(frame)
            self.peak_rms = max(self.peak_rms, level)
            loud = level > self.threshold

            if not self.in_speech:
                self._preroll.append(frame)
                if loud:
                    self.in_speech = True
                    self._speech = bytearray(b"".join(self._preroll))
                    self._voiced_ms, self._silent_ms = FRAME_MS, 0
                else:
                    self._noise.append(level)
                continue

            self._speech.extend(frame)
            if loud:
                self._voiced_ms += FRAME_MS
                self._silent_ms = 0
            else:
                self._silent_ms += FRAME_MS

            if self._silent_ms >= END_SILENCE_MS or len(self._speech) >= max_bytes:
                captured, voiced, silent = bytes(self._speech), self._voiced_ms, self._silent_ms
                self.in_speech = False
                self._speech = bytearray()
                self._preroll.clear()
                if voiced >= MIN_SPEECH_MS:
                    cut = max(0, silent - KEEP_TRAILING_MS) // FRAME_MS * self.frame_bytes
                    return captured[: len(captured) - cut] if cut else captured
        return None


@lru_cache(maxsize=8)
def goodbye_at(language: str, sample_rate: int, voice: str) -> bytes | None:
    """The cached goodbye in `voice`'s clips ("cartesia" or "sarvam"), converted once per
    (language, rate, voice) and kept.

    The clips are stored at 24 kHz for the local speaker; a phone line wants 8 kHz. The
    conversion happens here, not in the exit path, so hanging up stays instant.
    """
    pcm = load_goodbye(language, 24000, voice)
    return resample_pcm(pcm, 24000, sample_rate) if pcm else None


class LoopbackCall:
    """One call. In "loopback" mode it echoes the caller; in "transcribe" mode it sends the
    caller's audio to Sarvam and only logs what comes back, so end-of-speech behaviour can
    be measured over a real phone line without an LLM or TTS in the way."""

    def __init__(self, ws: WebSocket, prompt: bytes, mode: str = "loopback", nudge: bytes = b"", *,
                 employee: EmployeeConfig, telephony: telephony.Telephony,
                 nudges: dict[str, bytes] | None = None) -> None:
        self.ws = ws
        self.telephony = telephony  # Exotel or Vobiz: all wire JSON goes through it
        self.employee = employee  # who answers this call: prompt, voice, languages, facts
        self._prompt_24k = prompt
        self._nudge_24k = nudge  # English, and the stand-in for a language with no clip
        self._nudges_24k = nudges or {}  # language -> the nudge in it
        self._nudges = 0
        self.mode = mode
        self.t0 = time.monotonic()
        self._stt_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.finals: list[tuple[float, str, str]] = []
        self.languages = LanguageTracker(supported=employee.languages)
        self.errors: list[str] = []
        self.first_audio_out: float | None = None
        # agent mode only
        self.conversation = Conversation()
        # The caller's city, if they give it: this call only, and blanked in every log line and
        # dashboard record (voice_agent/location.py).
        self.location = CallerLocation()
        self.search = CallSearch(None)  # replaced in on_start when a search provider is configured
        self.llm: GroqLLM | None = None
        self.tts = None
        self._turn_task: asyncio.Task | None = None
        self._turns: dict[str, dict] = {}   # playback name -> what that turn measured
        self._turn_count = 0
        self._last_speech_end: float | None = None
        self._hang_up_after: str | None = None
        self.exit_checks: list[str] = []
        self.speech_spans: list[tuple[float, float]] = []
        self._speech_started: float | None = None
        self._last_partial_log = 0.0
        self.stt_error: str | None = None

        self.info: telephony.CallStarted | None = None
        self.state = "connecting"  # connecting -> playing <-> listening
        self.detector: UtteranceDetector | None = None

        self.inbound = bytearray()
        self.outbound = bytearray()
        self.in_events = 0
        self.in_peak_rms = 0.0
        self.in_sizes: Counter[int] = Counter()
        self.first_media_at: float | None = None
        self.last_media_at: float | None = None
        # (gap seconds, call time, Exotel's chunk number, Exotel's audio timestamp ms)
        self.gaps: list[tuple[float, float, str, str]] = []
        self.last_stamp: int | None = None
        self.stamp_jumps = 0
        self.out_chunks = 0
        self.chunk_bytes = 0

        self.playbacks: list[tuple[str, float]] = []
        # When the provider will have played everything sent so far (event-loop time). It plays
        # what it is sent in real time, from when it arrives; after a gap it starts again.
        self._play_until = 0.0
        self.marks_sent: dict[str, tuple[float, float]] = {}  # name -> (sent at, playback ends at)
        self.marks_back: dict[str, float] = {}
        self.dtmf: list[str] = []
        self.unknown: Counter[str] = Counter()
        self.stop_reason = "websocket closed without a stop event"

        self.call_id = ""
        self._stt_language = ""
        self._awaiting_mark: str | None = None
        self._listening_since = 0.0
        self._fallback_used = False
        self._echoes = 0
        self._next_level_log = LEVEL_LOG_EVERY_S
        self._queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ helpers

    def now(self) -> float:
        return time.monotonic() - self.t0

    def say(self, text: str) -> None:
        log.info("[%6.2f s] %s", self.now(), self.location.redact(text))

    def shown(self, transcript: str) -> str:
        """A caller's words as they may be logged or stored: the reply to the city question is
        never stored, and a word of it anywhere else is blanked."""
        return CITY_ANSWER if self.location.awaiting else repr(self.location.redact(transcript))

    def turn_context(self) -> str:
        """This moment, for the model: the time in India, the caller's city if they gave it,
        and whether the call's web searches are used up."""
        return "\n\n".join(note for note in (time_note(), self.location.prompt(), self.search.note()) if note)

    def spawn(self, coro, label: str) -> asyncio.Task:
        """Start a background task that reports its own failure.

        A bare create_task swallows exceptions until garbage collection. That hid an
        AttributeError in the hang-up path here, which looked exactly like the exit check
        never running.
        """
        task = asyncio.create_task(coro)

        def done(finished: asyncio.Task) -> None:
            if finished.cancelled():
                return
            if exc := finished.exception():
                self.errors.append(f"{label}: {type(exc).__name__}: {exc}")
                self.say(f"ERROR in {label}: {type(exc).__name__}: {exc}")
                log.exception("task %s failed", label, exc_info=exc)

        task.add_done_callback(done)
        self._tasks.append(task)
        return task

    @property
    def rate(self) -> int:
        return self.info.sample_rate if self.info else exotel.DEFAULT_SAMPLE_RATE

    def seconds(self, pcm_bytes: int) -> float:
        return pcm_bytes / 2 / self.rate

    # ------------------------------------------------------------- receive loop

    async def run(self) -> None:
        limit = self.telephony.start_timeout_s
        try:
            while True:
                if limit is None or self.info is not None:
                    message = await self.ws.receive()
                else:
                    # Counted from the connection, so other frames before "start" do not extend it.
                    try:
                        message = await asyncio.wait_for(self.ws.receive(), max(0.0, limit - self.now()))
                    except TimeoutError:
                        self.stop_reason = f"no start within {limit:g} s"
                        self.say(f"{self.telephony.label} sent no start within {limit:g} s; closing the socket")
                        return  # the caller of run() closes it, and the call stops counting as live
                if message["type"] == "websocket.disconnect":
                    self.say(f"websocket closed (code {message.get('code')})")
                    return
                raw = message.get("text")
                if raw is None:
                    self.say(f"binary frame of {len(message.get('bytes') or b'')} bytes ignored")
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    self.say(f"non-JSON frame ignored: {raw[:80]!r}")
                    continue
                if await self.dispatch(event):
                    return
        finally:
            await self.finish()

    async def dispatch(self, message: dict) -> bool:
        """One inbound frame. True when the provider has ended the stream."""
        event = self.telephony.parse(message)
        label = self.telephony.label
        if isinstance(event, telephony.CallStarted):
            await self.on_start(event)
        elif isinstance(event, telephony.Audio):
            self.on_media(event)
        elif isinstance(event, telephony.PlaybackDone):
            self.on_mark(event.name)
        elif isinstance(event, telephony.Digit):
            self.dtmf.append(event.digit)
            self.say(f"{label}: DTMF digit {event.digit!r}")
        elif isinstance(event, telephony.Stopped):
            self.stop_reason = event.reason
            self.say(f"{label}: stop, reason={self.stop_reason!r}")
            return True
        elif isinstance(event, telephony.Note):
            self.say(f"{label}: {event.text}")
            if event.problem:
                self.errors.append(f"{label}: {event.text}")
        else:
            if not self.unknown[event.kind]:
                self.say(f"unrecognised event {event.kind!r}, keys {list(event.keys)}")
            self.unknown[event.kind] += 1
        return False

    async def on_start(self, started: telephony.CallStarted) -> None:
        self.info = i = started
        self.say(f"{self.telephony.label}: start  {i.summary}")
        for line in i.details:
            self.say(line)

        self.call_id = i.call_id or i.stream_id or f"call-{int(time.time())}"
        # callee is the dialled number: what routing to a business will key on.
        bus.call_started(self.call_id, source=f"{self.telephony.source} ({self.mode})",
                         caller=i.from_number, callee=i.to_number)
        self.detector = UtteranceDetector(i.sample_rate)
        self.chunk_bytes = self.telephony.chunker(i.sample_rate).chunk_bytes
        self.spawn(self._send_loop(), "sender")
        if self.mode in ("transcribe", "agent"):
            self.spawn(self._transcribe_loop(), "stt")
        if self.mode == "agent":
            from voice_agent.tts_backend import make_tts

            settings = load_settings()  # API keys only; everything else is the employee's
            self.facts = self.employee.facts
            self.llm = GroqLLM(settings.groq_api_key, max_tokens=PHONE_MAX_TOKENS)
            self.conversation = Conversation(system_prompt=self.employee.system_prompt)
            # The employee's TTS (Cartesia, or Sarvam Bulbul) synthesizes at the line's own
            # rate, so nothing is resampled on the way out either: 8 kHz in from Exotel, 8 kHz
            # to Sarvam STT, 8 kHz back out.
            self.tts = make_tts(settings, sample_rate=i.sample_rate, voice=self.employee.voice)
            await self.tts.__aenter__()
            self.search = CallSearch(search_provider(settings.tavily_api_key))
            self.say(f"pipeline: Sarvam -> Groq {self.llm.model} -> {self.tts.label} @ {i.sample_rate} Hz; "
                     + (f"web search: {self.search.provider.name}, at most {self.search.limit} per call"
                        if self.search.configured else "web search: off (no TAVILY_API_KEY)"))

        prompt = resample_pcm(self._prompt_24k, PROMPT_RATE, i.sample_rate)
        self.play("prompt", prompt)
        if self.mode == "agent" and self._nudge_24k:
            self.spawn(self.watch_silence(), "silence watchdog")

    def on_media(self, audio: telephony.Audio) -> None:
        if self.info is None:
            if not self.in_events:
                self.say("media arrived before start; ignoring until start")
            self.in_events += 1
            return

        pcm = audio.pcm
        arrived = self.now()
        if self.first_media_at is None:
            self.first_media_at = arrived
            self.say(f"first inbound audio: {len(pcm)} bytes, chunk={audio.chunk!r}, "
                     f"timestamp={audio.timestamp!r}")
        else:
            self.gaps.append((arrived - self.last_media_at, arrived,
                              str(audio.chunk), str(audio.timestamp)))
        self.last_media_at = arrived

        # Exotel and Vobiz both stamp each chunk with its position in the call's audio, in ms.
        # If those stay contiguous across a delivery gap, nothing was lost and something
        # merely buffered; if they jump, audio really went missing.
        try:
            stamp = int(audio.timestamp)
        except (TypeError, ValueError):
            stamp = None
        if stamp is not None:
            expected = len(pcm) // 2 * 1000 // self.rate
            if self.last_stamp is not None and abs(stamp - self.last_stamp - expected) > 1:
                self.stamp_jumps += 1
            self.last_stamp = stamp

        self.in_events += 1
        self.in_sizes[len(pcm)] += 1
        self.in_peak_rms = max(self.in_peak_rms, rms(pcm))
        self.inbound.extend(pcm)

        if self.mode in ("transcribe", "agent"):
            # While our own prompt is playing, feed Sarvam silence instead of the line. The
            # caller's handset leaks our audio back (measured on the first real call), and
            # transcribing our own prompt as if the caller said it would poison the test.
            # Silence rather than nothing, so the STT stream does not idle out.
            self._stt_queue.put_nowait(pcm if self.state == "listening" else bytes(len(pcm)))
            return

        if self.state != "listening":
            return

        utterance = self.detector.feed(pcm)
        if arrived >= self._next_level_log:
            self._next_level_log = arrived + LEVEL_LOG_EVERY_S
            self.say(f"   level: peak RMS {self.detector.peak_rms:6.0f}, threshold {self.detector.threshold:5.0f}"
                     f"{'  (speech)' if self.detector.in_speech else ''}")

        if utterance:
            self._echoes += 1
            self.say(f"heard {self.seconds(len(utterance)):.2f} s of speech -> playing it back")
            self.play(f"echo-{self._echoes}", utterance)
        elif (not self._fallback_used and not self.detector.in_speech
              and arrived - self._listening_since > LISTEN_FALLBACK_S):
            self._fallback_used = True
            self._echoes += 1
            self.say(f"nothing crossed the speech threshold in {LISTEN_FALLBACK_S:.0f} s "
                     f"(peak RMS {self.detector.peak_rms:.0f}, threshold {self.detector.threshold:.0f}); "
                     f"playing back the last {FALLBACK_ECHO_MS / 1000:.0f} s anyway, once")
            self.play(f"echo-{self._echoes}-fallback", self.detector.recent())

    async def watch_silence(self) -> None:
        """Speak up when the caller has gone quiet, rather than leaving dead air."""
        while True:
            await asyncio.sleep(0.5)
            busy = (self.state != "listening" or self._speech_started is not None
                    or (self._turn_task is not None and not self._turn_task.done()))
            if busy:
                continue
            quiet_for = self.now() - max(self._listening_since, self._last_speech_end or 0.0)
            if quiet_for < NUDGE_AFTER_S:
                continue
            if self._nudges < NUDGES_BEFORE_GOODBYE:
                self._nudges += 1
                self.say(f"nobody has said anything for {quiet_for:.0f} s -> asking if the caller "
                         f"is there ({self._nudges} of {NUDGES_BEFORE_GOODBYE})")
                nudge = self._nudges_24k.get(self.languages.language, self._nudge_24k)
                self.play(f"nudge-{self._nudges}", resample_pcm(nudge, PROMPT_RATE, self.rate))
                continue
            voice = self.employee.voice.backend
            clip = (goodbye_at(self.languages.language, self.rate, voice)
                    or goodbye_at(FALLBACK_LANGUAGE, self.rate, voice))
            self.say(f"still nothing after {self._nudges} nudges -> "
                     + ("saying goodbye and ending the call" if clip else "ending the call"))
            if clip is None:
                await self.close_stream()
            else:
                self._hang_up_after = "goodbye"
                self.play("goodbye", clip)
            return

    def on_mark(self, name: str) -> None:
        """Exotel echoed a mark, or Vobiz reported a checkpoint played (playedStream)."""
        sent = self.marks_sent.get(name)
        now = self.now()
        self.marks_back[name] = now
        label, word = self.telephony.label, self.telephony.marker_word
        if sent:
            sent_at, ends_at = sent
            self.say(f"{label}: {word} {name!r} back {now - sent_at:.2f} s after sending it "
                     f"({now - ends_at:+.2f} s vs. when playback should have finished)")
        else:
            self.say(f"{label}: {word} {name!r} (not one we sent)")
        if name == self._awaiting_mark:
            if self.mode == "agent":
                self.finish_turn(name)
            if self._hang_up_after == name:
                self.spawn(self.close_stream(), "close")
                return
            self.listen()

    # ---------------------------------------------------------------- playback

    def play(self, name: str, pcm: bytes) -> None:
        async def once():
            yield pcm

        self.play_stream(name, once())

    def play_stream(self, name: str, source) -> None:
        """Queue audio that may still be being generated, so the caller hears the first
        words while the rest is still coming back from Cartesia."""
        self.state = "playing"
        self._awaiting_mark = name
        self._queue.put_nowait((name, source))

    def listen(self) -> None:
        self.state = "listening"
        self._awaiting_mark = None
        self.detector.reset()
        self._listening_since = self.now()
        self.say("listening: say something, then pause")

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            name, source = await self._queue.get()
            chunker = self.telephony.chunker(self.rate)
            per_chunk = self.seconds(chunker.chunk_bytes)
            sent = 0

            async def send(chunk: bytes) -> None:
                nonlocal sent
                if not sent:
                    self.first_audio_out = self.now()
                # Keep SEND_LEAD_S queued at the provider, no more; if the TTS is slower than
                # real time there is nothing to wait for and the chunk goes straight out.
                # Counted from the provider's playback clock, not from the first chunk: a
                # reply with a gap in it (a web search, a Groq retry) used to be sent in one
                # burst after the gap and timed as if it had played without one, so on 5 Dec
                # the agent went back to listening 2 s before reply-7 had finished.
                delay = self._play_until - SEND_LEAD_S - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                await self.ws.send_text(self.telephony.play_audio(chunk))
                self._play_until = max(self._play_until, loop.time()) + per_chunk
                self.outbound.extend(chunk)
                self.out_chunks += 1
                sent += 1

            try:
                async with aclosing(source):
                    async for pcm in source:
                        for chunk in chunker.feed(pcm):
                            await send(chunk)
                if tail := chunker.flush():
                    await send(tail)
            except Exception as exc:  # noqa: BLE001 - one bad reply must not drop the call
                self.say(f"ERROR while producing {name!r}: {type(exc).__name__}: {exc}")
                self.errors.append(f"{name}: {type(exc).__name__}: {exc}")

            await self.ws.send_text(self.telephony.playback_marker(name))
            duration = sent * per_chunk
            remaining = max(0.0, self._play_until - loop.time())
            self.marks_sent[name] = (self.now(), self.now() + remaining)
            self.playbacks.append((name, duration))
            self.say(f"sent {name!r}: {duration:.2f} s in {sent} x {chunker.chunk_bytes}-byte chunks, "
                     f"then {self.telephony.marker_word}")
            self.spawn(self._mark_fallback(name, remaining + MARK_GRACE_S), f"mark-fallback {name}")

    async def _mark_fallback(self, name: str, after: float) -> None:
        await asyncio.sleep(after)
        if self._awaiting_mark == name:
            self.say(f"no mark back for {name!r} within {after:.1f} s; carrying on anyway")
            if self.mode == "agent":
                self.finish_turn(name)
            if self._hang_up_after == name:
                await self.close_stream()
                return
            self.listen()

    # --------------------------------------------------------------------- stt

    async def _transcribe_loop(self) -> None:
        """Stream the caller's audio to Sarvam at the phone's own 8 kHz. No conversion:
        Sarvam accepts 8 kHz, and upsampling a phone line invents nothing."""
        from voice_agent.stt import SarvamSTT

        settings = load_settings()
        stt = SarvamSTT(settings.sarvam_api_key, sample_rate=self.rate,
                        silence_duration_ms=SILENCE_DURATION_MS)
        self.say(f"STT: Sarvam {stt.model}, {self.rate} Hz, silence_duration_ms={SILENCE_DURATION_MS}")

        async def audio():
            while True:
                chunk = await self._stt_queue.get()
                if chunk is None:
                    return
                yield chunk

        try:
            async for event in stt.stream(audio()):
                self.on_stt_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a dead STT must not kill the call we are measuring
            self.stt_error = f"{type(exc).__name__}: {exc}"
            self.say(f"STT ERROR: {self.stt_error}")

    def on_stt_event(self, event) -> None:
        now = self.now()
        if event.kind == "speech_start":
            self._speech_started = now
            self.say("STT: speech started (Sarvam VAD)")
        elif event.kind == "speech_end":
            began = self._speech_started if self._speech_started is not None else now
            self.speech_spans.append((began, now))
            self._speech_started = None
            self._last_speech_end = now
            self.say(f"STT: end of speech after {now - began:.2f} s of speech (Sarvam VAD)")
        elif event.kind == "final":
            gap = f", {now - self.finals[-1][0]:.2f} s after the previous one" if self.finals else ""
            settled = self.languages.observe(event.language, event.text)
            self.finals.append((now, event.text, event.language or ""))
            label = f"{event.language}"
            if base_language(event.language) != settled:
                label += f" -> answering in {settled}"
            self.say(f"STT FINAL #{len(self.finals)} [{label}]{gap}: {self.shown(event.text)}")
            self._stt_language = event.language or ""
            self._nudges = 0  # the caller is there after all
            if self.mode == "agent":
                self.start_turn(event.text, settled, now)
        elif event.kind == "partial" and now - self._last_partial_log > 1.0:
            self._last_partial_log = now
            self.say(f"STT partial: {self.shown(event.text)}")

    # ------------------------------------------------------------------- agent

    def start_turn(self, transcript: str, language: str, at: float) -> None:
        """One caller utterance -> one spoken reply. Runs as its own task so the websocket
        keeps reading while Groq and Cartesia work."""
        transcript = transcript.strip()
        if not transcript:
            return
        if self.state != "listening":
            self.say(f"   (heard while the agent was speaking, ignored): {self.shown(transcript)}")
            return
        if self._turn_task and not self._turn_task.done():
            self.say(f"   (a turn is already running, ignored): {self.shown(transcript)}")
            return
        # Right after the agent asked which city the caller is in, these words are the answer.
        city_answer = self.location.take_answer(transcript)
        self._turn_task = self.spawn(self.run_turn(transcript, language, at, city_answer),
                                     f"turn {self._turn_count + 1}")

    async def run_turn(self, transcript: str, language: str, at: float, city_answer: bool = False) -> None:
        self._turn_count += 1
        n = self._turn_count
        name = f"reply-{n}"
        marks = {"transcript": at, "speech_end": self._last_speech_end}

        # The exit check runs here, before any LLM call: hanging up is decided by code,
        # not by asking the model whether the caller meant goodbye.
        match = detect_exit_intent(transcript)
        verdict = (f"matched {match.phrase!r} ({match.tier}, {match.language or 'any language'})" if match
                   else "no end-call phrase -> continuing to LLM")
        self.exit_checks.append(verdict)
        self.say(f"exit-intent check (runs before the LLM): {verdict}")
        bus.turn_started(self.call_id, n,
                         transcript=CITY_ANSWER if city_answer else self.location.redact(transcript),
                         stt_language=self._stt_language, language=language,
                         guards=[f"exit intent {verdict}"] if match else [])
        if match:
            bus.turn_update(self.call_id, n, reply="(cached goodbye clip)", no_llm=True)
            await self.hang_up(transcript, match, language)
            return

        # What the agent is allowed to state as fact for this question, and the rule that it
        # must admit a gap rather than invent one (voice_agent/facts.py).
        hits = self.facts.given(transcript)
        # A match made only by words of the caller's city would give the city away.
        matched = [h for h in hits if h.score and any(not self.location.is_secret(w) for w in h.matched)]
        self.say(f"facts: {len(hits)} given to the model, {len(matched)} of "
                 f"{len(self.facts.facts)} matched by keyword"
                 + (": " + ", ".join(f"{h.fact.topic} ({h.score:g})" for h in matched) if matched else ""))
        bus.turn_update(self.call_id, n, facts=[self.stored_hit(h) for h in hits])

        # These go on this request only; they are not part of the call's memory. The search
        # tool is offered while this call has searches left (voice_agent/search.py).
        tools = self.search.tools()
        messages = self.conversation.messages(transcript) + turn_instructions(
            self.facts, hits, language, self.employee.languages, self.turn_context())
        self.say(f"LLM request: {self.conversation.turns} earlier turns of this call in context "
                 f"(~{self.conversation.history_tokens} tokens)"
                 + (f"; web search offered ({self.search.left} left in this call)" if tools else ""))

        raw: list[str] = []
        spoken: list[str] = []
        cleaners: list[tuple[ReplyFilter, bool]] = []  # per LLM request: its filter, and whether it hit the token cap
        searched: list[SearchOutcome] = []

        async def reply_text(request: list[dict]):
            """One LLM request's reply, cleaned, as it streams. A turn that searches makes two."""
            reply_filter = ReplyFilter(max_tokens=self.llm.max_tokens, max_sentences=PHONE_MAX_SENTENCES,
                                       soft_max_chars=PHONE_SOFT_MAX_CHARS,
                                       replacements=english_fallbacks(language))
            got: list[str] = []
            async with aclosing(self.llm.stream_reply(request, tools=tools)) as deltas:
                async for delta in deltas:
                    if "llm_first" not in marks:
                        marks["llm_first"] = self.now()
                    got.append(delta)
                    if ready := reply_filter.feed(delta):
                        spoken.append(ready)
                        yield ready
                    if reply_filter.capped:
                        break  # closing the stream stops Groq generating what will not be spoken
            truncated = self.llm.last_finish_reason == "length"
            if tail := reply_filter.finish(truncated=truncated):
                spoken.append(tail)
                yield tail
            raw.extend(got)
            cleaners.append((reply_filter, truncated))
            whole = "".join(got).strip()
            if whole or not self.llm.last_tool_calls:
                self.say(f"LLM reply (raw): {whole!r}")
            if reply_filter.capped:
                cut = reply_filter.cut_text.strip()
                self.say(f"reply reached the length limit ({PHONE_MAX_SENTENCES} sentences or "
                         f"{PHONE_SOFT_MAX_CHARS} characters) and the LLM was stopped there"
                         + (f"; not spoken: {cut!r}" if cut else ""))
            if reply_filter.dropped_reasoning:
                self.say(f"LEAKED REASONING cut out, not spoken: {reply_filter.dropped_reasoning!r}")
            if reply_filter.dropped_repeat:
                self.say(f"REPEATED SENTENCE cut out, not spoken: {reply_filter.dropped_repeat!r}")
            if reply_filter.replaced:
                self.say(f"ENGLISH FIXED LINE swapped for the {language} one: {reply_filter.replaced!r}")

        async def audio():
            async for pcm in self.speak(reply_text(messages), language, marks):
                yield pcm
            calls = self.llm.last_tool_calls if tools else []
            if calls:
                async for pcm in self.search_and_answer(calls[0], messages, language, marks, reply_text,
                                                        spoken, raw, searched):
                    yield pcm

            said, whole = "".join(spoken).strip(), "".join(raw).strip()
            if said != whole:
                note = ("hit the token cap, trimmed to the last complete sentence; "
                        if any(truncated for _, truncated in cleaners) else "")
                self.say(f"text actually sent to TTS (cleaned): {note}{said!r}")
            used = self.facts.used(hits, said, transcript)
            if hits:
                self.say(f"facts used in the reply: {', '.join(used) if used else 'none'}")
            bus.turn_update(self.call_id, n, reply=self.location.redact(said), raw=self.location.redact(whole),
                            used=used,
                            guards=self.guards(said, cleaners, hits, used, language,
                                               self.facts.undecidable(hits, said, transcript), searched))
            if self.location.note_reply(said):
                self.say("the agent asked which city the caller is in: the answer will not be logged or stored")

        marks["name"] = name
        marks["transcript_text"] = transcript
        marks["spoken"] = spoken
        self._turns[name] = marks
        self.first_audio_out = None
        self.play_stream(name, audio())

    async def speak(self, text, language: str, marks: dict, mark: str = "tts_first"):
        """Speak a text stream; nothing at all if it has no text.

        Waits for the first words before choosing the voice's language: if the model answered
        in another language (usually because the caller asked it to), speak that one rather
        than reading Tamil text with a Telugu voice."""
        first = await anext(text, None)
        if first is None:
            return
        speak_in = voice_language(first, language, self.employee.languages)
        if speak_in != language:
            self.say(f"TTS: the reply is in {speak_in}, not {language}; speaking it as {speak_in}")
            marks["spoken_language"] = speak_in

        async def whole():
            yield first
            async for piece in text:
                yield piece

        async with aclosing(self.tts.synthesize_stream(whole(), language=speak_in)) as chunks:
            async for chunk in chunks:
                if mark not in marks:
                    marks[mark] = self.now()
                yield chunk
        if removed := getattr(self.tts, "last_silence_removed_ms", 0):
            self.say(f"TTS: cut {removed} ms of dead air and over-long pauses from {marks.get('name', 'a reply')}")

    async def search_and_answer(self, call: ToolCall, messages: list[dict], language: str, marks: dict,
                                reply_text, spoken: list[str], raw: list[str], searched: list[SearchOutcome]):
        """The model asked for a web search. A short filler line plays while it runs (at most
        search.TIMEOUT_S), the answer is prepared while the filler is still playing, and a
        search that fails or times out is answered with SEARCH_FAILED. One search per turn.
        The query is never logged: it can name the caller's city."""
        marks["search_asked"] = self.now()
        query = str(call.args().get("query") or "") if call.name == TOOL_NAME else ""
        search = asyncio.create_task(self.search.run(query))
        self.say(f"web search requested ({self.search.used} of {self.search.limit} in this call; "
                 f"the query is not logged)")
        filler = b""
        if not "".join(spoken).strip():  # the model said nothing first: tell the caller to hold on
            line = SEARCH_FILLER.get(language, SEARCH_FILLER["en"])
            spoken.append(line + " ")
            filler = b"".join([pcm async for pcm in self.speak(_one(line), language, marks, "filler_audio")])
        answer: asyncio.Queue = asyncio.Queue()
        producer = asyncio.create_task(_drain(
            self.answer_from(search, call, "".join(raw).strip(), messages, language, marks, reply_text,
                             spoken, searched), answer))
        try:
            if filler:
                yield filler
            while (item := await answer.get()) is not _END:
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            for task in (producer, search):
                task.cancel()

    async def answer_from(self, search: asyncio.Task, call: ToolCall, said_before: str, messages: list[dict],
                          language: str, marks: dict, reply_text, spoken: list[str],
                          searched: list[SearchOutcome]):
        """The spoken answer to a search: from its results, or SEARCH_FAILED."""
        outcome = await search
        marks["search_done"] = self.now()
        searched.append(outcome)
        self.say(f"web search: {outcome.summary()}")
        if outcome.ok:
            before = len(spoken)
            async for pcm in self.speak(reply_text(messages + tool_messages(call, outcome, said_before)),
                                        language, marks):
                yield pcm
            if self.llm.last_tool_calls:
                self.say("the model asked for another search in the same turn; not run (one per turn)")
            if "".join(spoken[before:]).strip():
                return
            self.say("no answer came back after the search; saying the fallback line")
        line = SEARCH_FAILED.get(language, SEARCH_FAILED["en"])
        spoken.append(line)
        async for pcm in self.speak(_one(line), language, marks):
            yield pcm

    def stored_hit(self, hit) -> dict:
        """A fact the model was given, for the dashboard, without any word of the caller's city."""
        record = hit.as_dict()
        kept = [w for w in record["matched"] if not self.location.is_secret(w)]
        if record["matched"] and not kept:
            record["score"] = 0  # matched only by the city: show it as not matched at all
        record["matched"] = kept
        return record

    def guards(self, said: str, cleaners, hits, used, language: str = "", undecidable: bool = False,
               searched=()) -> list[str]:
        """Which checks fired on this reply, in the words the dashboard shows. `cleaners` holds
        (ReplyFilter, hit the token cap) for each LLM request of the turn."""
        guards = []
        spoken_in = script_of(said)
        if language and said.strip() and spoken_in != language:
            guards.append(f"language drift: answered in {spoken_in}, not {language}")
        filters = [f for f, _ in cleaners]
        if any(f.dropped_reasoning for f in filters):
            guards.append("sanitizer: cut leaked reasoning")
        if any(f.dropped_repeat for f in filters):
            guards.append("sanitizer: cut a repeated sentence")
        if any(f.replaced for f in filters):
            guards.append(f"language drift: English fixed line swapped for the {language} one")
        if any(f.stripped_markdown for f in filters):
            guards.append("sanitizer: stripped markdown")
        if any(f.capped for f in filters):
            guards.append(f"length cap: stopped at {PHONE_MAX_SENTENCES} sentences")
        if any(truncated for _, truncated in cleaners):
            guards.append("token cap: trimmed to a whole sentence")
        for outcome in searched:
            guards.append(f"web search: {outcome.summary()}")
        low = said.lower()
        if any(p in low for p in REFUSALS):
            guards.append("capability refusal")
        if any(p in low for p in NO_FACT):
            guards.append("said it doesn't have that fact")
        elif any(outcome.ok for outcome in searched):
            pass  # stated from this turn's search results, not invented
        elif kind := claim_kind(said, used, undecidable):
            # The ones to search the history by: something stated as true with no fact behind
            # it, whether it is a price or "there are no beaches in Hyderabad".
            guards.append(kind if not undecidable
                          else f"{kind} ({script_of(said)} reply, facts in another script)")
        elif undecidable:
            # Honest about the blind spot rather than accusing the reply of inventing things.
            guards.append(f"cannot tell which fact was used ({script_of(said)} reply, English facts)")
        elif hits and not used:
            guards.append("facts given but none used")
        return guards

    def finish_turn(self, name: str) -> None:
        """Called when Exotel confirms the reply finished playing."""
        marks = self._turns.pop(name, None)
        if not marks:
            return
        said = "".join(marks["spoken"]).strip()
        if said:
            self.conversation.record(marks["transcript_text"], said)
        first_out = self.first_audio_out
        rows = []
        if marks.get("speech_end") is not None:
            rows.append((f"waiting for end of speech (Sarvam VAD, {SILENCE_DURATION_MS} ms)", None))
            rows.append(("STT: end of speech -> final transcript",
                         marks["transcript"] - marks["speech_end"]))
        searched = "search_asked" in marks
        if searched:
            # The caller hears the filler while the search runs, so the rows overlap.
            rows.append(("LLM: transcript -> web search asked for", marks["search_asked"] - marks["transcript"]))
            if "filler_audio" in marks:
                rows.append(("TTS: search asked for -> filler audio", marks["filler_audio"] - marks["search_asked"]))
            if "search_done" in marks:
                rows.append(("web search (the filler plays meanwhile)", marks["search_done"] - marks["search_asked"]))
                if marks.get("llm_first", 0) > marks["search_done"]:
                    rows.append(("LLM: search results -> first token", marks["llm_first"] - marks["search_done"]))
        elif "llm_first" in marks:
            rows.append(("LLM: transcript -> first token", marks["llm_first"] - marks["transcript"]))
        if "tts_first" in marks and "llm_first" in marks and marks["tts_first"] > marks["llm_first"]:
            rows.append(("TTS: first token -> first audio", marks["tts_first"] - marks["llm_first"]))
        heard_first = marks.get("filler_audio", marks.get("tts_first"))
        if first_out is not None and heard_first is not None:
            rows.append((f"first audio chunk -> sent to {self.telephony.label}", first_out - heard_first))
        timings = {label: seconds * 1000 for label, seconds in rows if seconds is not None}
        if searched and first_out is not None:
            # Until the caller hears something, which here is the filler.
            total = (first_out - marks["transcript"]) * 1000 + timings.get("STT: end of speech -> final transcript", 0)
        else:
            total = sum(timings.values()) if timings else None
        bus.turn_update(self.call_id, int(name.rsplit("-", 1)[-1]) if name[-1].isdigit() else 0,
                        timings={"stt_ms": timings.get("STT: end of speech -> final transcript"),
                                 "llm_first_ms": timings.get("LLM: transcript -> first token"),
                                 "tts_first_ms": timings.get("TTS: first token -> first audio"),
                                 "search_ms": timings.get("web search (the filler plays meanwhile)"),
                                 "total_ms": total},
)
        lines = [f"turn {name} latency"]
        for label, seconds in rows:
            lines.append(f"    {label:<48s}{'' if seconds is None else f'{seconds * 1000:6.0f} ms'}")
        if first_out is not None and marks.get("speech_end") is not None:
            # Sarvam reports end of speech only after SILENCE_DURATION_MS of quiet, so the
            # caller actually stopped that much earlier. An earlier version of this line
            # measured from the VAD event and called it "caller stopped", understating the
            # real wait by ~0.7-0.9 s (checked against the recording on the first call).
            after_vad = first_out - marks["speech_end"]
            estimated = after_vad + SILENCE_DURATION_MS / 1000
            lines.append(f"    {'-' * 54}")
            lines.append(f"    {'Sarvam end-of-speech -> reply audio on the wire':<48s}{after_vad * 1000:6.0f} ms")
            lines.append(f"    {'caller went quiet -> reply audio (est., +VAD wait)':<48s}{estimated * 1000:6.0f} ms"
                         f"  (+ {self.telephony.label} and the phone network)")
        self.say("\n".join(lines))

    async def hang_up(self, transcript: str, match, language: str) -> None:
        """Play a cached goodbye in the caller's language, then close the stream."""
        clip_language = pick_language(language, match.language)
        voice = self.employee.voice.backend
        clip = goodbye_at(clip_language, self.rate, voice)
        if clip is None and clip_language != FALLBACK_LANGUAGE:
            # e.g. the Cartesia voice has no Tamil clip yet: a goodbye in English beats silence
            self.say(f"no {clip_language!r} goodbye clip for this voice; playing the English one")
            clip_language, clip = FALLBACK_LANGUAGE, goodbye_at(FALLBACK_LANGUAGE, self.rate, voice)
        if clip is None:
            self.say(f"no goodbye clip for {clip_language!r}; closing without one")
            await self.close_stream()
            return
        self.say(f"caller asked to end the call -> playing the cached {clip_language} goodbye "
                 f"({len(clip) / 2 / self.rate:.2f} s), no LLM or TTS in this path")
        self._hang_up_after = "goodbye"
        self.play("goodbye", clip)

    async def close_stream(self) -> None:
        self.say(f"closing the stream; {self.telephony.label} will end the call")
        for message in self.telephony.hang_up():  # Vobiz: "stop"; Exotel: nothing
            with suppress(Exception):
                await self.ws.send_text(message)
        with suppress(Exception):
            await self.ws.close()

    # ---------------------------------------------------------------- teardown

    async def finish(self) -> None:
        if self.call_id:
            bus.call_ended(self.call_id, self.stop_reason)
        self._stt_queue.put_nowait(None)
        if self._turn_task and not self._turn_task.done():
            self._turn_task.cancel()
        if self.llm is not None:
            with suppress(Exception):
                await self.llm.aclose()
        if self.tts is not None:
            with suppress(Exception):
                await self.tts.__aexit__(None, None, None)
        with suppress(Exception):
            await self.search.aclose()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        self.write_recordings()
        self.summarize()

    def write_recordings(self) -> None:
        if not (self.inbound or self.outbound):
            return
        folder = RECORDINGS_ROOT / self.telephony.name
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{datetime.now():%Y%m%d-%H%M%S}_{self.info.call_id if self.info else 'unknown'}"
        for suffix, pcm in (("in", self.inbound), ("out", self.outbound)):
            path = folder / f"{stem}_{suffix}.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(bytes(pcm))
            self.say(f"wrote {path.relative_to(ROOT)} ({self.seconds(len(pcm)):.1f} s)")

    def gap_report(self) -> str:
        """Delivery jitter: how late each media event was compared with the one before."""
        if not self.gaps:
            return "none"
        sizes = np.array([gap for gap, *_ in self.gaps]) * 1000
        worst = sorted(self.gaps, reverse=True)[:3]
        detail = ", ".join(f"{gap * 1000:.0f} ms at {at:.1f} s (chunk {chunk})" for gap, at, chunk, _ in worst)
        return (f"p50 {np.percentile(sizes, 50):.0f} / p90 {np.percentile(sizes, 90):.0f} / "
                f"p99 {np.percentile(sizes, 99):.0f} / max {sizes.max():.0f} ms; "
                f"{int((sizes > 100).sum())} over 100 ms. Worst: {detail}")

    def summarize(self) -> None:
        lines = [f"call summary: {self.now():.1f} s, stop reason {self.stop_reason!r}"]
        if self.info:
            lines.append(f"  call      {self.info.call_id}  {self.info.from_number} -> {self.info.to_number}  "
                         f"@ {self.info.sample_rate} Hz")
        if self.in_events and self.first_media_at is not None:
            audio_s = self.seconds(len(self.inbound))
            wall_s = max(1e-6, self.last_media_at - self.first_media_at)
            sizes = ", ".join(f"{size} B x{count}" for size, count in self.in_sizes.most_common(4))
            lines += [
                f"  inbound   {self.in_events} media events, {audio_s:.1f} s of audio over {wall_s:.1f} s "
                f"of wall clock ({audio_s / wall_s:.2f}x real time)",
                f"            chunk sizes: {sizes}",
                f"            arrival gaps: {self.gap_report()}",
                f"            audio timeline: {self.stamp_jumps} discontinuities in {self.telephony.label}'s "
                f"chunk timestamps ({'no audio lost' if not self.stamp_jumps else 'AUDIO MISSING'})",
                f"            peak chunk RMS {self.in_peak_rms:.0f} (whole call), "
                f"speech threshold {self.detector.threshold:.0f}",
            ]
        else:
            lines.append("  inbound   NO AUDIO RECEIVED")
        if self.playbacks:
            plays = ", ".join(f"{name} {seconds:.1f} s" for name, seconds in self.playbacks)
            lines.append(f"  outbound  {self.out_chunks} chunks of {self.chunk_bytes} B: {plays}")
        else:
            lines.append("  outbound  NOTHING SENT")
        lines.append(f"  marks     {len(self.marks_sent)} sent, "
                     f"{sum(1 for name in self.marks_sent if name in self.marks_back)} came back")
        if self.mode == "transcribe":
            if self.stt_error:
                lines.append(f"  stt       FAILED: {self.stt_error}")
            lines.append(f"  stt       {len(self.finals)} final transcript(s), "
                         f"{len(self.speech_spans)} speech span(s) per Sarvam's VAD")
            for n, (at, text, language) in enumerate(self.finals, 1):
                lines.append(f"      #{n} at {at:6.2f} s [{language}] {text!r}")
        if self.mode == "agent":
            lines.append(f"  memory    {self.conversation.turns} exchange(s) kept "
                         f"(~{self.conversation.history_tokens} tokens)"
                         + (f", {self.conversation.dropped} dropped" if self.conversation.dropped else ""))
            lines.append(f"  exit      {len(self.exit_checks)} check(s) before any LLM call: "
                         + "; ".join(self.exit_checks[-3:]))
            lines.append(f"  search    {self.search.used} of {self.search.limit} web search(es) used"
                         if self.search.configured else "  search    off (no TAVILY_API_KEY)")
            if self.location.asked:
                lines.append("  city      asked for; the answer was kept in this call's memory only")
        if self.errors:
            lines.append(f"  ERRORS    {len(self.errors)}: " + "; ".join(self.errors[:3]))
        if self.languages.ignored:
            lines.append(f"  language  settled on {self.languages.language!r}; "
                         f"{len(self.languages.ignored)} label(s) overruled: "
                         + ", ".join(f"{code} on {text[:24]!r}" for code, text in self.languages.ignored[:5]))
        if self.dtmf:
            lines.append(f"  dtmf      {' '.join(self.dtmf)}")
        if self.unknown:
            lines.append(f"  unknown   {dict(self.unknown)}")
        log.info(self.location.redact("\n".join(lines)))


# ---------------------------------------------------------------------- prompt


def load_or_make_clip(path: Path, text: str, voice: VoiceConfig) -> bytes:
    """A fixed line in `voice`, synthesized once and cached at `path`, like the goodbye clips
    (and next to them: voice_agent/assets/, or assets/sarvam/ for Bulbul).

    If the TTS is unavailable, a two-tone chime stands in, so the test still proves that
    audio reaches the caller.
    """
    if path.exists():
        with wave.open(str(path), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, PROMPT_RATE):
                log.info("prompt: %s (%.1f s)", path.relative_to(ROOT), w.getnframes() / PROMPT_RATE)
                return w.readframes(w.getnframes())
        log.warning("%s is not 16-bit mono %d Hz; regenerating", path.name, PROMPT_RATE)

    try:
        pcm = asyncio.run(_synthesize_prompt(text, voice))
    except Exception as exc:  # the test must not depend on Cartesia being up
        log.warning("could not synthesize the prompt (%s); using a chime instead", exc)
        t = np.arange(int(PROMPT_RATE * 0.25)) / PROMPT_RATE
        envelope = np.minimum(1, np.minimum(t, t[::-1]) * 40)
        beep = lambda f: np.rint(9000 * envelope * np.sin(2 * np.pi * f * t)).astype("<i2").tobytes()
        return beep(660) + bytes(2 * PROMPT_RATE // 10) + beep(880)

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(PROMPT_RATE)
        w.writeframes(pcm)
    log.info("synthesized and cached %s (%.1f s)", path.relative_to(ROOT), len(pcm) / 2 / PROMPT_RATE)
    return pcm


async def _synthesize_prompt(text: str, voice: VoiceConfig) -> bytes:
    from voice_agent.goodbye import _trim_silence
    from voice_agent.tts_backend import make_tts

    async with make_tts(load_settings(), sample_rate=PROMPT_RATE, voice=voice) as tts:
        pcm = b"".join([chunk async for chunk in tts.synthesize(text, language="en")])
    return _trim_silence(pcm, PROMPT_RATE)


# ------------------------------------------------------------------------- app


def caller_of(ws: WebSocket) -> str:
    """Who is connecting. Behind the tunnel, ws.client is Cloudflare, not the caller."""
    direct = f"{ws.client.host}:{ws.client.port}" if ws.client else "?"
    forwarded = ws.headers.get("cf-connecting-ip") or ws.headers.get("x-forwarded-for")
    return f"{forwarded} via {direct}" if forwarded else direct


def build_app(mode: str = "loopback") -> FastAPI:
    state: dict = {"last_stream_at": 0.0, "missed": 0, "live": 0}
    watchers: set[asyncio.Task] = set()  # keeps the lookup watchers alive until they finish

    async def expect_stream(call_sid: str, asked_at: float) -> None:
        await asyncio.sleep(LOOKUP_CONNECT_WINDOW_S)
        if state["last_stream_at"] >= asked_at:
            return
        state["missed"] += 1
        log.warning("MISSED CALL %s: Exotel was given the stream address %.0f s ago but never "
                    "connected, so the caller heard the call drop. The failure is between Exotel "
                    "and this server, not in the agent: a packet capture on 20 Sep showed nothing "
                    "at all arriving from their media servers (103.251.70.x).",
                    call_sid or "?", LOOKUP_CONNECT_WINDOW_S)
        if state["missed"] >= MISSED_BEFORE_ADVICE:
            log.error("%d calls in a row have been dropped this way. This is what fixed it on 20 Sep: "
                      "open the flow in Exotel, re-paste the same URL into the Voicebot applet "
                      "(./deploy.sh url) and save it. Exotel's media servers then connect again.",
                      state["missed"])

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = load_exotel_settings()
        # Either credential opens the socket: the Exotel API token (their documented
        # wss://key:token@host form) or a secret used only for this endpoint.
        accepted = [settings.api_token]
        if settings.stream_secret:
            accepted.append(settings.stream_secret)
        state["accepted"] = accepted
        state["vobiz_secret"] = load_vobiz_settings().stream_secret
        state["vobiz_pending"] = vobiz.PendingCalls()  # answer-webhook details until the stream connects
        # Who answers. One employee for every call today; routing by the dialled number will
        # pick one per call instead.
        settings = load_settings()
        employee = state["employee"] = default_employee(settings)
        voice = employee.voice
        if mode == "agent":
            prompt_clip, prompt_text = employee.greeting_clip, employee.greeting_text
        else:  # the test lines, in the same voice's clip folder
            prompt_clip, prompt_text = employee.clip_dir / PROMPTS[mode][0].name, PROMPTS[mode][1]
        state["prompt"] = await asyncio.to_thread(load_or_make_clip, prompt_clip, prompt_text, voice)
        state["nudge"] = (await asyncio.to_thread(load_or_make_clip, employee.nudge_clip, employee.nudge_text, voice)
                          if mode == "agent" else b"")
        nudges = state["nudges"] = {}
        for code in employee.languages if mode == "agent" else ():
            if code not in NUDGE_TEXTS:
                continue
            path = employee.nudge_clip_for(code)
            if path.exists():
                nudges[code] = await asyncio.to_thread(load_or_make_clip, path, NUDGE_TEXTS[code], voice)
            else:
                log.warning("no %s nudge clip for this voice; a quiet %s caller hears the English one "
                            "(run generate_goodbyes.py --missing)", code, code)
        from voice_agent.tts_backend import make_tts

        speaking, recorded = make_tts(settings, voice=voice).label, clips_voice(voice.backend)
        if recorded != speaking:
            log.warning("VOICE MISMATCH: replies use %s, but the greeting and goodbye clips were "
                        "recorded with %s. Run generate_goodbyes.py so the whole call is one voice.",
                        speaking, recorded or "an unrecorded voice")
        log.info("auth: %d credential(s) accepted, via Basic auth or ?token=", len(accepted))
        log.info("vobiz: %s", f"answer URL {VOBIZ_ANSWER_PATH}/<secret> enabled" if state["vobiz_secret"]
                 else "off (no VOBIZ_STREAM_SECRET); its endpoints refuse everything")
        yield

    app = FastAPI(lifespan=lifespan)
    mount_ops(app)  # the internal dashboard: /ops (not reachable from the internet, see README)

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True, "stream_path": STREAM_PATH}

    # Calls in progress, for ./deploy.sh: a restart drops every one of them, so it waits for
    # zero. Under /ops so Caddy keeps it off the internet, like the rest of the dashboard.
    @app.get("/ops/live", include_in_schema=False)
    async def live_calls() -> dict:
        return {"active_calls": state["live"]}

    async def handle(ws: WebSocket, path_token: str = "") -> None:
        reason = exotel.rejection_reason(
            ws.headers.get("authorization", ""),
            ws.query_params.get("token", "") or path_token,
            state["accepted"],
        )
        if reason:
            token = ws.query_params.get("token", "") or path_token
            log.warning("REJECTED websocket from %s to host %s: %s  (token: %s)  (user-agent %r)",
                        caller_of(ws), ws.headers.get("host"), reason,
                        exotel.describe_token(token, state["accepted"]), ws.headers.get("user-agent"))
            await ws.send_denial_response(
                Response(status_code=401, content=f"unauthorized: {reason}\n",
                         headers={"WWW-Authenticate": 'Basic realm="trana-agentstream"'})
            )
            return

        method = ("Basic auth" if ws.headers.get("authorization")
                  else "?token" if ws.query_params.get("token") else "secret in the path")
        query = {k: ("<redacted>" if k == "token" else v) for k, v in ws.query_params.items()}
        path = f"{STREAM_PATH}/<secret>" if path_token else ws.url.path  # the path can hold the secret
        log.info("incoming websocket %s from %s  authenticated by %s  query=%s  user-agent=%r",
                 path, caller_of(ws), method, query, ws.headers.get("user-agent"))

        state["last_stream_at"] = time.monotonic()
        state["missed"] = 0
        await run_call(ws, telephony.ExotelTelephony())

    async def run_call(ws: WebSocket, provider: telephony.Telephony) -> None:
        """An authenticated call, whichever provider it came through."""
        await ws.accept()
        state["live"] += 1
        try:
            await LoopbackCall(ws, state["prompt"], mode, state["nudge"], employee=state["employee"],
                               telephony=provider, nudges=state["nudges"]).run()
        finally:
            state["live"] -= 1
        with suppress(Exception):
            await ws.close()

    # Three ways to present the secret, because Exotel's handling of the applet URL is not
    # something we control: Basic auth from wss://user:secret@host/..., ?token=, or the
    # secret as the last path segment. All three are checked the same way.
    @app.websocket(STREAM_PATH)
    async def exotel_stream(ws: WebSocket) -> None:
        await handle(ws)

    @app.websocket(STREAM_PATH + "/{path_token}")
    async def exotel_stream_with_token(ws: WebSocket, path_token: str) -> None:
        await handle(ws, path_token)

    # Exotel's "dynamic endpoint" mode: the applet holds an https URL, and Exotel GETs it
    # before each call to ask which wss URL to connect to. That GET is plain HTTP, so it
    # shows whether Exotel can reach this host at all, separately from the websocket.
    @app.get(RESOLVE_PATH + "/{path_token}")
    async def resolve(path_token: str, request: Request) -> Response:
        who = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
        details = {k: v for k, v in request.query_params.items() if k != "token"}
        reason = exotel.rejection_reason("", path_token, state["accepted"])
        if reason:
            log.warning("REJECTED dynamic-endpoint lookup from %s to host %s: %s  (token: %s)  %s",
                        who, request.headers.get("host"), reason,
                        exotel.describe_token(path_token, state["accepted"]), details)
            return Response(status_code=401, content="unauthorized\n")
        # Normally the host Exotel asked for. STREAM_HOST overrides it, for when Exotel's media
        # servers cannot reach that name: on 20 Sep five calls in a row were dropped after this
        # lookup succeeded, with no websocket ever arriving. An IP needs no DNS on their side.
        host = (os.getenv("EXOTEL_STREAM_HOST") or "").strip() or request.headers.get("host", "")
        url = f"wss://{host}{STREAM_PATH}/{path_token}"
        log.info("dynamic endpoint: Exotel asked where to connect, from %s (user-agent %r)  %s -> "
                 "wss://%s%s/<secret>", who, request.headers.get("user-agent"), details, host, STREAM_PATH)
        task = asyncio.create_task(expect_stream(request.query_params.get("CallSid", ""), time.monotonic()))
        watchers.add(task)
        task.add_done_callback(watchers.discard)
        return Response(content=json.dumps({"url": url}), media_type="application/json")

    # Vobiz. Its answer URL (the application's, or answer_url on an outbound call) gets a
    # form with CallUUID, From, To, Direction; the XML reply opens the stream for the call.
    # The secret is the last path segment of both, compared in constant time.
    def vobiz_refusal(token: str) -> str | None:
        if not state["vobiz_secret"]:
            return "VOBIZ_STREAM_SECRET is not set"
        return None if vobiz.secret_matches(token, state["vobiz_secret"]) else "secret in the path did not match"

    @app.api_route(VOBIZ_ANSWER_PATH + "/{path_token}", methods=["GET", "POST"])
    async def vobiz_answer(path_token: str, request: Request) -> Response:
        who = request.client.host if request.client else "?"
        if reason := vobiz_refusal(path_token):
            log.warning("REJECTED Vobiz answer webhook from %s to host %s: %s  (token: %s)",
                        who, request.headers.get("host"), reason,
                        exotel.describe_token(path_token, [state["vobiz_secret"]]))
            return Response(status_code=401, content="unauthorized\n")
        # Form-encoded per Vobiz's docs, read here without python-multipart. A GET (if the
        # answer method is set to GET) carries the same fields in the query string.
        fields = dict(request.query_params)
        if request.method == "POST":
            fields.update(parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True))
        try:
            call = vobiz.parse_call_request(fields)
        except vobiz.VobizProtocolError as exc:
            log.warning("Vobiz answer webhook from %s refused: %s", who, exc)
            return Response(status_code=400, content="no CallUUID\n")
        state["vobiz_pending"].add(call)
        host = request.headers.get("host", "")
        log.info("Vobiz answer webhook from %s: %s call %s from %s to %s -> wss://%s%s/<secret>?call=%s",
                 who, call.direction or "?", call.call_uuid, call.from_number, call.to_number,
                 host, VOBIZ_STREAM_PATH, call.call_uuid)
        url = vobiz.stream_url(host, VOBIZ_STREAM_PATH, state["vobiz_secret"], call.call_uuid)
        return Response(content=vobiz.answer_xml(url), media_type="application/xml")

    @app.websocket(VOBIZ_STREAM_PATH + "/{path_token}")
    async def vobiz_stream(ws: WebSocket, path_token: str) -> None:
        if reason := vobiz_refusal(path_token):
            log.warning("REJECTED Vobiz websocket from %s to host %s: %s  (token: %s)  (user-agent %r)",
                        caller_of(ws), ws.headers.get("host"), reason,
                        exotel.describe_token(path_token, [state["vobiz_secret"]]), ws.headers.get("user-agent"))
            await ws.send_denial_response(Response(status_code=401, content="unauthorized\n"))
            return
        call_uuid = ws.query_params.get("call", "")
        log.info("incoming Vobiz websocket %s/<secret>?call=%s from %s  user-agent=%r",
                 VOBIZ_STREAM_PATH, call_uuid, caller_of(ws), ws.headers.get("user-agent"))
        await run_call(ws, telephony.VobizTelephony(state["vobiz_pending"], call_uuid))

    # Anything else is logged before it is refused. Without this, a websocket to a wrong
    # path was rejected silently by the router, and "Exotel never connected" looked the
    # same as "Exotel connected somewhere we were not listening".
    @app.websocket("/{anything:path}")
    async def unexpected_websocket(ws: WebSocket, anything: str) -> None:
        shown = "/" + anything
        if len(anything) > 24:
            shown = "/" + anything[:24] + "..."
        log.warning("REJECTED websocket to unexpected path %s from %s  (user-agent %r)",
                    shown, caller_of(ws), ws.headers.get("user-agent"))
        await ws.send_denial_response(Response(status_code=404, content="no such stream\n"))

    @app.api_route("/{anything:path}", methods=["GET", "POST", "HEAD"])
    async def unexpected_http(anything: str, request: Request) -> Response:
        # A stream URL fetched over plain HTTP lands here with the secret in it: mask it.
        shown = SECRET_IN_PATH.sub(r"\1<secret>", anything)[:40]
        log.warning("plain HTTP %s /%s from %s (user-agent %r) - expected a websocket",
                    request.method, shown, request.headers.get("cf-connecting-ip") or request.client,
                    request.headers.get("user-agent"))
        return Response(status_code=404, content="this endpoint only accepts websockets\n")

    return app


def run() -> None:
    parser = argparse.ArgumentParser(description="Exotel Voicebot test server.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--mode", choices=sorted(PROMPTS), default="loopback",
                        help="loopback: play the caller's words back. "
                             "transcribe: send the caller's audio to Sarvam and log what it hears.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S")
    log.info("Exotel %s test: ws://%s:%d%s", args.mode, HOST, args.port, STREAM_PATH)
    uvicorn.run(build_app(args.mode), host=HOST, port=args.port, log_level="warning")


if __name__ == "__main__":
    run()
