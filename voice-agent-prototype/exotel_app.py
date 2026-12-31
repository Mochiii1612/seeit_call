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

Nothing is resampled on the live path: Sarvam and Cartesia run at the line's rate (8 kHz for
Exotel; 8 kHz for Vobiz, or 16 kHz under VOBIZ_AUDIO=l16_16k). The recorded clips (greetings,
nudges, goodbyes; 24 kHz) are converted once per line rate, in a thread, and kept.

Vobiz calls arrive the same way through a second provider: its answer webhook
(/vobiz/answer/<VOBIZ_STREAM_SECRET>) is answered with XML that opens a stream to
/vobiz/stream/<secret>. The call logic below talks to both through voice_agent/telephony.py.

Every call leaves recordings/<exotel|vobiz>/<time>_<call id>_{in,out}.wav and, in logs/, a
per-turn latency breakdown and a call summary (chunk sizes, arrival gaps, timestamp
continuity, playback confirmations).
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import time
import wave
from collections import Counter, deque
from functools import lru_cache, partial
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

import numpy as np
import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from voice_agent import action_tracking, barge_in, call_cost, exotel, runtime_report, task_observe, telephony, test_calls, vobiz
from voice_agent.barge_in import TalkOver
from voice_agent.config import load_exotel_settings, load_settings, load_vobiz_settings
from voice_agent.booking import booking_on
from voice_agent.clock import IST, india_now, time_note
from voice_agent.conversation import CUT_OFF_MARKER, Conversation
from voice_agent import details as caller_details
from voice_agent.agent_db import load_agent_db_settings
from voice_agent.call_records import CallWriter, prune_forever, record_from
from voice_agent import call_cleanup, recording_store
from voice_agent.credits import rent_forever
from voice_agent.routing import Router
from voice_agent import skip_list
from voice_agent.employee import (GREETING_CLIP, GREETING_TEXT, NUDGE_CLIP, NUDGE_TEXT, EmployeeConfig,
                                  active_store, load_employee)
from voice_agent.exit_intent import detect_exit_intent
from voice_agent.facts import claim_kind, honesty
from voice_agent import failures
from voice_agent import pricing
from voice_agent.goodbye import (FALLBACK_LANGUAGE, GOODBYES, clips_voice, load_busy, load_call_back, load_closed, load_goodbye,
                                 pick_language)
from voice_agent.location import CITY_ANSWER, CallerLocation
from voice_agent.ops import bus, mount_ops
from voice_agent.language import SCRIPTS, SUPPORTED, LanguageTracker, base_language, script_of, voice_language
from voice_agent.search import (TOOL_NAME, CallSearch, SearchOutcome, check_request, search_provider, tool_messages,
                                validation_on)
from voice_agent.style import (BUSY, CALL_BACK, LANGUAGE_NAMES, MOVE_ON, NUDGE_TEXTS, SAY_AGAIN, SEARCH_FAILED, SEARCH_FILLER,
                               english_fallbacks, fix_telugu, language_note)
from voice_agent.llm import DEFAULT_MODELS, DEFAULT_TEMPERATURES, MIN_REASONING_EFFORT, GroqLLM, ToolCall, describe_finish, make_llm
from voice_agent.effective_prompt import (LENGTH_RULE, call_notes, facts_and_honesty, reply_reminder,  # noqa: F401
                                         turn_instructions)
from voice_agent.resample import at_rate, resample_pcm, warm_at_rate
from voice_agent import outbound, questions
from voice_agent import caller_memory
from voice_agent.goals import Checklist, checklist_on
from voice_agent.questions import AskedQuestions, Told, repeat_answers_on
from voice_agent.sanitize import ReplyFilter, whole_sentences
from voice_agent.spoken_times import english_times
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
# Words answered this long after their transcript waited for the greeting or a nudge to play:
# the latency log shows that wait as its own row. Otherwise the gap is a few milliseconds.
HELD_ROW_S = 0.25
# Phrases that mark a guard having done its job, for the ops dashboard. The refusals come
# from the capability rule in the system prompt, the others from voice_agent/facts.py.
REFUSALS = ("not able to do that", "नहीं कर सकत", "చేయలేను", "என்னால் முடியாது", "பண்ண முடியாது",
            "ಮಾಡೋಕೆ ಆಗಲ್ಲ", "ചെയ്യാൻ പറ്റില്ല")
NO_FACT = ("don't have that information", "do not have that information", "जानकारी नहीं है",
           "సమాచారం లేదు", "தகவல் இல்லை", "information இல்ல", "ನನ್ನ ಹತ್ರ ಇಲ್ಲ", "എന്റെ കയ്യിൽ ഇല്ല")
NUDGES_BEFORE_GOODBYE = 2
# MAX_CALL_MINUTES (max_call_s): a call this long is wrapped up politely. WRAP_UP_BEFORE_S before
# the limit, each reply is told to wrap up, and the call ends once it has played; at the limit, a
# caller who is not talking hears the goodbye clip; WRAP_UP_GRACE_S after it, the call ends anyway.
MAX_CALL_DEFAULT_MINUTES = 10
MAX_CALL_RANGE = (1, 120)
WRAP_UP_BEFORE_S = 60.0
WRAP_UP_GRACE_S = 45.0
WRAP_UP_NOTE = ("This call has reached its time limit. In this reply, wrap up politely in one or two short "
                "sentences: say our team will follow up on anything left, thank the caller and say goodbye. "
                "Do not ask a question.")

# Same end-of-speech wait as the local pipeline (main.py), so the phone result is comparable.
# STT_SILENCE_MS changes it for the phone line (silence_ms()); unset, it is this.
SILENCE_DURATION_MS = 700
SILENCE_MS_RANGE = (300, 1500)

# The phone brief that keeps replies short is part of each employee's system prompt
# (Trana's PHONE_STYLE in voice_agent/employee.py, or a template's own prompt) and of the
# reminder every turn ends with (reply_reminder); the token cap below backs it up.
PHONE_MAX_TOKENS = 300
SHUTDOWN_GRACE_S = 5  # how long a restart waits for open connections (an /ops page) to close
# Reply length. A real call on 20 Sep averaged 12.6 s per reply and reached 20 s, with the
# length rule only in the system prompt. Two fixes, measured on that call's questions:
#   * reply_reminder() goes last in every request, right before the answer, where the
#     model heeds it: median reply 125 -> 75 characters (~9 s -> ~5 s), longest 192 -> 98.
#   * the reply cleaner stops at the end of a sentence once there are two sentences or ~90
#     characters (~6 s of Bulbul speech), as a backstop. It never cuts a sentence in half.
#     One closing sentence of up to ~60 characters after that is still spoken, unless it is a
#     second question: the 7 Dec 2026 solar replay lost the closing question ("Is that
#     correct?", "Would you like a free site survey?") in 8 of 36 replies, so the caller had no
#     cue, and the rerun lost "our team confirms it at the survey" and the goodbye.
#   * The reply ends after its first question (PHONE_END_AT_QUESTION): the caller answers the
#     first one, and the rest are lost. The 7 Dec solar rerun asked two or three in one turn.




# How long a reply is (28 Dec 2026). It was "1-2 short spoken sentences, about 20 words", cut at 2
# sentences or 90 characters, and the owner rated a MayInKrish call 2-3 out of 5 on trust and objection
# handling: "it asks the questions very fast" before it has finished its answer. 8 of its 17 replies were
# cut at 2 sentences, so every answer was one sentence and a question ("why should I take it?" got one
# line and "when should the team call you?"). A reply now has room to answer in up to three sentences,
# and a question only when one is needed.
PHONE_MAX_SENTENCES = 3
# Requests for one turn's reply while they come back with nothing to say; then the say-again line.
EMPTY_REPLY_TRIES = 2
PHONE_SOFT_MAX_CHARS = 220
PHONE_TAIL_CHARS = 60
PHONE_END_AT_QUESTION = True




def outbound_who(placed) -> str:
    """Who a callback we placed is to, for the log: their name if noted, and the number's end."""
    tail = f"…{placed.to_number[-3:]}" if placed.to_number else "?"
    return f"{placed.name} ({tail})" if placed.name else tail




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

# Barge-in (voice_agent/barge_in.py): the caller can interrupt the agent's replies. On for
# Vobiz; Exotel's first real call leaked the agent's own voice back and no Exotel line has been
# measured since, so it is off there until one is. BARGE_IN=vobiz,exotel turns both on, and
# BARGE_IN= turns it off.
BARGE_IN_DEFAULT = "vobiz"
RESUME_AFTER_S = 1.5  # paused, and the caller's voice came to nothing: carry on after this
WAIT_FOR_WORDS_S = 3.0  # paused, the caller talked and went quiet: how long to wait for Sarvam's words
MAX_PAUSE_S = 15.0  # still talking after this: the reply is dropped and their words will be a new turn
SPAN_FOR_FINAL_S = 3.0  # a final this soon after a VAD span ended is that span's words (spoke_ms)
CLEAR_ACK_WAIT_S = 1.0  # at most, for Vobiz's clearedAudio before audio goes out again
DEFAULT_CHARS_PER_S = 15.0  # Bulbul at pace 1.0 (~90 characters in ~6 s), until the call has its own
HELD = ("prompt", "nudge-", "say-again-")  # what the caller says over these is answered once they have played
# what the caller says over "goodbye" and "call-back" (the call ends after both) is ignored
STOP_WAIT_S = 0.5  # a stopped playback holds the line no longer than this: the next one goes out anyway
# The barge-in watchdog (LoopbackCall.rescue). On 5 Dec 2026 all five Vobiz calls ended with the
# caller hanging up on silence after talking over the agent: a stopped Bulbul stream held the next
# reply back 10 s, and Groq's per-minute limit held replies 7-19 s. If the agent is stuck like
# that again, it says so: out loud to the caller, and as a WARNING in the log.
RESCUE_AFTER_S = 6.0  # after a barge-in, this long with none of the agent's audio going out: stuck
RESCUE_TURN_S = 3.0  # but a reply asked for this recently may still come (normally 1-2 s)
RESCUE_QUIET_S = 1.2  # and never over the caller: quiet this long, so their words are in
RESCUES_BEFORE_HANG_UP = 2  # stuck this often in one call: ask the caller to call back, and end it
LINE_AUDIO_WAIT_S = 4.0  # the watchdog's lines use the live TTS, which may be what is stuck
CALL_BACK_DEADLINE_S = 15.0  # the call ends this long after the call-back line was queued, at most
FAILED_CALL_MAX_S = 60.0  # a call a paid service stopped serving ends this long after, whatever is still queued
NO_CREDIT_MAX_S = 20.0  # a call with no credit ends this long after it started, whatever is still playing

LISTEN_FALLBACK_S = 8.0  # if nothing counts as speech for this long, echo anyway (once)
FALLBACK_ECHO_MS = 3000
LEVEL_LOG_EVERY_S = 2.0

log = logging.getLogger("exotel")


def yes_answers_on() -> bool:
    """YES_ANSWERS: a short "yes" ("అవును", "haan", "okay") to a yes/no question is the caller's
    answer, and a reply whose every question the guard cut out ends on a move-on question
    (style.MOVE_ON) instead of nothing or "say that again" (voice_agent/questions.py). On unless
    YES_ANSWERS=off; off, the questions are handled as before 9 Dec 2026 21:05."""
    return (os.getenv("YES_ANSWERS") or "on").strip().lower() not in ("off", "0", "no", "false")


def spoken_times_on() -> bool:
    """SPOKEN_TIMES: a time with am or pm in a reply is said in English words, in every language
    ("10:30 am" -> "ten thirty AM"), not half Telugu and half English ("పది ముప్పై am", 13 Dec
    2026; voice_agent/spoken_times.py). On unless SPOKEN_TIMES=off; off, as before 13 Dec 2026."""
    return (os.getenv("SPOKEN_TIMES") or "on").strip().lower() not in ("off", "0", "no", "false")


def no_repeats_on() -> bool:
    """NO_REPEATS: a question the caller put off ("I'll let you know", "తర్వాత చెప్తా") is not
    asked again, and right after the caller answers a check ("Ravi గారు, కరెక్టేనా?") with more
    than a yes, the reply checks nothing again (voice_agent/questions.py). On unless
    NO_REPEATS=off; off, as before 10 Dec 2026."""
    return (os.getenv("NO_REPEATS") or "on").strip().lower() not in ("off", "0", "no", "false")


def vobiz_audio() -> vobiz.StreamFormat:
    """VOBIZ_AUDIO: the format Vobiz calls stream in, both ways (voice_agent/vobiz.py).
    mulaw_8k (the default, as before 11 Dec 2026): 8 kHz mu-law. l16_16k: 16-bit PCM at 16 kHz,
    so speech recognition and the voice run at 16 kHz and nothing is squeezed to 8 bits; the
    caller hears more than 8 kHz only if the carrier leg carries it. Read at start-up (a change
    needs a restart); anything else is mulaw_8k, with a warning in the start-up log."""
    return vobiz.FORMATS.get((os.getenv("VOBIZ_AUDIO") or "").strip().lower(), vobiz.MULAW_8K)


def wait_for_rest_on() -> bool:
    """WAIT_FOR_REST: a turn that is only the start of a sentence ("I mean,", "I", "అంటే";
    barge_in.unfinished) is not answered at once: the agent waits UNFINISHED_WAIT_S for the
    rest, longer while the caller is still talking. On unless WAIT_FOR_REST=off; off, every
    final is answered at once, as before 10 Dec 2026."""
    return (os.getenv("WAIT_FOR_REST") or "on").strip().lower() not in ("off", "0", "no", "false")


# How long a half-sentence waits for the rest (WAIT_FOR_REST): this long with no more speech, or
# at most UNFINISHED_MAX_WAIT_S while the caller goes on talking and the rest has not come.
UNFINISHED_WAIT_S = 1.5
UNFINISHED_MAX_WAIT_S = 6.0


def read_back_on() -> bool:
    """READ_BACK: the agent reads the caller's name and area back as it gets them (a note on
    every request, voice_agent/details.read_back_note). On unless READ_BACK=off; off, the
    requests are exactly what they were before 9 Dec 2026."""
    return (os.getenv("READ_BACK") or "on").strip().lower() not in ("off", "0", "no", "false")


def max_call_s() -> float | None:
    """MAX_CALL_MINUTES: the longest a call may run, in seconds, kept within MAX_CALL_RANGE minutes;
    10 minutes when unset or not a whole number; None (no limit) for 0 or off."""
    raw = (os.getenv("MAX_CALL_MINUTES") or "").strip().lower()
    if raw in ("0", "off"):
        return None
    minutes = int(raw) if raw.isdigit() else MAX_CALL_DEFAULT_MINUTES
    low, high = MAX_CALL_RANGE
    return 60.0 * min(max(minutes, low), high)


def silence_ms() -> int:
    """STT_SILENCE_MS: how long the caller must stay quiet before Sarvam ends their turn, kept
    within SILENCE_MS_RANGE. Unset or not a whole number: SILENCE_DURATION_MS, as before.

    It is the largest part of the wait after the caller stops talking (9 Dec 2026, 77 replies:
    the 700 ms wait, then a median 644 ms for STT, the LLM and the TTS). Shorter splits a
    sentence at a shorter pause: each setting tolerates about itself plus 150-200 ms (README,
    "Tuning end-of-speech latency"). A split here is recovered by barge-in: the caller's voice
    pauses the reply to the first half, and if they heard none of it, both halves are
    answered as one question."""
    raw = (os.getenv("STT_SILENCE_MS") or "").strip()
    if not raw.isdigit():
        return SILENCE_DURATION_MS
    low, high = SILENCE_MS_RANGE
    return min(max(int(raw), low), high)


def stt_keyterms_on() -> bool:
    """STT_KEYTERMS: the employee's areas go to Sarvam as keyterms (EmployeeConfig.stt_keyterms).
    Off unless STT_KEYTERMS=1 or on: off, the STT session is exactly what it was before."""
    return (os.getenv("STT_KEYTERMS") or "").strip().lower() in ("1", "on", "yes", "true")


def stt_finals_on() -> bool:
    """STT_FINALS: a keyterm-only sentence the final has and its partial does not is left out,
    and a partial replaces the final only when the final has under FULLER_SHARE of its words
    (fuller_final). On unless STT_FINALS=off; off, finals are taken as before 11 Dec 2026."""
    return (os.getenv("STT_FINALS") or "on").strip().lower() not in ("off", "0", "no", "false")


# A partial replaces Sarvam's final only when the final has fewer than this share of its words
# (STT_FINALS). 9 Dec: "Hello." for "I mean, exactly. I speak" (1 of 5). 10 Dec 23:45: the final
# "Like around ஒரு 2000 இருக்கும்." (5 words) gave way to the partial "லைக் அரௌண்ட் ஒரு டூ
# தௌசண்ட் இருக்கும்" (6), the English words spelled out in Tamil letters; and "Okay, உங்க like
# உங்க பேர் தெரியுங்களா?" (6) to the same in Tamil letters plus "மேம்" (7).
FULLER_SHARE = 0.75


def keyterm_sentences(final: str, keyterms, partial: str) -> list[str]:
    """The sentences of `final` that are only a keyterm ("Power Astra Solar.") which `partial`, the
    last partial of the same utterance, does not have. On 10 Dec 2026 two Tamil finals ended
    with "Power Astra Solar." that no partial had, and neither fitted what the caller was saying:
    given the business name as a keyterm, Sarvam seems to add it."""
    heard = f" {' '.join(barge_in.words(partial))} "
    out = []
    for sentence in questions.sentences(final):
        said = barge_in.words(sentence)
        if said and any(said == barge_in.words(k) for k in keyterms) and f" {' '.join(said)} " not in heard:
            out.append(sentence)
    return out


def keyterm_swaps_on() -> bool:
    """KEYTERM_SWAPS: a keyterm Sarvam's final puts in place of words its partial heard is swapped
    back for those words (keyterm_swaps). On unless KEYTERM_SWAPS=off; off, as before 11 Dec 2026."""
    return (os.getenv("KEYTERM_SWAPS") or "on").strip().lower() not in ("off", "0", "no", "false")


def _token_words(tokens: list[str]) -> list[str]:
    """Each whitespace token's words joined, "" for a token of punctuation only."""
    return [" ".join(barge_in.words(t)) for t in tokens]


def keyterm_swaps(final: str, keyterms, partial: str) -> tuple[str, list[tuple[str, str]]]:
    """`final` with each keyterm that `partial` (the last partial of the same utterance) does not
    have replaced by the words the partial has in its place, and the swaps made.

    On 11 Dec 2026 a Telugu caller's partial "మా ఇల్లు కాంక్రీ" (my house is concrete) came back as
    the final "మా ఇల్లు Power Astra Solar ఉంది.", twice, and "నాకు సబ్సిడీ గురించి అసలు అవసరమే" as
    "నాకు Power Astra Solar గురించి అసలు అవసరమే లేదు.": the business name, given as a keyterm, took
    the place of what was said mid-sentence, where keyterm_sentences (whole sentences) cannot see
    it. The place is found from the words either side: after the final's words before the keyterm,
    up to its first word after it (or the partial's end). Nothing is swapped when the partial has
    no words there (it may just lag behind the speech, and the caller may have said the name), or
    more than three words beyond the keyterm's own (the two do not line up), or a word of the
    keyterm itself (the partial "Is Power Astra" was only behind the final "Is Power Astra Solar")."""
    swaps: list[tuple[str, str]] = []
    heard = f" {' '.join(barge_in.words(partial))} "
    p_tokens = partial.split()
    p_words = _token_words(p_tokens)
    for keyterm in sorted(keyterms, key=lambda k: -len(barge_in.words(k))):
        k_words = barge_in.words(keyterm)
        if not k_words or f" {' '.join(k_words)} " in heard:
            continue
        f_tokens = final.split()
        f_words = _token_words(f_tokens)
        n = len(k_words)
        at = next((i for i in range(len(f_words) - n + 1) if f_words[i:i + n] == k_words), None)
        if at is None:
            continue
        before = [w for w in f_words[:at] if w]
        after = [w for w in f_words[at + n:] if w]
        start = 0
        if before:  # just after the same occurrence of the last word before the keyterm
            last, nth = before[-1], before.count(before[-1])
            hits = [i for i, w in enumerate(p_words) if w == last]
            if len(hits) < nth:
                continue
            start = hits[nth - 1] + 1
        end = next((i for i in range(start, len(p_words)) if after and p_words[i] == after[0]), len(p_words))
        put = [t for t, w in zip(p_tokens[start:end], p_words[start:end]) if w]
        if not put or len(put) > n + 3 or set(_token_words(put)) & set(k_words):
            continue  # nothing there, not lined up, or the keyterm's own start ("Is Power Astra"): a lag
        tail = f_tokens[at + n - 1]
        ending = tail[len(tail.rstrip(".,!?;:।")):]  # the keyterm's own full stop or comma stays
        if ending and not put[-1].endswith(ending):
            put[-1] = put[-1].rstrip(".,!?;:।") + ending
        final = " ".join(f_tokens[:at] + put + f_tokens[at + n:])
        swaps.append((keyterm, " ".join(put)))
    return final, swaps


def barge_in_providers() -> set[str]:
    """The providers whose callers can interrupt the agent: BARGE_IN, else BARGE_IN_DEFAULT."""
    raw = os.getenv("BARGE_IN")
    return {p.strip().lower() for p in (BARGE_IN_DEFAULT if raw is None else raw).split(",") if p.strip()}


@dataclass
class Pause:
    """The caller started talking over a reply and it stopped: until their words decide."""
    name: str  # the reply
    at: float  # call time
    tail: list[bytes]  # the audio the line had queued and dropped: sent again if the reply carries on
    cleared_s: float  # its length
    marker: str | None  # the reply's marker, if it had been sent and the clear voided it
    level: float = 0.0  # the caller's loudest frame so far
    threshold: float = 0.0
    signs: bool = False  # the caller is really talking (Sarvam's VAD or words, or 0.6 s of voice)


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


def runtime_config(settings, pg) -> dict:
    """What this process tells the dashboard it is running (voice_agent/runtime_report.py, RUNTIME_REPORT=1): the
    model for each purpose, the settings and the flags, built from the very values and functions the agent's code
    asks, so the report cannot say one thing while the agent does another. Names, numbers and on/off only: no key,
    no address, no environment text. Called once a minute from the reporter's task, never on a call."""
    import inspect

    from voice_agent import goals as call_goals
    from voice_agent import search as phone_search
    from voice_agent.booking import book_on_call_on
    from voice_agent.employee_db import live_lines_on
    from voice_agent.facts import whole_facts_on
    from voice_agent.language import follow_caller_on, hold_language_on
    from voice_agent.stt import SarvamSTT
    from voice_agent.style import spoken_examples_on

    provider = settings.llm_provider
    model = settings.llm_model or DEFAULT_MODELS[provider]
    temperature = DEFAULT_TEMPERATURES[provider] if settings.llm_temperature is None else settings.llm_temperature
    limit = max_call_s()
    flags = {
        "yes_answers": yes_answers_on(), "spoken_times": spoken_times_on(), "no_repeats": no_repeats_on(),
        "wait_for_rest": wait_for_rest_on(), "read_back": read_back_on(), "stt_keyterms": stt_keyterms_on(),
        "stt_finals": stt_finals_on(), "keyterm_swaps": keyterm_swaps_on(), "noisy_line": barge_in.noisy_line_on(),
        "booking": booking_on(), "book_on_call": book_on_call_on(), "caller_memory": caller_memory.caller_memory_on(),
        "do_not_call": caller_details.do_not_call_on(), "callback_times": caller_details.callback_times_on(),
        "agreed_only": caller_details.agreed_only_on(), "whole_facts": whole_facts_on(),
        "goal_checklist": checklist_on(), "hold_language": hold_language_on(), "follow_caller": follow_caller_on(),
        "repeat_answers": repeat_answers_on(), "spoken_examples": spoken_examples_on(), "live_lines": live_lines_on(),
    }
    return runtime_report.allowed_config(
        llm={"provider": provider, "model": model, "temperature": temperature, "max_tokens": PHONE_MAX_TOKENS,
             "reasoning": MIN_REASONING_EFFORT.get(model, "default")},
        # The post-call request and the goals checklist use the call's own client (same provider and model).
        post_call={"provider": provider, "model": model, "temperature": 0.0, "max_tokens": caller_details.MAX_TOKENS,
                   "max_tokens_notes": caller_details.NOTES_MAX_TOKENS},
        goals={"enabled": checklist_on(), "provider": provider, "model": model, "temperature": 0.0,
               "refresh_s": call_goals.REFRESH_EVERY_S},
        stt={"provider": "sarvam", "model": inspect.signature(SarvamSTT.__init__).parameters["model"].default,
             "silence_ms": silence_ms()},
        tts={"default_backend": settings.tts_backend, "pauses_cartesia": settings.cartesia_tts_pauses,
             "pauses_sarvam": settings.sarvam_tts_pauses},
        telephony={"vobiz_audio": vobiz_audio().name, "sample_rate_hz": vobiz_audio().sample_rate},
        search={"configured": bool(settings.tavily_api_key), "per_call": phone_search.SEARCHES_PER_CALL,
                "timeout_s": phone_search.TIMEOUT_S, "max_snippets": phone_search.MAX_SNIPPETS},
        calls={"max_minutes": 0 if limit is None else round(limit / 60, 2), "nudge_after_s": NUDGE_AFTER_S,
               "nudges_before_goodbye": NUDGES_BEFORE_GOODBYE, "empty_reply_tries": EMPTY_REPLY_TRIES,
               "max_sentences": PHONE_MAX_SENTENCES},
        flags=flags,
        db={"calls_to_pg": pg.calls_to_pg, "routing": pg.routing, "credits": pg.credits},
    )


def line_rates() -> tuple[int, ...]:
    """The rates calls run at: Exotel and Vobiz stream 8 kHz, and Vobiz 16 kHz under
    VOBIZ_AUDIO=l16_16k (8 kHz is kept, for a call answered before a restart). Clips are converted
    to these in advance, in a thread, so a call's start and its goodbye convert nothing on the
    event loop. A function, as .env is read at start-up, after this module is imported."""
    return tuple(sorted({exotel.DEFAULT_SAMPLE_RATE, vobiz.SAMPLE_RATE, vobiz_audio().sample_rate}))


@lru_cache(maxsize=32)
def call_back_at(language: str, sample_rate: int, voice: str) -> bytes | None:
    """The cached call-back line (style.CALL_BACK) in `voice`'s clips, converted once per
    (language, rate, voice) and kept, like goodbye_at; None until generate_goodbyes.py has
    recorded it. Played when a paid service stops serving the agent mid-call."""
    pcm = load_call_back(language, 24000, voice)
    return resample_pcm(pcm, 24000, sample_rate) if pcm else None


@lru_cache(maxsize=32)
def busy_at(language: str, sample_rate: int, voice: str) -> bytes | None:
    """The cached busy line (style.BUSY) in `voice`'s clips, converted once per (language, rate,
    voice) and kept; None until generate_goodbyes.py --missing has recorded it. Played instead of
    the greeting when the business has no credit left (CREDITS=1)."""
    pcm = load_busy(language, 24000, voice)
    return resample_pcm(pcm, 24000, sample_rate) if pcm else None


@lru_cache(maxsize=32)
def closed_at(language: str, sample_rate: int, voice: str) -> bytes | None:
    """The cached closed line (style.CLOSED) in `voice`'s clips, converted once per (language, rate,
    voice) and kept; None until generate_goodbyes.py --missing has recorded it. Played instead of
    the greeting when nobody answers the dialled number (routing.Picked.closed)."""
    pcm = load_closed(language, 24000, voice)
    return resample_pcm(pcm, 24000, sample_rate) if pcm else None


def busy_languages(employee: EmployeeConfig) -> tuple[str, ...]:
    """The languages a no-credit call may play its busy line in: the employee's first, then English."""
    return tuple(dict.fromkeys((*(employee.languages or ())[:1], FALLBACK_LANGUAGE)))


def load_goodbyes(employee: EmployeeConfig) -> None:
    """Every goodbye and call-back line in the employee's clip set, and the busy lines it may play
    (busy_languages: not all six, as this runs inside the router's time limit), loaded and converted
    (goodbye_at, call_back_at and busy_at keep them). Blocking: at start-up, or in the router's thread."""
    rates = line_rates()
    for language in GOODBYES:
        for rate in rates:
            goodbye_at(language, rate, employee.clips)
    for language in CALL_BACK:
        for rate in rates:
            call_back_at(language, rate, employee.clips)
    for language in busy_languages(employee):
        for rate in rates:
            busy_at(language, rate, employee.clips)
            closed_at(language, rate, employee.clips)  # the same languages: the first, then English


def warm_clips(employee: EmployeeConfig, clips: list[bytes]) -> None:
    """These 24 kHz clips and the employee's goodbyes, converted to the line rates. Blocking."""
    rates = line_rates()
    for pcm in clips:
        for rate in rates:
            if pcm:
                warm_at_rate(pcm, PROMPT_RATE, rate)
    load_goodbyes(employee)


class LoopbackCall:
    """One call. In "loopback" mode it echoes the caller; in "transcribe" mode it sends the
    caller's audio to Sarvam and only logs what comes back, so end-of-speech behaviour can
    be measured over a real phone line without an LLM or TTS in the way."""

    def __init__(self, ws: WebSocket, prompt: bytes, mode: str = "loopback", nudge: bytes = b"", *,
                 employee: EmployeeConfig, telephony: telephony.Telephony,
                 nudges: dict[str, bytes] | None = None, records: CallWriter | None = None,
                 router: Router | None = None) -> None:
        self.ws = ws
        # Postgres (voice_agent/agent_db.py), both None unless switched on: where the call's
        # record goes when it ends (CALLS_TO_PG=1), and who picks the employee (ROUTING=db).
        self.records = records
        self.router = router
        # ACTION_TRACKING=1 (voice_agent/action_tracking.py): what this call's actions did, noted in memory as each
        # finishes and written after the call's record has committed. Off, or without CALLS_TO_PG: every note is a no-op.
        self.tracker = action_tracking.Tracker(
            enabled=records is not None and mode == "agent" and action_tracking.tracking_active())
        self.route = None  # the dialled number's workspace, when the router found it
        # CREDITS=1 (voice_agent/agent_db.py): the call is charged when it ends; with no credit
        # left (no_credit), the busy line plays instead of the greeting and the call ends.
        self.credits_on = bool(router is not None and router.credits)
        self.no_credit = False
        # Nobody answers the dialled number (routing.Picked.closed: its employee is paused, or it has
        # none, or it cannot be found): the closed line plays instead of the greeting and the call ends.
        self.closed = False
        self.diary = None  # BOOKING=1: the owner's free times to offer (voice_agent/booking.py); None: ask as before
        self.call_hours = ""  # with no diary: the team's calling hours, for a call back (booking.call_hours_note)
        self.routed = False  # True: an employee version from Postgres answered, not EMPLOYEE
        self.max_seconds: int | None = None  # a test call's own limit (voice_agent/test_calls.py)
        self.credit_limit_s: int | None = None  # billing at cost: how long the credit left lasts (credit_limit)
        # CALLER_MEMORY: what the workspace knows of a caller who has called before, read while the
        # greeting plays (voice_agent/caller_memory.py); "" for a first call or with it off.
        self.memory_on = caller_memory.caller_memory_on()
        self.past: caller_memory.Past | None = None
        self.past_note = ""
        # GOAL_CHECKLIST: what is known and still needed of the employee's details (voice_agent/goals.py).
        self.checklist: Checklist | None = None
        self.call_summary = ""  # from the post-call request, with CALLS_TO_PG=1
        self.outcome = ""
        self.callback_at: float | None = None  # the agreed callback, for the Calendar (details.CALLBACK)
        self.do_not_call = False  # the caller asked not to be called (details.DO_NOT_CALL)
        self.wrong_number = False  # a call we made reached a wrong number: never called again (28 Dec 2026)
        # A callback we placed (Phase 9c, voice_agent/outbound.py): who and why, and its opening line.
        self.placed: outbound.Outbound | None = None
        self.opening_text = ""
        self.recording_stem = ""  # recordings/<provider>/<time>_<call id>, once written
        self._out_segments: list[tuple[int, float]] = []  # (byte offset in outbound, call time it plays at)
        self._out_next = -1.0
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
        # It opens in its first language (the owner's "Opens in") and follows the caller into any of the six
        # (28 Dec 2026): every voice speaks them all (dashboard/catalogue.py VOICE_LANGUAGES).
        self.languages = LanguageTracker(supported=SUPPORTED, default=(employee.languages or ('en',))[0])
        self.errors: list[str] = []
        self.first_audio_out: float | None = None
        # agent mode only
        self.conversation = Conversation()
        # The caller's city, if they give it: this call only, and blanked in every log line and
        # dashboard record (voice_agent/location.py). Not for an employee that collects the
        # caller's area as one of its details: that is stored with the call on purpose.
        self.location = CallerLocation(private=not employee.keeps_locality)
        self.details_noted: list[dict] | None = None  # what the caller told it, after the call
        self.search = CallSearch(None)  # replaced in on_start when a search provider is configured
        self.llm: GroqLLM | None = None
        self.tts = None
        self.live_chars = 0  # LIVE_LINES: characters of fixed lines spoken live instead of played from a recording
        self.stt_client = None  # the call's SarvamSTT, for the audio it sent (the call's cost)
        self.usage: list[call_cost.Use] = []  # what the call used, counted when it has ended
        self._turn_task: asyncio.Task | None = None
        self._turns: dict[str, dict] = {}   # playback name -> what that turn measured
        self._turn_count = 0
        self._last_speech_end: float | None = None
        self._hang_up_after: str | None = None
        self._wrap_up = False  # MAX_CALL_MINUTES: the call is near its limit, so replies wrap up
        self.exit_checks: list[str] = []
        self.speech_spans: list[tuple[float, float]] = []
        self._speech_started: float | None = None
        self._last_partial_log = 0.0
        self._partial: tuple[int, str] | None = None  # (utterance_idx, text): Sarvam's latest partial
        self.fuller_partials = 0  # finals replaced by a partial with more words (fuller_final)
        self.stt_finals = stt_finals_on()  # STT_FINALS (fuller_final)
        self.keyterm_swaps = keyterm_swaps_on()  # KEYTERM_SWAPS (fuller_final)
        self._keyterms: tuple[str, ...] = ()  # what Sarvam was given as keyterms
        self.silence_ms = SILENCE_DURATION_MS  # the call's own, from silence_ms() when its STT starts
        self.stt_error: str | None = None
        # A paid service stopped serving the agent: out of credit, or its key refused
        # (voice_agent/failures.py). The call plays the call-back clip and ends; see provider_failed.
        self.failure: failures.Failure | None = None

        # Barge-in (voice_agent/barge_in.py): Sarvam hears the line while the agent talks too,
        # and the caller can interrupt a reply.
        self.barge_in = mode == "agent" and (telephony.name in barge_in_providers()
                                             or getattr(telephony, "always_barge_in", False))
        self.noisy_line = barge_in.noisy_line_on()  # NOISY_LINE: learn the line's background
        self.talk = TalkOver(exotel.DEFAULT_SAMPLE_RATE)  # remade at the call's rate in on_start
        self._pause: Pause | None = None
        self._resuming = False
        self._unpaused = asyncio.Event()  # cleared while a reply is paused
        self._unpaused.set()
        self._cleared = asyncio.Event()  # cleared from clearAudio until Vobiz's clearedAudio
        self._cleared.set()
        self._recent_out: deque[tuple[bytes, float]] = deque(maxlen=32)  # (chunk, when it will have played)
        self._sent_s: dict[str, float] = {}  # playback name -> seconds of its audio sent
        self._markers: dict[str, str] = {}  # playback name -> its latest marker
        self._voided: set[str] = set()  # markers a clear voided: they never mean "played"
        self._sending: tuple[str, asyncio.Task] | None = None  # the playback going out now
        self._dropped: set[str] = set()  # playbacks interrupted before they started
        self._held: list[tuple[str, str, float]] = []  # said over the greeting or a nudge
        self._carry = ""  # the caller's words of a turn interrupted before they heard any reply
        self._cut_note = ""  # what the caller heard of a reply they interrupted, for the next request
        self.asked = AskedQuestions(yes_answers_on(), no_repeats_on())  # the questions the caller heard, and one they cut off (voice_agent/questions.py)
        self.told = Told(repeat_answers_on(), self.employee.exact_line_texts)  # what the caller has heard the agent say (REPEAT_ANSWERS)
        self._unfinished = ""  # a half-sentence waiting for the rest (WAIT_FOR_REST)
        self._speech_rate: list[tuple[int, float]] = []  # (characters, seconds) of replies played whole
        self.barge_ins: Counter[str] = Counter()
        self._barged_at: float | None = None  # the first barge-in since the agent's audio last went out
        self._watchdog: asyncio.Task | None = None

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
        # The provider closed the socket or sent "stop": nothing more can be sent, and a send that
        # fails now is the caller hanging up mid-playback, not an error (line_gone).
        self.line_closed = False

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

    def turn_context(self, acknowledged: bool = False) -> str:
        """This moment, for the model: the time in India, the caller's city if they gave it,
        whether the call's web searches are used up, whether the caller cut the last reply
        short, and the rules about its questions (voice_agent/questions.py). `acknowledged`:
        the caller's words this turn are only an acknowledgement."""
        cut, self._cut_note = self._cut_note, ""
        interrupted = (f"The caller interrupted your last reply; they heard only: \"{cut}\". Answer what "
                       f"they say now. Do not repeat what they heard."
                       + ("" if self.asked.cut else " Say the rest only if it still matters.")
                       if cut else "")
        diary = self.diary.note(india_now()) if self.diary is not None else self.call_hours
        if self._wrap_up:  # MAX_CALL_MINUTES: no question rules, the reply ends the call
            return "\n\n".join(note for note in (time_note(), interrupted, WRAP_UP_NOTE) if note)
        return "\n\n".join(note for note in (time_note(), self.location.prompt(), self.search.note(), diary,
                                             interrupted, self.checklist.note() if self.checklist else "",
                                             self.told.note(), *self.asked.notes(acknowledged))
                             if note)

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
                    self.line_closed = True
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
                    self.line_closed = True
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
            if event.problem:
                self.say(f"{label}: WARNING {event.problem}")
                self.errors.append(f"{label}: {event.problem}")
        elif isinstance(event, telephony.PlaybackDone):
            self.on_mark(event.name)
        elif isinstance(event, telephony.Cleared):
            self.on_cleared()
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

    @property
    def first_line(self) -> str:
        """What the agent said first: its greeting, or the opening of a call it made."""
        return self.opening_text or self.employee.greeting_text

    async def on_start(self, started: telephony.CallStarted) -> None:
        self.info = i = started
        self.say(f"{self.telephony.label}: start  {i.summary}")
        for line in i.details:
            self.say(line)
        if i.direction == "outbound" and not await self.claim_outbound(i):
            await self.close_stream()
            return
        if self.router is not None and self.mode == "agent":
            await self.pick_employee(i.to_number)
        if self.placed is not None:
            if not self.placed.books:
                self.diary = None  # a reminder never books, nor a campaign whose goal isn't a booking
            language = outbound.language_of(self.placed, self.employee.languages)
            self.opening_text, language = outbound.opening(self.placed, self.employee.agent_name,
                                                            self.employee.business, language)
            self.languages.default = language
            doing = ("reminding" if self.placed.reminder else "campaign call to" if self.placed.campaign
                     else f"pipeline {self.placed.step} to" if self.placed.pipeline else "calling back")
            self.say(f"outbound: {doing} {outbound_who(self.placed)} "
                     f"for {self.employee.business}; "
                     f"opening in {language}: {self.opening_text!r}")
        if self.mode == "agent" and checklist_on():
            # A campaign call tracks its questions, not the details the employee takes on calls it receives.
            wanted = outbound.campaign_checklist(self.placed)
            wanted = self.employee.details if wanted is None else wanted
            if wanted:
                self.checklist = Checklist(wanted)

        self.call_id = i.call_id or i.stream_id or f"call-{int(time.time())}"
        # callee is the dialled number: what routing to a business will key on.
        bus.call_started(self.call_id, source=f"{self.telephony.source} ({self.mode})",
                         caller=i.from_number, callee=i.to_number, test=getattr(self.telephony, "test_call", False))
        self.detector = UtteranceDetector(i.sample_rate)
        self.talk = TalkOver(i.sample_rate, noise_floor=self.noisy_line)
        self.chunk_bytes = self.telephony.chunker(i.sample_rate).chunk_bytes
        self.spawn(self._send_loop(), "sender")
        if self.closed and self.mode == "agent":
            if self.placed is not None:  # a call we made, and its employee is paused now: say nothing
                self.say("outbound: nobody answers for this business now (closed); hanging up without a word")
                await self.close_stream()
                return
            self.answer_closed()
            return
        if self.no_credit and self.mode == "agent":
            if self.placed is not None:  # a call we made: nothing to say, nothing to charge
                self.say("outbound: the business has no credit now; hanging up without a word")
                await self.close_stream()
                return
            self.answer_busy()
            return
        if self.mode == "agent" and self.routed and self.route is not None and self.memory_on:
            self.spawn(self.recall(i.from_number), "caller memory")
        if self.mode in ("transcribe", "agent"):
            self.spawn(self._transcribe_loop(), "stt")
        if self.mode == "agent":
            from voice_agent.tts_backend import make_tts

            settings = load_settings()  # API keys only; everything else is the employee's
            self.facts = self.employee.facts
            self.llm = make_llm(settings, max_tokens=PHONE_MAX_TOKENS)  # LLM_PROVIDER, LLM_MODEL, LLM_TEMPERATURE
            # The greeting clip the caller heard is the agent's first turn (voice_agent/conversation.py).
            # A campaign call: the employee's own job gives way to the campaign's (outbound.campaign_prompt).
            self.conversation = Conversation(
                system_prompt=outbound.campaign_prompt(self.employee.system_prompt, self.placed,
                                                       books=self.placed is not None and self.placed.books
                                                       and self.diary is not None),
                greeting=self.first_line)
            # The employee's TTS (Cartesia, or Sarvam Bulbul) synthesizes at the line's own
            # rate, so nothing is resampled on the way out either: 8 kHz in from Exotel, 8 kHz
            # to Sarvam STT, 8 kHz back out (16 kHz throughout for Vobiz under VOBIZ_AUDIO=l16_16k).
            self.tts = make_tts(settings, sample_rate=i.sample_rate, voice=self.employee.voice)
            await self.tts.__aenter__()
            # An employee that answers only from its business's documents never searches.
            self.search = CallSearch(search_provider(settings.tavily_api_key) if self.employee.web_search else None)
            self.say(f"pipeline: Sarvam -> {self.llm.provider} {self.llm.model} -> {self.tts.label} @ {i.sample_rate} Hz; "
                     f"employee {self.employee.id} ({self.employee.business}); "
                     + (f"web search: {self.search.provider.name}, at most {self.search.limit} per call"
                        if self.search.configured else "web search: off (no TAVILY_API_KEY)"
                        if self.employee.web_search else "web search: off for this employee")
                     + f"; barge-in: {'on' if self.barge_in else 'off'} for {self.telephony.label} (BARGE_IN)"
                     + (f", noisy-line handling {'on' if self.noisy_line else 'off'} (NOISY_LINE)" if self.barge_in else "")
                     + (f"; read-back: {', '.join(d.key for d in caller_details.read_back(self.employee.details))}"
                        f" ({'on' if read_back_on() else 'off'}, READ_BACK)"
                        if caller_details.read_back(self.employee.details) else "")
                     + (f"; longest call {limit / 60:g} min (MAX_CALL_MINUTES)" if (limit := self.length_limit_s())
                        else "; no limit on call length (MAX_CALL_MINUTES=0)"))

        # Converted once per clip and kept, off the event loop (voice_agent/resample.py): at
        # start-up for EMPLOYEE's greeting, by the router for a routed employee's.
        if self.placed is not None:  # a call we made: its own opening, spoken live
            self.play_stream("prompt", self.opening_audio(self.opening_text, self.languages.language))
        else:
            prompt = await at_rate(self._prompt_24k, PROMPT_RATE, i.sample_rate)
            self.play("prompt", prompt)
        if self.mode == "agent" and self._nudge_24k:
            self.spawn(self.watch_silence(), "silence watchdog")
        if self.mode == "agent" and (limit := self.length_limit_s()) is not None:
            self.spawn(self.watch_length(limit), "call length")

    async def claim_outbound(self, i: telephony.CallStarted) -> bool:
        """A Vobiz call marked outbound: ours only if it carries our queue id and that queued call is
        being made now (voice_agent/outbound.py); then it is marked answered. False: hang up."""
        if not (i.outbound_id and self.router is not None and self.mode == "agent"):
            self.say("outbound: REFUSED a call marked outbound that is not one of our queued callbacks"
                     + ("" if i.outbound_id else " (no queue id)") + "; hanging up without a word")
            return False
        try:
            self.placed = await outbound.answered(self.router.url, i.outbound_id, i.call_id)
        except Exception as exc:  # noqa: BLE001 - Postgres down or slow: better silent than unsure
            self.say(f"outbound: queue not read ({type(exc).__name__}); hanging up without a word")
            return False
        if self.placed is None:
            self.say(f"outbound: REFUSED queue id {i.outbound_id[:8]}: not being called now; hanging up")
            return False
        if self.max_seconds is None and (limit := outbound.campaign_limit_s(self.placed)) is not None:
            self.max_seconds = limit  # a campaign call: its script's length (voice_agent/outbound.py)
        return True

    async def opening_audio(self, text: str, language: str):
        """The opening of a call we made: a moment for their "hello?", then the line, live."""
        await asyncio.sleep(outbound.OPENING_WAIT_S)
        async for chunk in self.speak_line("prompt", text, language):
            yield chunk

    def length_limit_s(self) -> float | None:
        """The longest this call may run: MAX_CALL_MINUTES, or less for a test call (max_seconds) or,
        with billing at cost, for the credit left (credit_limit_s)."""
        limits = [x for x in (max_call_s(), self.max_seconds, self.credit_limit_s) if x is not None]
        return float(min(limits)) if limits else None

    def credit_limit(self, balance_paise: int | None) -> int | None:
        """Billing at cost (pricing.json): how long this call may run on the credit left, at the most a
        minute costs in its voice, never under a minute (voice_agent/pricing.py credit_seconds). None
        with credits off, on the busy line, per minute, or when pricing.json can't be read."""
        if not self.credits_on or self.no_credit:
            return None
        try:
            limit = pricing.credit_seconds(pricing.load_pricing(), balance_paise, self.employee.voice.backend)
        except (pricing.PricingError, OSError, ValueError) as exc:
            self.say(f"credits: pricing.json unusable ({exc}); no limit for the credit left")
            return None
        if limit is not None:
            self.say(f"credits: {pricing.rupees(balance_paise or 0)} left lasts {limit} s at most (billing at cost)")
        return limit

    async def recall(self, caller: str) -> None:
        """CALLER_MEMORY: this number's earlier calls with the workspace, while the greeting plays.
        A failure costs the call its note, nothing else."""
        try:
            past = await self.router.past(self.route, caller)
        except Exception as exc:  # noqa: BLE001 - Postgres down or slow: a call with no note
            self.say(f"caller memory: not read ({type(exc).__name__}); the call starts with no history")
            return
        if past is None:
            self.say("caller memory: no earlier calls from this number (CALLER_MEMORY)")
            return
        self.past = past
        self.past_note = caller_memory.note(past, self.employee.details, self.employee.business, india_now(),
                                            calling=self.placed is not None)
        if self.checklist is not None:
            self.checklist.update(past.known)
        self.say(f"caller memory: {past.calls} earlier call(s)"
                 + (f", the last {past.last_at.astimezone(IST):%a %d %b %H:%M}" if past.last_at else "")
                 + f"; known: {', '.join(past.known) or 'nothing'}"
                 + (f"; call back due {past.callback_at.astimezone(IST):%a %d %b %H:%M}" if past.callback_at else "")
                 + " (CALLER_MEMORY)")

    async def refresh_checklist(self, call: dict) -> None:
        """GOAL_CHECKLIST: what the caller has given so far, worked out from the call as it stands,
        in the background (voice_agent/goals.py). A failure leaves the checklist as it was."""
        checklist = self.checklist
        checklist.running, checklist.last_at = True, self.now()
        began = time.time()  # ACTION_TRACKING: one run for the call, summing up its refreshes (close_goals)
        try:
            found = await caller_details.extract(self.llm, self.employee.details, self.employee.business, call,
                                                 greeting=self.first_line, purpose="checklist")
        except asyncio.CancelledError:
            self.tracker.goal_cancelled(began)
            raise
        finally:
            checklist.running = False
        self.tracker.goal_refreshed(found is not None, began)
        if found is None:
            self.say("checklist: not worked out this time; it stays as it was (GOAL_CHECKLIST)")
            return
        checklist.refreshes += 1
        checklist.update(found)
        self.say(f"checklist: known {', '.join(checklist.known) or 'nothing'}; still needed "
                 f"{', '.join(d.key for d in checklist.needed()) or 'nothing'} (GOAL_CHECKLIST)")

    async def pick_employee(self, dialled: str) -> None:
        """ROUTING=db: the dialled number's employee, from Postgres; EMPLOYEE when it cannot be
        had in time (voice_agent/routing.py). Before anything of the employee's is used."""
        try:
            picked = await self.router.pick(dialled)
        except Exception as exc:  # noqa: BLE001 - the router falls back by itself; this is a last guard
            self.say(f"routing: failed ({type(exc).__name__}: {exc}); {self.employee.id} answers")
            return
        self.route = picked.route
        if picked.closed:
            # Only its voice is used: the closed line, in the business's own voice where it could be had.
            self.closed = True
            self.employee = picked.employee
            self.say(f"routing: nobody answers ({picked.how}); the closed line in {self.employee.id}'s voice, "
                     "then the call ends")
            return
        if picked.from_database:
            self.routed = True
            self.no_credit = picked.no_credit
            self.diary = picked.diary
            self.call_hours = picked.call_hours
            if self.router.booking and not picked.no_credit:
                free = picked.diary.free(india_now()) if picked.diary else []
                self.say(f"booking: {len(free)} free slot(s) to offer, the first {free[0]:%a %d %b %H:%M} (BOOKING)"
                         if free else f"booking: no free times to offer ({picked.diary_why or 'calendar full'}); "
                         "the agent asks for a time, as before")
            self.employee = picked.employee
            self.credit_limit_s = self.credit_limit(picked.balance_paise)
            self.told = Told(self.told.on, self.employee.exact_line_texts)
            self._prompt_24k = picked.prompt
            if picked.nudge:  # its own voice's nudges; without them it keeps EMPLOYEE's
                self._nudge_24k, self._nudges_24k = picked.nudge, picked.nudges
            self.languages = LanguageTracker(supported=SUPPORTED, default=(self.employee.languages or ('en',))[0])
            self.location = CallerLocation(private=not self.employee.keeps_locality)
        self.say(f"routing: {self.employee.id} answers ({picked.how})")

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

        if self.barge_in:
            # Sarvam hears the line while the agent talks too, and the local detector watches
            # for the caller talking over it (voice_agent/barge_in.py).
            self._stt_queue.put_nowait(pcm)
            if self.state == "playing":
                self.over_playback(pcm)
            else:
                self.talk.listen(pcm)  # the line's background (NOISY_LINE)
            return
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
            if self.failure is not None:  # the call-back line is playing, and the call is ending
                return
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
                if not self.live_line(f"nudge-{self._nudges}", {**NUDGE_TEXTS, FALLBACK_LANGUAGE: self.employee.nudge_text},
                                      self.languages.language):
                    nudge = self._nudges_24k.get(self.languages.language, self._nudge_24k)
                    self.play(f"nudge-{self._nudges}", await at_rate(nudge, PROMPT_RATE, self.rate))
                continue
            if self.live_line("goodbye", GOODBYES, self.languages.language):
                self.say(f"still nothing after {self._nudges} nudges -> saying goodbye and ending the call")
                self._hang_up_after = "goodbye"
                return
            voice = self.employee.clips  # its voice's clip set (voice_agent/goodbye.py)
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

    def busy(self) -> bool:
        """The agent is talking or working on a reply, or the caller is talking."""
        return (self.state != "listening" or self._speech_started is not None
                or (self._turn_task is not None and not self._turn_task.done()))

    async def watch_length(self, limit_s: float) -> None:
        """MAX_CALL_MINUTES: wrap the call up politely once it nears `limit_s`, and end it."""
        wrap_at = max(limit_s - WRAP_UP_BEFORE_S, limit_s / 2)
        await asyncio.sleep(max(0.0, wrap_at - self.now()))
        if self.failure is not None or self._hang_up_after is not None:
            return  # already ending
        self._wrap_up = True
        self.say(f"call length: {limit_s / 60:g} min is the limit (MAX_CALL_MINUTES), {limit_s - self.now():.0f} s "
                 "left -> the next reply wraps up, and the call ends after it")
        await asyncio.sleep(max(0.0, limit_s - self.now()))
        while self.now() < limit_s + WRAP_UP_GRACE_S:
            if self.failure is not None:
                return
            if self._hang_up_after is None and not self.busy():
                if self.live_line("goodbye", GOODBYES, self.languages.language):
                    self.say("call length: the limit is reached and the line is quiet -> saying goodbye and ending the call")
                    self._hang_up_after = "goodbye"
                    await asyncio.sleep(0.5)
                    continue
                voice = self.employee.clips
                clip = (goodbye_at(self.languages.language, self.rate, voice)
                        or goodbye_at(FALLBACK_LANGUAGE, self.rate, voice))
                self.say("call length: the limit is reached and the line is quiet -> "
                         + ("saying goodbye and ending the call" if clip else "ending the call"))
                if clip is None:
                    await self.close_stream()
                    return
                self._hang_up_after = "goodbye"
                self.play("goodbye", clip)
            await asyncio.sleep(0.5)
        self.say(f"call length: still not ended {WRAP_UP_GRACE_S:g} s after the limit; ending the call")
        await self.close_stream()

    def on_mark(self, marker: str) -> None:
        """Exotel echoed a mark, or Vobiz reported a checkpoint played (playedStream).

        A marker is the playback's name, or name#2, name#3 for one sent again after a clear
        (barge-in) voided the one before."""
        name = str(marker or "").split("#")[0]
        sent = self.marks_sent.get(marker)
        now = self.now()
        self.marks_back[marker] = now
        label, word = self.telephony.label, self.telephony.marker_word
        if sent:
            sent_at, ends_at = sent
            self.say(f"{label}: {word} {marker!r} back {now - sent_at:.2f} s after sending it "
                     f"({now - ends_at:+.2f} s vs. when playback should have finished)")
        else:
            self.say(f"{label}: {word} {marker!r} (not one we sent)")
        if marker in self._voided or self._markers.get(name, marker) != marker:
            self.say(f"   ({word} {marker!r} was voided by a clear: not the end of {name!r})")
            return
        if name == self._awaiting_mark:
            if self._pause is not None:
                self.say(f"barge-in: {name!r} had already played to the end; the caller's words "
                         f"will be a new turn")
                self._pause = None
                self._unpaused.set()
            if self.mode == "agent":
                self.finish_turn(name)
            if self._hang_up_after == name:
                self.spawn(self.close_stream(), "close")
                return
            self.listen()

    def on_cleared(self) -> None:
        """Vobiz has dropped the audio it had queued (clearedAudio): new audio may go out."""
        self._cleared.set()
        self.say(f"{self.telephony.label}: clearedAudio (queued audio dropped)")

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
        self.talk.reset()
        self._queue.put_nowait((name, source))

    def listen(self) -> None:
        self.state = "listening"
        self._awaiting_mark = None
        self._pause = None
        self._unpaused.set()
        self.detector.reset()
        self._listening_since = self.now()
        self.say("listening: say something, then pause")
        if self._held:  # the caller spoke over the greeting or a nudge: answer that now
            held, self._held = self._held, []
            text = " ".join(words for words, _, _ in held)
            self.say(f"answering what the caller said while the agent was speaking: {self.shown(text)}")
            self.start_turn(text, held[-1][1], held[-1][2])

    async def _send_loop(self) -> None:
        """Plays the queue in order. Each playback runs as its own task, so that barge-in can
        stop one (interrupt): cancelling it closes its source, and with it Groq's stream, the
        TTS and any web search still making that reply."""
        while True:
            name, source = await self._queue.get()
            if name in self._dropped:  # interrupted before it started playing
                with suppress(Exception):
                    await source.aclose()
                continue
            task = asyncio.create_task(self._send_one(name, source))
            self._sending = (name, task)
            try:
                await self._until_done_or_stopped(name, task)
            except asyncio.CancelledError:  # the call is over
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            finally:
                self._sending = None
            if task.done() and not task.cancelled():
                task.result()  # a broken socket ends the sender, as before

    async def _until_done_or_stopped(self, name: str, task: asyncio.Task) -> None:
        """Until a playback has finished or, once it has been stopped (barge-in), STOP_WAIT_S at
        most: closing Groq's stream, the TTS and a search should take no time, and one that does
        must not hold back what comes next. It then winds down on its own; finish() waits for it."""
        stopped_at = None
        while not task.done():
            await asyncio.wait({task}, timeout=0.1)
            if task.done() or not task.cancelling():
                continue
            now = self.now()
            stopped_at = now if stopped_at is None else stopped_at
            if now - stopped_at >= STOP_WAIT_S:
                log.warning("[%6.2f s] SLOW STOP: %r is still winding down %.1f s after it was stopped; "
                            "what comes next goes out without waiting for it", now, name, now - stopped_at)
                self._tasks.append(task)
                return

    async def _send_one(self, name: str, source) -> None:
        loop = asyncio.get_running_loop()
        chunker = self.telephony.chunker(self.rate)
        per_chunk = self.seconds(chunker.chunk_bytes)
        sent = 0

        async def send(chunk: bytes) -> None:
            nonlocal sent
            # Keep SEND_LEAD_S queued at the provider, no more; if the TTS is slower than
            # real time there is nothing to wait for and the chunk goes straight out.
            # Counted from the provider's playback clock, not from the first chunk: a
            # reply with a gap in it (a web search, a Groq retry) used to be sent in one
            # burst after the gap and timed as if it had played without one, so on 5 Dec
            # the agent went back to listening 2 s before reply-7 had finished.
            while True:
                if not self._unpaused.is_set():  # the caller is talking over it: hold the rest
                    await self._unpaused.wait()
                elif not self._cleared.is_set():  # Vobiz: nothing new before clearedAudio
                    await self.cleared()
                elif (delay := self._play_until - SEND_LEAD_S - loop.time()) > 0:
                    await asyncio.sleep(delay)
                else:
                    break
            if not sent:
                self.first_audio_out = self.now()
            # Counted before it goes, so that a pause while it is on its way includes it.
            starts = max(self._play_until, loop.time())
            self._play_until = starts + per_chunk
            self._recent_out.append((chunk, self._play_until))
            self._sent_s[name] = self._sent_s.get(name, 0.0) + per_chunk
            await self.ws.send_text(self.telephony.play_audio(chunk))
            self._barged_at = None  # the caller hears the agent again
            self.record_out(chunk, starts)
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
            if (failure := failures.found(exc)) is not None:
                self.provider_failed(failure)  # no traceback: the one CALLS FAILING line says it
            elif not self.line_gone(exc):
                self.say(f"ERROR while producing {name!r}: {type(exc).__name__}: {exc}")
                self.errors.append(f"{name}: {type(exc).__name__}: {exc}")

        duration = sent * per_chunk
        self.playbacks.append((name, duration))
        if self.line_closed:  # the caller hung up while it played: no marker, nothing more to send
            self.say(f"the line closed while {name!r} was going out: {duration:.2f} s of it had been sent")
            return
        self.say(f"sent {name!r}: {duration:.2f} s in {sent} x {chunker.chunk_bytes}-byte chunks, "
                 f"then {self.telephony.marker_word}")
        await self.send_marker(name)

    def line_gone(self, exc: BaseException) -> bool:
        """`exc` is a send failing because the provider has closed the socket: the caller hung up
        while the agent spoke. Until 9 Dec 2026 each such call logged two ERRORs and a traceback
        ("Cannot call "send" once a close message has been sent")."""
        closed = self.line_closed or isinstance(exc, WebSocketDisconnect) or (
            isinstance(exc, RuntimeError) and "close message has been sent" in str(exc))
        if closed:
            self.line_closed = True
        return closed

    def record_out(self, chunk: bytes, starts: float) -> None:
        """Keep what was sent for the _out.wav, and when it plays (`starts`, event-loop time):
        the outbound recording has no gaps in it, so the dashboard needs these times to lay it
        over the caller's audio (the recording's timeline, written with CALLS_TO_PG=1)."""
        at = self.now() + (starts - asyncio.get_running_loop().time())
        if abs(at - self._out_next) > 0.005:  # after a gap, or a clear that dropped what was queued
            self._out_segments.append((len(self.outbound), round(at, 3)))
        self.outbound.extend(chunk)
        self._out_next = at + self.seconds(len(chunk))

    async def send_marker(self, name: str) -> None:
        """Ask the provider to report once everything sent so far has played, with a timer in
        case it never does. A marker voided by a clear is replaced by name#2, name#3."""
        count = sum(1 for m in self.marks_sent if m.split("#")[0] == name)
        marker = self._markers[name] = name if not count else f"{name}#{count + 1}"
        await self.ws.send_text(self.telephony.playback_marker(marker))
        remaining = max(0.0, self._play_until - asyncio.get_running_loop().time())
        self.marks_sent[marker] = (self.now(), self.now() + remaining)
        self.spawn(self._mark_fallback(name, marker, remaining + MARK_GRACE_S), f"mark-fallback {marker}")

    async def _mark_fallback(self, name: str, marker: str, after: float) -> None:
        loop = asyncio.get_running_loop()
        await asyncio.sleep(after)
        # A paused reply has not finished playing; once it carries on, it needs time to.
        while self._awaiting_mark == name and (self._pause is not None or self._resuming
                                               or loop.time() < self._play_until + MARK_GRACE_S - 0.05):
            await asyncio.sleep(0.1)
        if (self._awaiting_mark == name and self._markers.get(name) == marker and marker not in self._voided
                and marker not in self.marks_back):
            self.say(f"no mark back for {marker!r} within {after:.1f} s; carrying on anyway")
            if self.mode == "agent":
                self.finish_turn(name)
            if self._hang_up_after == name:
                await self.close_stream()
                return
            self.listen()

    async def cleared(self) -> None:
        """Wait for Vobiz's clearedAudio: audio sent before it "can race the flush and be
        partially dropped". Not for long; without it, carry on."""
        if self._cleared.is_set():
            return
        try:
            await asyncio.wait_for(self._cleared.wait(), CLEAR_ACK_WAIT_S)
        except TimeoutError:
            self.say(f"no clearedAudio within {CLEAR_ACK_WAIT_S:g} s of clearAudio; sending audio anyway")
            self._cleared.set()

    # ----------------------------------------------------------------- barge-in

    def interruptible(self) -> bool:
        """The caller can stop what is playing: a reply, on a provider with barge-in on. Not
        the greeting or a nudge (what the caller says over them is answered afterwards), and
        never the goodbye."""
        return self.barge_in and (self._awaiting_mark or "").startswith("reply-")

    def over_playback(self, pcm: bytes) -> None:
        """The line's audio while the agent's plays: pause a reply the caller talks over."""
        ours = self._pause is None and asyncio.get_running_loop().time() < self._play_until
        for event in self.talk.feed(pcm, our_audio_playing=ours):
            if event == "pause" and self._pause is None and not self._resuming and self.interruptible():
                self.pause_reply()
            elif event == "talking" and self._pause is not None:
                self._pause.signs = True

    def pause_reply(self) -> None:
        """Stop the agent's audio at once: send nothing more, and have the line drop what it
        has queued. Whether the rest is played or dropped, the caller's words decide."""
        name = self._awaiting_mark or ""
        now = asyncio.get_running_loop().time()
        self._unpaused.clear()
        tail = [chunk for chunk, ends in self._recent_out if ends > now]
        self._recent_out.clear()
        cleared_s = max(0.0, self._play_until - now)
        marker = self._markers.get(name)
        if not cleared_s or (marker and marker in self.marks_back):
            marker = None  # nothing was queued: a marker already sent will come back as played
        if cleared_s:
            self._play_until = now
            if self.telephony.confirms_clear:
                self._cleared.clear()
            if marker:
                self._voided.add(marker)
            self.spawn(self.ws.send_text(self.telephony.clear_audio()), "clear")
        sound = self.talk.sound
        self._pause = pause = Pause(name, self.now(), tail, cleared_s, marker,
                                    level=sound.peak if sound else 0.0, threshold=self.talk.threshold)
        self.say(f"barge-in: the caller's voice over {name!r} (peak level {pause.level:.0f}, threshold "
                 f"{pause.threshold:.0f}) -> paused"
                 + (f", {cleared_s:.2f} s of queued audio cleared" if cleared_s else ", nothing was queued"))
        self.spawn(self._watch_pause(pause), f"pause {name}")
        if self._barged_at is None:
            self._barged_at = self.now()
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = self.spawn(self._watch_stuck(), "barge-in watchdog")

    async def _watch_pause(self, pause: Pause) -> None:
        """Carry on with a paused reply if the caller's voice comes to nothing: quiet again,
        and no words from Sarvam."""
        while self._pause is pause:
            await asyncio.sleep(0.05)
            if self._pause is not pause:
                return
            waited, quiet = self.now() - pause.at, self.talk.quiet_ms / 1000
            if waited >= MAX_PAUSE_S:
                self.interrupt(None, why=f"the caller is still talking after {MAX_PAUSE_S:g} s")
                return
            if waited >= RESUME_AFTER_S and quiet >= (WAIT_FOR_WORDS_S if pause.signs else RESUME_AFTER_S):
                await self.resume_reply("no words came" if not pause.signs else "Sarvam sent no words")
                return

    async def resume_reply(self, why: str) -> None:
        """The caller's voice did not mean stop: play the rest of the reply, starting with what
        the line dropped when it paused."""
        pause, self._pause = self._pause, None
        if pause is None:
            return
        self._resuming = True
        try:
            self.barge_ins["carried on"] += 1
            self.say(f"barge-in: {why} -> carrying on with {pause.name!r} after {self.now() - pause.at:.1f} s"
                     + (f"; the {pause.cleared_s:.2f} s the line dropped goes out again" if pause.tail else "")
                     + f" (sound: peak level {pause.level:.0f}, threshold {pause.threshold:.0f})")
            bus.turn_update(self.call_id, self.turn_number(pause.name),
                            guards=[f"barge-in: paused, then carried on ({why})"])
            if pause.name != self._awaiting_mark:
                return
            loop = asyncio.get_running_loop()
            if pause.tail:
                await self.cleared()
                for chunk in pause.tail:
                    starts = max(self._play_until, loop.time())
                    self._play_until = starts + self.seconds(len(chunk))
                    self._recent_out.append((chunk, self._play_until))
                    await self.ws.send_text(self.telephony.play_audio(chunk))
                    self._barged_at = None
                    self.record_out(chunk, starts)
                    self.out_chunks += 1
            if pause.marker:  # voided by the clear: the end of the reply needs a new one
                await self.send_marker(pause.name)
        finally:
            self._resuming = False
            if self._pause is None:
                self._unpaused.set()

    def echo(self, transcript: str) -> str | None:
        """Why Sarvam's words, heard while our audio plays, are our own voice coming back and
        not the caller's, if they are: no voice was on the line, or they are mostly our words
        and no loud voice was (barge_in.LOUD_VOICE). Echo is ignored completely: it starts no
        turn, pauses or stops nothing, does not count towards the call's language and does not
        show that the caller is there."""
        if not self.barge_in or self.state != "playing" or not transcript.strip():
            return None
        if self.talk.heard_ms < barge_in.HEARD_MIN_MS:
            return "no voice on the line"
        if not self.talk.loud and barge_in.sounds_like_echo(transcript,
                                                             self.playback_text(self._awaiting_mark or "")):
            return "the agent's own words"
        return None

    def heard_over(self, transcript: str, language: str, at: float) -> None:
        """Sarvam's words for something the caller said while the agent's audio played (echo
        never gets here: on_stt_event drops it)."""
        name = self._awaiting_mark or ""
        ours = self.playback_text(name)
        if name.startswith(HELD):
            self._held.append((transcript, language, at))
            self.say(f"   (heard over {name!r}: answered once it has played): {self.shown(transcript)}")
            return
        if not self.interruptible():
            self.say(f"   (heard while the agent was speaking, ignored): {self.shown(transcript)}")
            return
        # Only a reply the caller has heard some of can be talked over. Words into the silence
        # while it is still being made ("Hello?" during a Groq retry) leave it alone, unless they
        # hold a stop word or are a real addition (MANY_WORDS): those still stop it, and are
        # answered with the question as one. On 5 Dec 14 of the 22 pauses came before any audio,
        # and each restart was another request against Groq's per-minute token limit.
        pause = self._pause
        talked_over = pause is not None and self._sent_s.get(name, 0.0) > pause.cleared_s
        heard_s = self._sent_s.get(name, 0.0) - (pause.cleared_s if pause is not None else 0.0)
        result = barge_in.verdict(transcript, languages=barge_in.lists_for(self.languages.current),
                                  paused=talked_over, heard_ms=self.talk.heard_ms, ours=ours,
                                  ends_call=detect_exit_intent(transcript) is not None, loud=self.talk.loud,
                                  spoke_ms=self.spoke_ms(at), nothing_heard=self.noisy_line and heard_s <= 0)
        if result.stop:
            self.interrupt(transcript, language, at, result.why)
        elif self._pause is not None:
            self.spawn(self.resume_reply(result.why), "resume")
        else:
            self.barge_ins["talked over"] += 1
            self.say(f"barge-in: {result.why} over {name!r} -> carrying on: {self.shown(transcript)}")

    def interrupt(self, transcript: str | None, language: str = "", at: float = 0.0, why: str = "") -> None:
        """Stop the reply for good: the LLM, the TTS and any web search still making it stop, the
        call's memory keeps only the part the caller heard, and their words are answered."""
        name = self._awaiting_mark or ""
        if self._pause is None:
            self.pause_reply()
        pause, self._pause = self._pause, None
        heard_s = max(0.0, self._sent_s.get(name, 0.0) - pause.cleared_s)
        making = self._sending is not None and self._sending[0] == name and not self._sending[1].done()
        if making:
            self._sending[1].cancel()
        elif name not in self._markers:  # still in the queue
            self._dropped.add(name)
        heard = self.heard_text(name, heard_s, finished=not making)
        self.barge_ins["interrupted"] += 1
        self.say(f"barge-in: {why} -> {name!r} stopped after {heard_s:.1f} s of the "
                 f"{self._sent_s.get(name, 0.0):.1f} s sent"
                 + (f"; {self.llm_name} and the TTS were still making it, and are stopped" if making else "")
                 + (f"; the caller heard: {heard!r}" if heard else "; the caller heard none of it"))
        if heard and self.location.note_reply(heard):
            self.say("the agent asked which city the caller is in: the answer will not be logged or stored")
        self.finish_turn(name, heard=heard, heard_s=heard_s)
        self.listen()
        if transcript:
            self.start_turn(transcript, language, at, barged=True)

    async def _watch_stuck(self) -> None:
        """The barge-in watchdog. After the caller talks over the agent, the agent must speak
        again: the rest of its reply, or an answer to what they said. If none of its audio has
        gone out RESCUE_AFTER_S after the barge-in while a reply is owed, it is stuck: rescue()."""
        while self._barged_at is not None:
            await asyncio.sleep(0.25)
            barged, name = self._barged_at, self._awaiting_mark or ""
            if barged is None:
                return
            if self.state != "playing" or not name.startswith("reply-"):
                continue  # nothing owed now: listening (the nudges keep watch), or a line of ours playing
            now, marks = self.now(), self._turns.get(name) or {}
            if (now - barged >= RESCUE_AFTER_S and now - marks.get("transcript", 0.0) >= RESCUE_TURN_S
                    and self._speech_started is None and self.talk.quiet_ms >= RESCUE_QUIET_S * 1000):
                self.rescue(name, now - barged)
                return

    @property
    def tts_name(self) -> str:
        """Who makes the agent's voice: "Sarvam" (Bulbul) or "Cartesia"."""
        return getattr(self.tts, "provider", None) or ("Sarvam" if self.employee.voice.backend == "sarvam"
                                                         else self.employee.voice.backend.capitalize())

    def provider_failed(self, failure: failures.Failure) -> None:
        """A paid service has stopped serving the agent: its credit is used up or it refused the
        key (voice_agent/failures.py). Trying again in this call cannot help, and silence is the
        worst answer, so the caller hears the cached call-back line ("Sorry, we're having
        trouble. Please call back in a minute.") and the call ends. Not through the live TTS:
        that may be what failed, and it is Sarvam's credit for both on this line.

        One clear ERROR line says what failed and how to fix it; the call's record carries it
        (calls.failure), and the dashboard's Home shows it in red until a call goes through.
        Once per call: what else fails after it is the same failure."""
        if self.failure is not None:
            return
        self.failure = failure
        self.errors.append(f"CALLS FAILING: {failure.headline} ({failure.service})")
        clip, which = self.call_back_clip()
        # ACTION_TRACKING: the exit did not serve the call, so it is a failed run, whatever the clip did. Only the
        # kind of service is kept (a fixed list), not the provider's message.
        self.tracker.note(action_tracking.PROVIDER_EXIT, "failed", time.time(), 0, category="provider_error",
                          summary=("a paid service stopped serving the call"
                                   + (f": {failure.service}" if failure.service in action_tracking.SERVICES else "")
                                   + ("; the call-back line played" if clip else "; no call-back line to play")),
                          detail="the provider refused the agent", key="provider_exit")
        log.error("[%6.2f s] CALLS FAILING: %s. %s refused this call: %s. %s; to fix it, %s.",
                  self.now(), failure.headline, failure.service[0].upper() + failure.service[1:], failure.detail.rstrip(". "),
                  f"Playing the cached {which} and ending the call" if clip else "No cached clip to play: ending the call",
                  failure.fix)
        if self.call_id:
            bus.turn_update(self.call_id, max(1, self._turn_count), guards=[f"CALLS FAILING: {failure.headline}"])
        if clip is None:
            self.spawn(self.close_stream(), "close")
            return
        self._pause, self._carry = None, ""
        self._unpaused.set()
        self._hang_up_after = "call-back"

        async def call_back():
            # The deadline runs from when the line starts to play: a long greeting may still be
            # ahead of it. FAILED_CALL_MAX_S is for a line that never gets to play at all.
            self.spawn(self._end_by(CALL_BACK_DEADLINE_S), "call-back deadline")
            yield clip

        self.play_stream("call-back", call_back())
        self.spawn(self._end_by(FAILED_CALL_MAX_S), "failed-call deadline")

    def track_line(self, capability_id: str, played: bool, what: str) -> None:
        """ACTION_TRACKING: a recorded line was chosen for a call that ends at once (busy, closed). Succeeded when the
        clip was started; failed when there was none and the call ended without a word."""
        if played:
            self.tracker.note(capability_id, "succeeded", time.time(), 0, summary=f"the {what} was played, then the call ended",
                              key=what.split()[0])
        else:
            self.tracker.note(capability_id, "failed", time.time(), 0, category="no_clip",
                              summary=f"no recorded {what}: the call ended without one", detail="no clip to play",
                              key=what.split()[0])

    def answer_busy(self) -> None:
        """CREDITS=1 and the business has no credit left: the busy line, in the employee's own
        voice ("Sorry, we're busy right now. We'll call you back shortly."), then the call ends.
        Nothing paid is used: no speech recognition, no LLM, no TTS, no barge-in; the caller's
        number goes to Leads as "Missed – no credit" with the call's record. Without a recorded
        busy line, the call-back line or the goodbye plays instead; without any clip, the call
        ends at once rather than leave the caller in silence."""
        self.barge_in = False
        clip, which = self.busy_clip()
        log.warning("[%6.2f s] NO CREDIT: %s's workspace has no credit left; %s, then the call ends "
                    "(the caller goes to Leads as \"Missed - no credit\")", self.now(), self.employee.id,
                    f"playing the cached {which}" if clip else "no clip to play")
        bus.turn_update(self.call_id, 1, guards=["NO CREDIT: busy line, call ended"])
        self.track_line(action_tracking.BUSY, clip is not None, "busy line")  # ACTION_TRACKING
        if clip is None:
            self.spawn(self.close_stream(), "close")
            return
        self._hang_up_after = "busy"
        self.play("busy", clip)
        self.spawn(self._end_by(NO_CREDIT_MAX_S), "no-credit deadline")

    def answer_closed(self) -> None:
        """Nobody answers the dialled number (routing.Picked.closed: its employee is paused, it has
        none, or who answers it cannot be found): the closed line ("Sorry, we can't take your call
        right now. Please call again later."), then the call ends. As with the busy line, nothing
        paid is used; the call is written as "Missed – employee paused" (not a lead) when the number
        is a workspace's. Without a recorded closed line the call ends at once: no other line fits
        (the busy line promises a call back), and no other business's employee may answer."""
        self.barge_in = False
        clip, which = self.closed_clip()
        log.warning("[%6.2f s] CLOSED: nobody answers this number now; %s, then the call ends", self.now(),
                    f"playing the cached {which}" if clip else
                    "no closed clip recorded (generate_goodbyes.py --missing), so it ends at once")
        bus.turn_update(self.call_id, 1, guards=["CLOSED: employee paused or missing, closed line, call ended"])
        self.track_line(action_tracking.CLOSED, clip is not None, "closed line")  # ACTION_TRACKING
        if clip is None:
            self.spawn(self.close_stream(), "close")
            return
        self._hang_up_after = "closed"
        self.play("closed", clip)
        self.spawn(self._end_by(NO_CREDIT_MAX_S), "closed deadline")

    def closed_clip(self) -> tuple[bytes | None, str]:
        """(the clip a closed call plays, what it is, for the log): the closed line in the employee's
        first language, else English, in its own voice; else in the server's own voice (EMPLOYEE's
        clip set, the router's fallback)."""
        languages = busy_languages(self.employee)
        server = getattr(getattr(self.router, "fallback", None), "clips", self.employee.clips)
        for voice in dict.fromkeys((self.employee.clips, server)):
            for code in languages:
                if (clip := closed_at(code, self.rate, voice)) is not None:
                    return clip, f"closed line ({code}, {voice})"
        return None, ""

    def busy_clip(self) -> tuple[bytes | None, str]:
        """(the clip a no-credit call plays, what it is, for the log): the busy line in the
        employee's first language, else English; else the call-back line; else the goodbye."""
        voice = self.employee.clips
        languages = busy_languages(self.employee)
        for code in languages:
            if (clip := busy_at(code, self.rate, voice)) is not None:
                return clip, f"busy line ({code})"
        for code in languages:
            if (clip := call_back_at(code, self.rate, voice)) is not None:
                return clip, f"call-back line ({code}; this voice has no busy clip yet: generate_goodbyes.py --missing)"
        for code in languages:
            if (clip := goodbye_at(code, self.rate, voice)) is not None:
                return clip, f"goodbye ({code}; this voice has no busy clip yet: generate_goodbyes.py --missing)"
        return None, ""

    def call_back_clip(self) -> tuple[bytes | None, str]:
        """(the clip to end a failing call with, what it is, for the log): the call-back line in
        the caller's language, else in English, else the goodbye (better than silence), else
        nothing. All recorded in the employee's own voice set (generate_goodbyes.py)."""
        language, voice = self.languages.language or FALLBACK_LANGUAGE, self.employee.clips
        for code in dict.fromkeys((language, FALLBACK_LANGUAGE)):
            if (clip := call_back_at(code, self.rate, voice)) is not None:
                return clip, f"call-back line ({code})"
        for code in dict.fromkeys((language, FALLBACK_LANGUAGE)):
            if (clip := goodbye_at(code, self.rate, voice)) is not None:
                return clip, f"goodbye ({code}; this voice has no call-back clip yet: run generate_goodbyes.py --missing)"
        return None, ""

    def rescue(self, name: str, silent_s: float) -> None:
        """The agent is stuck after a barge-in: log the state it is stuck in as a WARNING (and
        an ERROR line in the call summary), drop the stuck reply, ask the caller to say it
        again in their language, and listen. This must never hide the bug that got it here.
        The second time in a call, the line asks them to call back in a minute, and the call
        ends after it: a call stuck twice is likely to be stuck again."""
        if self.failure is not None:  # the call-back clip is already on its way, and the call ends
            return
        marks = self._turns.pop(name, None) or {}
        sending = self._sending
        making = sending is not None and sending[0] == name and not sending[1].done()
        where = ("being made" if making else f"queued behind {sending[0]!r}, which has not let go of the line"
                 if sending is not None else "queued")
        stage = (f"{self.llm_name} had sent no word of it" if "llm_first" not in marks
                 else "the TTS had sent no audio for it" if "tts_first" not in marks
                 else "its audio was made but not sent")
        language = self.languages.language
        asked = self.now() - marks.get("transcript", 0.0)
        self.barge_ins["rescued"] += 1
        times = self.barge_ins["rescued"]
        hang_up = times >= RESCUES_BEFORE_HANG_UP
        self.errors.append(f"STUCK after barge-in: {silent_s:.1f} s silent; {name} {where}, {stage}")
        log.warning("[%6.2f s] STUCK AFTER BARGE-IN%s: none of the agent's audio for %.1f s since the caller "
                    "talked over it. %r is %s; %s %.1f s after it was asked for%s; %.1f s of it sent, %d more "
                    "playback(s) queued. Dropping it and %s (%s).",
                    self.now(), f" AGAIN ({times} times in this call)" if times > 1 else "", silent_s, name, where,
                    stage, asked, ", and it is paused" if self._pause else "", self._sent_s.get(name, 0.0),
                    self._queue.qsize(), "asking the caller to call back, then ENDING THE CALL" if hang_up
                    else "asking the caller to say it again", language)
        bus.turn_update(self.call_id, self.turn_number(name), interrupted=True,
                        reply=("(stuck after a barge-in again: the caller was asked to call back, call ended)"
                               if hang_up else "(stuck after a barge-in: the caller was asked to say it again)"),
                        guards=[f"STUCK after barge-in: {silent_s:.1f} s silent ({stage})"])
        # Stop the LLM, the TTS and a search still making it, or drop it from the queue. None of it
        # was heard, so nothing goes into memory; the caller will say their words again, so
        # they are not kept to join the next ones either.
        if making:
            sending[1].cancel()
        elif name not in self._markers:
            self._dropped.add(name)
        self._pause, self._carry, self._barged_at = None, "", None
        self._unpaused.set()
        if hang_up:
            line, texts = "call-back", CALL_BACK
            self._hang_up_after = line
            self.spawn(self._end_by(CALL_BACK_DEADLINE_S), "call-back deadline")
        else:
            line, texts = f"say-again-{times}", SAY_AGAIN
        text = texts.get(language, texts[FALLBACK_LANGUAGE])
        self.play_stream(line, self.speak_line(line, text, language))

    def move_on(self, kept: str, language: str) -> str:
        """What is said when the question guard has cut every question out of a reply (`kept`:
        what is left of it): that, and a question that leaves the next step to the caller
        (style.MOVE_ON), never "say that again" to a caller who answered clearly. The opening
        "okay" only when nothing is left; the question only while the caller has heard it fewer
        than it may be (questions.most_asks: once, for "anything else?")."""
        okay, question = MOVE_ON.get(language, MOVE_ON[FALLBACK_LANGUAGE])
        parts = [kept or okay]
        if self.asked.times(question) < questions.most_asks(question):
            parts.append(question)
        line = " ".join(parts)
        self.say(f"QUESTION GUARD: no question left in the reply; saying {line!r} instead")
        return line

    def live_line(self, name: str, texts: dict[str, str], language: str) -> bool:
        """LIVE_LINES: `name` ("goodbye", "nudge-1") said live in the employee's own voice, from
        `texts` (English when there is none in `language`), for a voice with no recorded lines of its
        own (EmployeeConfig.live_lines). False when it is not, and the recording is played instead."""
        if not self.employee.live_lines or self.tts is None or self.failure is not None:
            return False
        text = texts.get(language) or texts[FALLBACK_LANGUAGE]
        self.live_chars += len(text)
        self.say(f"LIVE LINE: {name} spoken live in {self.employee.voice.speaker}'s voice, {len(text)} characters "
                 f"(a recording would cost nothing here): {text!r}")
        self.play_stream(name, self.speak_line(name, text, language))
        return True

    async def speak_line(self, name: str, text: str, language: str):
        """One of the watchdog's lines, through the live TTS. The TTS may be what is stuck, so it
        is given LINE_AUDIO_WAIT_S for each piece of audio: after that the line ends where it is
        (an ERROR in the log) and the call goes on, or ends after the call-back line."""
        async with aclosing(self.speak(_one(text), language, {"name": name})) as audio:
            while True:
                try:
                    async with asyncio.timeout(LINE_AUDIO_WAIT_S):
                        chunk = await anext(audio, None)
                except TimeoutError:
                    self.errors.append(f"{name}: no TTS audio for {LINE_AUDIO_WAIT_S:g} s")
                    log.error("[%6.2f s] the TTS sent no audio for %r in %g s; giving up on it",
                              self.now(), name, LINE_AUDIO_WAIT_S)
                    return
                if chunk is None:
                    return
                yield chunk

    async def _end_by(self, deadline_s: float) -> None:
        """End the call this long from now whatever is holding it up: after the call-back line
        it ends on the line's mark, but a stuck send loop could keep that from ever coming."""
        await asyncio.sleep(deadline_s)
        log.warning("[%6.2f s] the call-back line has not finished %g s after it was queued; ending the "
                    "call anyway", self.now(), deadline_s)
        await self.close_stream()

    def heard_text(self, name: str, heard_s: float, finished: bool) -> str:
        """The part of a reply the caller heard, from how long it played. The TTS gives no word
        timings, so it is proportional: to the reply's own pace if all of it was made, else to
        the call's pace so far. Cut back to the last whole word."""
        marks = self._turns.get(name)
        text = "".join(marks["spoken"]).strip() if marks else ""
        total_s = self._sent_s.get(name, 0.0)
        if not text or heard_s <= 0:
            return ""
        pace = len(text) / total_s if finished and total_s else self.chars_per_s()
        chars = int(heard_s * pace)
        if chars >= len(text):
            return text
        cut = text[:chars + 1]
        return cut[:cut.rfind(" ")].strip() if " " in cut else ""

    def chars_per_s(self) -> float:
        """How fast this call's voice speaks, from the replies played to the end."""
        chars, seconds = sum(c for c, _ in self._speech_rate), sum(s for _, s in self._speech_rate)
        return chars / seconds if seconds else DEFAULT_CHARS_PER_S

    def playback_text(self, name: str) -> str:
        """What the agent is saying in playback `name`, to tell its echo from the caller."""
        if name in self._turns:
            return "".join(self._turns[name]["spoken"])
        if name == "prompt":
            return self.first_line
        if name.startswith("nudge-"):
            return f"{self.employee.nudge_text} {NUDGE_TEXTS.get(self.languages.language, '')}"
        return ""

    @staticmethod
    def turn_number(name: str) -> int:
        tail = name.rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else 0

    # --------------------------------------------------------------------- stt

    async def _transcribe_loop(self) -> None:
        """Stream the caller's audio to Sarvam at the phone's own 8 kHz. No conversion:
        Sarvam accepts 8 kHz, and upsampling a phone line invents nothing."""
        from voice_agent.stt import SarvamSTT

        settings = load_settings()
        areas = self.employee.stt_keyterms if stt_keyterms_on() else ()
        self._keyterms = tuple(areas)
        self.silence_ms = silence_ms()
        stt = self.stt_client = SarvamSTT(settings.sarvam_api_key, sample_rate=self.rate,
                                          silence_duration_ms=self.silence_ms, keyterms=areas)
        self.say(f"STT: Sarvam {stt.model}, {self.rate} Hz, silence_duration_ms={self.silence_ms}"
                 + ("" if self.silence_ms == SILENCE_DURATION_MS else " (STT_SILENCE_MS)") + "; keyterms: "
                 + (f"{len(stt.keyterms)} (business name and areas)" if stt.keyterms else
                    "off (STT_KEYTERMS)" if self.employee.stt_keyterms else "none (no business name or areas)"))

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
            failure = failures.classify(exc, "Sarvam", "speech recognition")
            if failure is not None and self.mode == "agent":
                self.provider_failed(failure)
            else:
                self.say(f"STT ERROR: {self.stt_error}")

    def on_stt_event(self, event) -> None:
        now = self.now()
        if event.kind == "speech_start":
            self._speech_started = now
            self.say("STT: speech started (Sarvam VAD)")
            if self._pause is not None:
                self._pause.signs = True
        elif event.kind == "speech_end":
            began = self._speech_started if self._speech_started is not None else now
            self.speech_spans.append((began, now))
            self._speech_started = None
            self._last_speech_end = now
            self.say(f"STT: end of speech after {now - began:.2f} s of speech (Sarvam VAD)")
        elif event.kind == "final":
            text = self.fuller_final(event)
            if why := self.echo(text):
                self.barge_ins["echo"] += 1
                self.say(f"STT FINAL [{event.language}] over {self._awaiting_mark!r}: {why}, so echo; "
                         f"ignored completely (no turn, the language unchanged): {self.shown(text)}")
                return
            gap = f", {now - self.finals[-1][0]:.2f} s after the previous one" if self.finals else ""
            settled = self.languages.observe(event.language, text)
            self.finals.append((now, text, event.language or ""))
            label = f"{event.language}"
            if base_language(event.language) != settled:
                label += f" -> answering in {settled}"
            if self.languages.lost:
                label += ", they don't understand: asking which language they prefer"
            idx = getattr(event, "utterance_idx", None)
            self.say(f"STT FINAL #{len(self.finals)} [{label}]" + (f" (utterance {idx})" if idx is not None else "")
                     + f"{gap}: {self.shown(text)}")
            self._stt_language = event.language or ""
            self._nudges = 0  # the caller is there after all
            if self.mode == "agent":
                self.start_turn(text, settled, now)
        elif event.kind == "partial":
            if event.text.strip():
                self._partial = (getattr(event, "utterance_idx", None), event.text)
            if self._pause is not None and barge_in.words(event.text):
                self._pause.signs = True
            if now - self._last_partial_log > 1.0:
                self._last_partial_log = now
                self.say(f"STT partial: {self.shown(event.text)}")

    def fuller_final(self, event) -> str:
        """Sarvam's final for an utterance, or its last partial when that has more words in the
        same script (STT_FINALS: over a third more, and a keyterm the partial lacks is not
        counted in the final). On 9 Dec 2026 a caller's full sentences (partials "I mean, exactly. I
        speak", "I want to learn") came back as the final "Hello.", twice. A partial in another
        script is not used: with language_code=auto the partials are often an English
        rendering of Telugu or Kannada speech that the final then gives in its own script."""
        partial, self._partial = self._partial, None
        final = event.text or ""
        if partial is None or partial[0] != getattr(event, "utterance_idx", None):
            return final
        text = partial[1].strip()
        if self.stt_finals and (added := keyterm_sentences(final, self._keyterms, text)):
            self.say(f"STT: the final for utterance {partial[0]} has {' '.join(added)!r}, a keyterm its partial "
                     f"does not have; left out (STT_FINALS)")
            final = " ".join(s for s in questions.sentences(final) if s not in added)
        if self.keyterm_swaps:
            final, swaps = keyterm_swaps(final, self._keyterms, text)
            for keyterm, put in swaps:
                self.say(f"STT: the final for utterance {partial[0]} has {keyterm!r} where its partial heard "
                         f"{put!r}; using the partial's words (KEYTERM_SWAPS)")
        if self.stt_finals:
            if len(barge_in.words(final)) >= FULLER_SHARE * len(barge_in.words(text)):
                return final
        elif len(barge_in.words(text)) <= len(barge_in.words(final)):
            return final
        if barge_in.words(final) and script_of(text) != script_of(final):
            return final
        self.fuller_partials += 1
        self.say(f"STT: the final for utterance {partial[0]} has fewer words than its last partial; "
                 f"using the partial ({self.shown(final)} -> {self.shown(text)})")
        return text

    @property
    def llm_name(self) -> str:
        """The LLM's provider, for the log ("Sarvam", "Groq"): the barge-in lines said "Groq" on
        every call, also after the line moved to Sarvam's LLM."""
        return str(getattr(self.llm, "provider", "") or "the LLM")

    def spoke_ms(self, at: float) -> int:
        """How long the caller spoke for the words Sarvam finalised at `at`: the VAD span that
        ended last, if it ended at most SPAN_FOR_FINAL_S before them (0 if none did)."""
        if self.speech_spans:
            began, ended = self.speech_spans[-1]
            if 0.0 <= at - ended <= SPAN_FOR_FINAL_S:
                return int(round((ended - began) * 1000))
        return 0

    # ------------------------------------------------------------------- agent

    def start_turn(self, transcript: str, language: str, at: float, barged: bool = False,
                   waited: bool = False) -> None:
        """One caller utterance -> one spoken reply. Runs as its own task so the websocket
        keeps reading while Groq and Cartesia work. `waited`: a half-sentence that waited for
        the rest and got none (WAIT_FOR_REST)."""
        transcript = transcript.strip()
        if self.failure is not None:
            self.say(f"   (heard after {self.failure.headline}; the call is ending, not answered): "
                     f"{self.shown(transcript)}")
            return
        if not transcript:
            if self._pause is not None:
                self.spawn(self.resume_reply("Sarvam heard no words"), "resume")
            return
        if self.state != "listening":
            if self.barge_in:
                self.heard_over(transcript, language, at)
            else:
                self.say(f"   (heard while the agent was speaking, ignored): {self.shown(transcript)}")
            return
        if self._turn_task and not self._turn_task.done():
            self.say(f"   (a turn is already running, ignored): {self.shown(transcript)}")
            return
        if self._unfinished and not waited:  # the rest of a half-sentence
            self.say(f"   (the rest of {self.shown(self._unfinished)}: answering both together)")
            transcript, self._unfinished = f"{self._unfinished} {transcript}", ""
        elif not waited and not barged and wait_for_rest_on() and barge_in.unfinished(transcript):
            self._unfinished = transcript
            self.say(f"   (only the start of a sentence: {self.shown(transcript)}; waiting up to "
                     f"{UNFINISHED_WAIT_S:g} s for the rest)")
            self.spawn(self.wait_for_rest(language, at), "unfinished")
            return
        if self._carry:  # they cut off the last reply before hearing any of it: one question
            self.say(f"   (with the words of the turn they interrupted: {self.shown(self._carry)})")
            transcript, self._carry = f"{self._carry} {transcript}", ""
        # Right after the agent asked which city the caller is in, these words are the answer.
        city_answer = self.location.take_answer(transcript)
        self._turn_task = self.spawn(self.run_turn(transcript, language, at, city_answer, barged),
                                     f"turn {self._turn_count + 1}")

    async def wait_for_rest(self, language: str, at: float) -> None:
        """A half-sentence waits for the rest (WAIT_FOR_REST): UNFINISHED_WAIT_S with no more
        speech, or until the caller's next words arrive, at most UNFINISHED_MAX_WAIT_S. The next
        final takes it (start_turn); if none comes, it is answered on its own."""
        held_at = self.now()
        while self._unfinished:
            waited = self.now() - held_at
            more = self._speech_started is not None or (self._last_speech_end or 0.0) > held_at
            if waited >= UNFINISHED_MAX_WAIT_S or (waited >= UNFINISHED_WAIT_S and not more):
                break
            await asyncio.sleep(0.1)
        if not self._unfinished:
            return
        held, self._unfinished = self._unfinished, ""
        self.say(f"   (no more words after {self.shown(held)} in {self.now() - held_at:.1f} s: answering it)")
        self.start_turn(held, language, at, waited=True)

    async def run_turn(self, transcript: str, language: str, at: float, city_answer: bool = False,
                       barged: bool = False) -> None:
        """`barged`: these words interrupted the agent's last reply (barge-in)."""
        self._turn_count += 1
        n = self._turn_count
        name = f"reply-{n}"
        marks = {"transcript": at, "speech_end": self._last_speech_end}

        # The exit check runs here, before any LLM call: hanging up is decided by code,
        # not by asking the model whether the caller meant goodbye.
        match = detect_exit_intent(transcript)
        verdict = (f"matched {match.phrase!r} ({match.tier}, {match.language or 'any language'})" if match
                   else "no end-call phrase -> continuing to LLM")
        if match and barged and match.tier == "weak" and barge_in.stop_word(match.phrase, barge_in.lists_for(None)):
            # "Stop" or "ruko" alone ends a call when the agent is quiet, but said over it, it
            # means "stop talking": the reply has stopped, and the call goes on.
            verdict = f"{match.phrase!r} was said over the agent: 'stop talking', not 'end the call' -> continuing to LLM"
            match = None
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
        if self._wrap_up and self._hang_up_after in (None, *(f"reply-{i}" for i in range(n))):
            # MAX_CALL_MINUTES: this reply wraps up (WRAP_UP_NOTE), and the call ends once it has played.
            self._hang_up_after = name
            self.say(f"call length: {name} wraps up; the call ends after it")

        # What the agent is allowed to state as fact for this question, and the rule that it
        # must admit a gap rather than invent one (voice_agent/facts.py).
        hits = self.facts.given(transcript)
        # A match made only by words of the caller's city would give the city away.
        matched = [h for h in hits if h.score and any(not self.location.is_secret(w) for w in h.matched)]
        self.say(f"facts: {len(hits)} given to the model, {len(matched)} of "
                 f"{len(self.facts.facts)} matched by keyword"
                 + (": " + ", ".join(f"{h.fact.topic} ({h.score:g})" for h in matched) if matched else ""))
        bus.turn_update(self.call_id, n, facts=[self.stored_hit(h) for h in hits])

        # The notes go on this request only; they are not part of the call's memory. The ones
        # that stay the same all call go before the history, the rest after the caller's words;
        # Groq renders all of them at the top either way (see call_notes). The search tool is
        # offered while this call has searches left (voice_agent/search.py).
        tools = self.search.tools()
        # Only "hmm" / "okay": the last question must not come back word for word, and no question
        # the caller has heard MAX_ASKS times may come back at all (voice_agent/questions.py).
        acknowledged = barge_in.only_acknowledgement(transcript, barge_in.lists_for(self.languages.current))
        put_off_before = len(self.asked.put_off)
        self.asked.caller_said(transcript, acknowledged)  # a question put off, a check answered (NO_REPEATS)
        if len(self.asked.put_off) > put_off_before:
            self.say(f"questions: the caller put off {self.asked.put_off[-1]!r}; it is not asked again (NO_REPEATS)")
        if self.asked.checked[0]:
            self.say(f"questions: the caller answered the check {self.asked.checked[0]!r} with more than a yes; "
                     "no check in this reply (NO_REPEATS)")
        guard = self.asked.guard(acknowledged)
        self.told.turn(transcript)
        if self.told.repeat_asked and self.told.on:
            # "repeat చేస్తావా?": the reply says it all again, check included; no guard holds it back.
            guard = questions.Guard()
            self.say("questions: the caller asked to hear it again; nothing is held back as a repeat (REPEAT_ANSWERS)")
        notes = call_notes(self.facts, hits, language, self.employee.language_note)
        if self.past_note:
            notes.append(self.past_note)  # the same all call, so with the notes that stay (CALLER_MEMORY)
        if self.placed is not None:
            notes.append(outbound.note(self.placed, self.employee.business,  # why we called (Phase 9c)
                                       books=self.diary is not None))
        if read_back_on():
            notes.append(caller_details.read_back_note(self.employee.details))
        messages = self.conversation.messages(transcript, notes) \
            + turn_instructions(self.facts, hits, language, SUPPORTED,
                                self.turn_context(acknowledged), lost=self.languages.lost,
                                follow=self.languages.follow)
        self.say(f"LLM request: {self.conversation.turns} earlier turns of this call in context "
                 f"(~{self.conversation.history_tokens} tokens)"
                 + (f"; web search offered ({self.search.left} left in this call)" if tools else ""))

        marks["asked"] = self.now()
        raw: list[str] = []
        spoken: list[str] = []
        cleaners: list[tuple[ReplyFilter, bool]] = []  # per LLM request: its filter, and whether it hit the token cap
        empty = [0]  # how many of the turn's requests came back with nothing to say
        searched: list[SearchOutcome] = []

        async def reply_text(request: list[dict]):
            """One LLM request's reply, cleaned, as it streams; held until it is whole when this
            turn has a question guard, and asked for once more if it asks what it must not."""
            if not guard:
                async with aclosing(unrepeated(request)) as pieces:
                    async for piece in pieces:
                        yield piece
                return
            before = len(spoken)
            text = await whole_reply(request)
            if broken := guard.broken(text):
                self.say(f"QUESTION GUARD: the reply asked {broken[0][0]!r} ({broken[0][1]}); not spoken, "
                         f"asking {self.llm_name} once more")
                bus.turn_update(self.call_id, n, guards=[f"question guard: {broken[0][1]}, asked again"])
                del spoken[before:]
                text = await whole_reply(request + [{"role": "system", "content": guard.retry_note(text)}])
                if broken := guard.broken(text):
                    kept = guard.strip(text)
                    self.say(f"QUESTION GUARD: asked {broken[0][0]!r} again; that question cut out, not spoken")
                    if not questions.questions_in(kept) and self.asked.yes_answers:
                        kept = self.move_on(kept, language)
                    spoken[before:] = [kept] if kept else []
                    text = kept
            if again := self.told.repeated(text):
                self.say(f"REPEAT GUARD: the reply said {again[0]!r}, which the caller has heard already; "
                         f"not spoken, asking {self.llm_name} once more (REPEAT_ANSWERS)")
                bus.turn_update(self.call_id, n, guards=["repeat guard: said before, asked again"])
                del spoken[before:]
                text = await whole_reply(request + [{"role": "system", "content": self.told.retry_note(again[0])}])
                if broken := guard.broken(text):
                    text = guard.strip(text)
                if self.told.repeated(text):
                    text = self.told.drop(text)
                    self.say(f"REPEAT GUARD: said it again; those sentences cut out, keeping {text!r}")
                if not text.strip():
                    text = self.move_on("", language)
                spoken[before:] = [text]
            if text.strip():
                yield text

        async def unrepeated(request: list[dict], retry: bool = True):
            """One LLM request's reply as it streams, without what the caller has already heard
            (REPEAT_ANSWERS). A reply that starts by saying it again is stopped before any of it
            is spoken and asked for once more; a repeat later in a reply is left out."""
            before = len(spoken)
            started = False
            again = ""
            dropped = False  # the last piece ended in something left out
            async with aclosing(streamed(request)) as pieces:
                async for piece in pieces:
                    repeated = self.told.repeated(piece)
                    if dropped and not repeated and (first := questions.sentences(piece)) \
                            and questions.bare_check(first[0]):
                        # "కరెక్టేనా?" after a read-back that was left out would check nothing.
                        self.say(f"REPEAT GUARD: {first[0]!r} checks what was left out; left out too (REPEAT_ANSWERS)")
                        piece = " ".join(first[1:])
                        if not piece:
                            spoken.pop()
                            continue
                        spoken[-1] = piece
                    if not repeated:
                        started = True
                        dropped = False
                        yield piece
                    elif not started and retry:
                        again = repeated[0]
                        del spoken[before:]
                        break  # stops the LLM: none of this reply is spoken
                    else:
                        kept = self.told.drop(piece)
                        dropped = True
                        self.say(f"REPEAT GUARD: {repeated[0]!r} said again; left out (REPEAT_ANSWERS)")
                        if kept:
                            spoken[-1] = kept
                            started = True
                            yield kept
                        else:
                            spoken.pop()
            if again:
                self.say(f"REPEAT GUARD: the reply started with {again!r}, which the caller has heard already; "
                         f"not spoken, asking {self.llm_name} once more (REPEAT_ANSWERS)")
                bus.turn_update(self.call_id, n, guards=["repeat guard: said before, asked again"])
                async with aclosing(unrepeated(request + [{"role": "system", "content": self.told.retry_note(again)}],
                                               retry=False)) as pieces:
                    async for piece in pieces:
                        started = True
                        yield piece
            if not started and not retry:
                line = self.move_on("", language)
                spoken.append(line)
                yield line

        async def whole_reply(request: list[dict]) -> str:
            async with aclosing(streamed(request)) as pieces:
                return "".join([piece async for piece in pieces])

        async def streamed(request: list[dict]):
            """One LLM request's reply, cleaned, as it streams. A turn that searches makes two."""
            reply_filter = ReplyFilter(max_tokens=self.llm.max_tokens, max_sentences=PHONE_MAX_SENTENCES,
                                       soft_max_chars=PHONE_SOFT_MAX_CHARS,
                                       tail_chars=PHONE_TAIL_CHARS, end_at_question=PHONE_END_AT_QUESTION,
                                       exact_lines=self.employee.exact_line_texts,
                                       replacements=english_fallbacks(language),
                                       whole_sentences=True, never_say=(CUT_OFF_MARKER, *outbound.NEVER_SAY))
            got: list[str] = []
            times_in_english = spoken_times_on()
            try:
                async with aclosing(self.llm.stream_reply(request, tools=tools)) as deltas:
                    async for delta in deltas:
                        if "llm_first" not in marks:
                            marks["llm_first"] = self.now()
                        got.append(delta)
                        if ready := reply_filter.feed(delta):
                            ready = english_times(ready) if times_in_english else ready
                            ready = fix_telugu(ready)
                            spoken.append(ready)
                            yield ready
                        if reply_filter.capped:
                            break  # closing the stream stops Groq generating what will not be spoken
            except Exception as exc:
                raise failures.tag(exc, self.llm_name, "the LLM")
            truncated = self.llm.last_finish_reason == "length"
            if tail := reply_filter.finish(truncated=truncated):
                tail = english_times(tail) if times_in_english else tail
                tail = fix_telugu(tail)
                spoken.append(tail)
                yield tail
            raw.extend(got)
            cleaners.append((reply_filter, truncated))
            if self.placed is not None and outbound.wants_to_end("".join(got)) and self._hang_up_after is None:
                self._hang_up_after = name  # the call ends once this reply has played (Phase 9c)
                self.say(f"outbound: the model ended the call; it ends after {name} has played")
            whole = "".join(got).strip()
            if whole or not self.llm.last_tool_calls:
                self.say(f"LLM reply (raw): {whole!r}")
            closed = ("at its first question" if reply_filter.ended_at_question
                      else "at the length limit" if reply_filter.capped else "")
            self.say("LLM finish: " + describe_finish(self.llm.last_finish_reason, self.llm.last_usage,
                                                      getattr(self.llm, "last_reasoning", ""), closed_early=closed))
            if reply_filter.dropped_unfinished and not truncated:
                self.say(f"UNFINISHED ending dropped, not spoken (the reply stopped mid-sentence): "
                         f"{reply_filter.dropped_unfinished!r}")
            if reply_filter.removed_never_say and not (self.placed is not None and outbound.wants_to_end(whole)):
                self.say(f"the model repeated the memory's {CUT_OFF_MARKER!r} marker: cut out, not spoken")
            if reply_filter.ended_at_question:
                cut = reply_filter.cut_text.strip()
                self.say("reply ended at its first question and the LLM was stopped there"
                         + (f"; not spoken: {cut!r}" if cut else ""))
            elif reply_filter.capped:
                cut = reply_filter.cut_text.strip()
                self.say(f"reply reached the length limit ({PHONE_MAX_SENTENCES} sentences or "
                         f"{PHONE_SOFT_MAX_CHARS} characters, then one short sentence and any exact lines) and the LLM "
                         f"was stopped there"
                         + (f"; not spoken: {cut!r}" if cut else ""))
            if reply_filter.dropped_reasoning:
                self.say(f"LEAKED REASONING cut out, not spoken: {reply_filter.dropped_reasoning!r}")
            if reply_filter.dropped_repeat:
                self.say(f"REPEATED SENTENCE cut out, not spoken: {reply_filter.dropped_repeat!r}")
            if reply_filter.asides:
                self.say(f"BRACKETED ASIDE cut out, not spoken: {reply_filter.asides!r}")
            if reply_filter.replaced:
                self.say(f"ENGLISH FIXED LINE swapped for the {language} one: {reply_filter.replaced!r}")

        async def audio():
            # Closed explicitly, so that a reply the caller interrupts stops Groq, the TTS and
            # the search there and then, not when the garbage collector gets to them.
            # A reply with nothing to say (empty, or no finished sentence) is asked for once
            # more; a second empty one gets the say-again line. On 8 Dec 2026 two empty Qwen
            # replies in a row each left the caller in silence until they said "Hello."
            for attempt in range(1, EMPTY_REPLY_TRIES + 1):
                async with aclosing(self.speak(reply_text(messages), language, marks)) as first:
                    async for pcm in first:
                        yield pcm
                calls = self.llm.last_tool_calls if tools else []
                if calls:
                    async with aclosing(self.search_and_answer(calls[0], messages, language, marks, reply_text,
                                                               spoken, raw, searched)) as answer:
                        async for pcm in answer:
                            yield pcm
                    break
                if "".join(spoken).strip():
                    break
                empty[0] = attempt
                if attempt < EMPTY_REPLY_TRIES:
                    log.warning("[%6.2f s] EMPTY LLM REPLY to %s (nothing to say: %s); asking %s once more",
                                self.now(), name, describe_finish(self.llm.last_finish_reason, self.llm.last_usage,
                                                                  getattr(self.llm, "last_reasoning", "")),
                                self.llm_name)
            else:
                line = SAY_AGAIN.get(language, SAY_AGAIN[FALLBACK_LANGUAGE])
                log.warning("[%6.2f s] EMPTY LLM REPLY AGAIN to %s (%d tries): saying the say-again line "
                            "instead (%s); the exchange is not kept in the call's memory",
                            self.now(), name, EMPTY_REPLY_TRIES, language)
                marks["no_memory"] = True  # the caller will say it again: nothing to remember
                spoken.append(line)
                async with aclosing(self.speak(_one(line), language, marks)) as again:
                    async for pcm in again:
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
                                               self.facts.undecidable(hits, said, transcript), searched,
                                               empty=empty[0]))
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
        speak_in = voice_language(first, language, SUPPORTED)
        if speak_in != language:
            self.say(f"TTS: the reply is in {speak_in}, not {language}; speaking it as {speak_in}")
            marks["spoken_language"] = speak_in

        async def whole():
            yield first
            async for piece in text:
                yield piece

        try:
            async with aclosing(self.tts.synthesize_stream(whole(), language=speak_in)) as chunks:
                async for chunk in chunks:
                    if mark not in marks:
                        marks[mark] = self.now()
                    yield chunk
        except Exception as exc:  # an LLM error comes through here too, and keeps its own tag
            raise failures.tag(exc, self.tts_name, "the voice")
        if removed := getattr(self.tts, "last_silence_removed_ms", 0):
            self.say(f"TTS: cut {removed} ms of dead air and over-long pauses from {marks.get('name', 'a reply')}")

    async def search_and_answer(self, call: ToolCall, messages: list[dict], language: str, marks: dict,
                                reply_text, spoken: list[str], raw: list[str], searched: list[SearchOutcome]):
        """The model asked for a web search. A short filler line plays while it runs (at most
        search.TIMEOUT_S), the answer is prepared while the filler is still playing, and a
        search that fails or times out is answered with SEARCH_FAILED. One search per turn.
        The query is never logged: it can name the caller's city."""
        marks["search_asked"] = self.now()
        began = time.time()
        turn = self._turn_count
        if validation_on():  # SEARCH_VALIDATION: the request must be what SEARCH_TOOL's schema says (voice_agent/search.py)
            checked = check_request(call.name, call.arguments)
            query = checked.query or ""
            refused = "" if checked.query is not None else checked.reason or "refused"
        else:
            query, refused = (str(call.args().get("query") or "") if call.name == TOOL_NAME else ""), ""
        search = asyncio.create_task(self.search.refuse(refused) if refused else self.search.run(query))
        number = self.search.used
        self.say(f"web search requested ({self.search.used} of {self.search.limit} in this call; "
                 f"the query is not logged)" + (f"; the request was refused ({refused}), nothing was searched" if refused else ""))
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
            # What the search actually did, for ACTION_TRACKING: its own outcome if it finished, else the caller
            # cut it off. Only noted in memory; nothing here can raise into the reply.
            try:
                finished = search.done() and not search.cancelled() and search.exception() is None
                self.tracker.search(search.result() if finished else None, began, turn, number)
            except Exception:  # noqa: BLE001
                pass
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
               searched=(), empty: int = 0) -> list[str]:
        """Which checks fired on this reply, in the words the dashboard shows. `cleaners` holds
        (ReplyFilter, hit the token cap) for each LLM request of the turn; `empty` is how many
        of its requests came back with nothing to say."""
        guards = []
        if empty >= EMPTY_REPLY_TRIES:
            guards.append(f"LLM: empty reply {empty} times, said the say-again line")
        elif empty:
            guards.append("LLM: empty reply, asked again")
        if any(f.dropped_unfinished and not truncated for f, truncated in cleaners):
            guards.append("sanitizer: dropped an unfinished ending")
        if any(f.removed_never_say for f, _ in cleaners):
            guards.append("sanitizer: cut the memory's cut-off marker")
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
        if any(f.asides for f in filters):
            guards.append("sanitizer: cut a bracketed aside")
        if any(f.ended_at_question and f.cut_text.strip() for f in filters):
            guards.append("length cap: ended at the first question")
        elif any(f.capped and not f.ended_at_question for f in filters):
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

    def finish_turn(self, name: str, heard: str | None = None, heard_s: float = 0.0) -> None:
        """Called when Exotel confirms the reply finished playing, or with `heard` (what the
        caller heard of it) when they interrupted it."""
        marks = self._turns.pop(name, None)
        if not marks:
            return
        said = "".join(marks["spoken"]).strip()
        # The call's memory never holds an empty agent turn or one that is only a fragment: on
        # 8 Dec 2026 Qwen copied the cut-off turns in its history until it said nothing at all.
        # A turn answered with the say-again line (no_memory) is not kept either: the caller
        # will say their words again.
        if not marks.get("no_memory"):
            self.asked.finished(said, heard)
            self.told.heard(said if heard is None else whole_sentences(heard))
            # The caller talks next: a good moment to work out what is known (GOAL_CHECKLIST).
            caller_words = len(barge_in.words(marks.get("transcript_text") or ""))
            if (self.checklist is not None and self.failure is None and self.llm is not None
                    and self.checklist.due(self.now(), caller_words) and (call := bus.calls.get(self.call_id))):
                self.spawn(self.refresh_checklist(call), "goal checklist")
        if heard is None:
            if said and self._sent_s.get(name):
                self._speech_rate.append((len(said), self._sent_s[name]))
            if (kept := whole_sentences(said)) and not marks.get("no_memory"):
                self.conversation.record(marks["transcript_text"], kept)
        else:
            # The memory holds the whole sentences the caller heard, then CUT_OFF_MARKER, and the
            # model is told once, on the next request (turn_context). Heard none (only part of
            # the first sentence, or nothing): their words join their next ones, as one question.
            kept = whole_sentences(heard)
            if marks.get("no_memory"):
                pass
            elif kept:
                self.conversation.record(marks["transcript_text"], f"{kept} {CUT_OFF_MARKER}")
                self._cut_note = kept
            else:
                self._carry = marks["transcript_text"]
            bus.turn_update(self.call_id, self.turn_number(name),
                            reply=self.location.redact(f"{heard} …") if heard
                            else "(interrupted before the caller heard any of it)",
                            interrupted=True, guards=[f"barge-in: interrupted after {heard_s:.1f} s"])
        first_out = self.first_audio_out
        rows = []
        if marks.get("speech_end") is not None:
            rows.append((f"waiting for end of speech (Sarvam VAD, {self.silence_ms} ms)", None))
            rows.append(("STT: end of speech -> final transcript",
                         marks["transcript"] - marks["speech_end"]))
        # Words said over the greeting or a nudge are answered once it has played: that wait is
        # its own row, not the LLM's (on 8-9 Dec it made five first replies look like 1.4-5.2 s
        # LLM stalls, when the LLM took 0.2-0.3 s).
        held = marks.get("asked", marks["transcript"]) - marks["transcript"]
        held = held if held >= HELD_ROW_S else 0.0
        if held:
            rows.append(("held: the greeting or a nudge was still playing", held))
        searched = "search_asked" in marks
        if searched:
            # The caller hears the filler while the search runs, so the rows overlap.
            rows.append(("LLM: transcript -> web search asked for", marks["search_asked"] - marks["transcript"] - held))
            if "filler_audio" in marks:
                rows.append(("TTS: search asked for -> filler audio", marks["filler_audio"] - marks["search_asked"]))
            if "search_done" in marks:
                rows.append(("web search (the filler plays meanwhile)", marks["search_done"] - marks["search_asked"]))
                if marks.get("llm_first", 0) > marks["search_done"]:
                    rows.append(("LLM: search results -> first token", marks["llm_first"] - marks["search_done"]))
        elif "llm_first" in marks:
            rows.append(("LLM: transcript -> first token", marks["llm_first"] - marks["transcript"] - held))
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
                                 "held_ms": timings.get("held: the greeting or a nudge was still playing"),
                                 "total_ms": total},
)
        lines = [f"turn {name} latency"]
        for label, seconds in rows:
            lines.append(f"    {label:<48s}{'' if seconds is None else f'{seconds * 1000:6.0f} ms'}")
        if first_out is not None and marks.get("speech_end") is not None:
            # Sarvam reports end of speech only after the silence wait (silence_ms), so the
            # caller actually stopped that much earlier. An earlier version of this line
            # measured from the VAD event and called it "caller stopped", understating the
            # real wait by ~0.7-0.9 s (checked against the recording on the first call).
            after_vad = first_out - marks["speech_end"]
            estimated = after_vad + self.silence_ms / 1000
            lines.append(f"    {'-' * 54}")
            lines.append(f"    {'Sarvam end-of-speech -> reply audio on the wire':<48s}{after_vad * 1000:6.0f} ms")
            lines.append(f"    {'caller went quiet -> reply audio (est., +VAD wait)':<48s}{estimated * 1000:6.0f} ms"
                         f"  (+ {self.telephony.label} and the phone network)")
        self.say("\n".join(lines))

    async def hang_up(self, transcript: str, match, language: str) -> None:
        """Play a cached goodbye in the caller's language, then close the stream."""
        clip_language = pick_language(language, match.language)
        if self.live_line("goodbye", GOODBYES, clip_language):
            self._hang_up_after = "goodbye"
            return
        voice = self.employee.clips  # its voice's clip set (voice_agent/goodbye.py)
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
        await self.note_details()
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
        await self.note_usage()
        self.write_recordings()
        self.summarize()
        self.tracker.close_goals()  # ACTION_TRACKING: the call's checklist refreshes, as one run
        self.submit_record()

    async def note_usage(self) -> None:
        """What the call used and cost (voice_agent/call_cost.py): the line's billed minutes, the
        audio sent to speech recognition, the characters sent to the TTS and every LLM request,
        the post-call notes' included. Counted after the call, in a worker thread; kept in the
        ops history, and written with the call's record when calls go to Postgres."""
        if self.mode != "agent" or not self.call_id:
            return
        call = bus.calls.get(self.call_id) or {}
        seconds = (call["ended"] - call["started"]) if call.get("ended") and call.get("started") else self.now()

        def count() -> tuple[list[call_cost.Use], call_cost.Cost]:
            uses = call_cost.collect(provider=self.telephony.name if getattr(self.telephony, "billed_line", True)
                                     else "", seconds=seconds, stt=self.stt_client,
                                     tts=self.tts, llm=self.llm)
            return uses, call_cost.price(uses)

        try:
            self.usage, cost = await asyncio.to_thread(count)
        except Exception as exc:  # noqa: BLE001 - a cost we cannot count must not stop the call's teardown
            self.say(f"cost: could not be counted ({type(exc).__name__}: {exc})")
            return
        bus.call_usage(self.call_id, [u.as_dict() for u in self.usage])
        self.say(f"cost: {call_cost.rupees_text(cost.total)}{' (estimated in part)' if cost.estimated else ''}"
                 f"{'' if cost.complete else ', some parts have no rate'}: "
                 + "; ".join(f"{p.label.lower()} {call_cost.rupees_text(p.rupees)}{'~' if p.estimated else ''}"
                             f" ({p.detail})" for p in cost.parts))
        spoken = sum(u.characters for u in self.usage if u.part == "tts")
        voice = sum(p.rupees for p in cost.parts if p.label.lower() == "voice" and p.rupees is not None)
        if self.live_chars and spoken:
            # LIVE_LINES: what speaking the fixed lines live cost this call, which a recording would not have.
            self.say(f"cost: live lines (LIVE_LINES) {self.live_chars:,} of the voice's {spoken:,} characters, "
                     f"{call_cost.rupees_text(voice * self.live_chars / spoken)}; with recordings the voice would have "
                     f"cost {call_cost.rupees_text(voice * (spoken - self.live_chars) / spoken)}")

    def submit_record(self) -> None:
        """CALLS_TO_PG=1: the call's record to the writer's queue (voice_agent/call_records.py).
        Never waits on Postgres, and nothing here can fail the call's teardown."""
        if self.records is None or self.mode != "agent" or not self.call_id:
            return
        try:
            call = bus.calls.get(self.call_id)
            if call is None:
                self.say("call record: not in the ops view any more; not written to Postgres")
                return
            self.records.submit(record_from(
                call, provider=self.telephony.name, greeting=self.first_line,
                language=self.languages.language or "", end_reason=self.stop_reason,
                recording_path=self.recording_stem, summary=self.call_summary, outcome=self.outcome,
                route=self.route, version_used=self.routed, usage=tuple(self.usage),
                failure=self.failure.headline if self.failure else "", callback_at=self.callback_at,
                voice_backend=self.employee.voice.backend, charge=self.credits_on, no_credit=self.no_credit,
                closed=self.closed,
                do_not_call=self.do_not_call, wrong_number=self.wrong_number,
                direction="outbound" if self.placed else "inbound",
                outbound_id=self.placed.id if self.placed else "",
                outbound_purpose=self.placed.purpose if self.placed else "",
                outbound_lead=self.placed.writes_lead if self.placed else True,
                price_team=self.routed and self.employee.price_policy == "team",
                actions=self.tracker.runs(), tracked=self.tracker.enabled))
        except Exception as exc:  # noqa: BLE001
            self.say(f"call record: could not be made ({type(exc).__name__}: {exc}); not written to Postgres")

    async def note_details(self) -> None:
        """After the call, what the caller told an employee that collects details (name, area,
        bill...), noted for the team: one LLM request on the transcript (voice_agent/details.py),
        stored with the call and shown on /ops. Nothing for Trana, or if the caller said nothing."""
        wanted = tuple(self.employee.details) + outbound.campaign_details(self.placed)  # a campaign's questions too
        if not (self.mode == "agent" and wanted and self.llm is not None and self.call_id):
            return
        if self.failure is not None:  # the LLM, or its key, may be what failed: not asked again
            return
        call = bus.calls.get(self.call_id)
        if not call or not caller_details.caller_spoke(call):
            return
        began = time.time()  # ACTION_TRACKING
        if self.records is not None:  # CALLS_TO_PG=1: the same request, with a summary and an outcome
            notes = await caller_details.extract_notes(self.llm, wanted, self.employee.business,
                                                       call, greeting=self.first_line)
            if notes:
                self.call_summary, self.outcome = notes.summary, notes.outcome
                if notes.callback_at is not None:
                    self.callback_at = notes.callback_at.timestamp()
                    self.say(f"details: callback on the calendar for {notes.callback_at:%a %d %b %H:%M} IST")
                if notes.do_not_call:
                    self.do_not_call = True
                    self.say("details: the caller asked not to be called; their number goes on the do-not-call list")
                elif self.placed is not None and notes.outcome == "wrong_number" and caller_details.voicemail_only(call):
                    self.outcome = ""
                    self.say("details: only a voicemail answered; not a wrong number, so not on the do-not-call list")
                elif self.placed is not None and notes.outcome == "wrong_number":
                    self.wrong_number = True
                    self.say("details: a wrong number; it goes on the do-not-call list and is never called again")
        else:
            notes = await caller_details.extract_checked(self.llm, wanted, self.employee.business,
                                                         call, greeting=self.first_line)
        if notes is None:
            self.tracker.note(action_tracking.DETAILS, "failed", began, (time.time() - began) * 1000,
                              category="not_completed", summary="no usable notes came back",
                              detail="the request failed or its answer was unreadable", key="details")
            self.errors.append("details: could not be noted after the call (see the warning above)")
            return
        self.tracker.note(action_tracking.DETAILS, "succeeded", began, (time.time() - began) * 1000,
                          summary=f"{sum(v is not None for v in notes.details.values())} detail(s) noted", key="details")
        found = notes.details
        # "check": whether the caller said yes to it when read back (details.CHECKS); "" for a
        # detail that is not read back, or not given.
        self.details_noted = [{"key": d.key, "label": d.label, "value": found.get(d.key),
                               "check": notes.checks.get(d.key, "")} for d in wanted]
        bus.call_details(self.call_id, self.details_noted)
        usage = self.llm.last_usage
        self.say(f"details: {sum(d['value'] is not None for d in self.details_noted)} of "
                 f"{len(self.details_noted)} noted for the team"
                 + (f" ({usage.prompt_tokens} + {usage.completion_tokens} tokens)" if usage else "")
                 + "".join(f"; {k} {v}" for k, v in notes.checks.items()))

    def write_recordings(self) -> None:
        if not (self.inbound or self.outbound) or not getattr(self.telephony, "records_audio", True):
            return
        saved_at = time.time()  # ACTION_TRACKING
        folder = RECORDINGS_ROOT / self.telephony.name
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{datetime.now():%Y%m%d-%H%M%S}_{self.info.call_id if self.info else 'unknown'}"
        self.recording_stem = f"{self.telephony.name}/{stem}"
        for suffix, pcm in (("in", self.inbound), ("out", self.outbound)):
            path = folder / f"{stem}_{suffix}.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(bytes(pcm))
            self.say(f"wrote {shown_path(path)} ({self.seconds(len(pcm)):.1f} s)")
        if self.records is not None:
            # When the agent's audio played, for the dashboard to mix the two files (record_out).
            # The caller's audio is continuous, so it began its own length before the last of it
            # arrived; the first frame's arrival is no anchor, as frames wait while a call starts.
            # Last, and moved into place whole: the copy to Supabase starts from it (recording_store).
            starts = ((self.last_media_at or 0.0) - self.seconds(len(self.inbound))) if self.inbound else 0.0
            part = folder / f"{stem}_timeline.part"
            part.write_text(json.dumps({
                "rate": self.rate, "in_starts_at": round(starts, 3),
                "out": [[offset, at] for offset, at in self._out_segments]}))
            part.replace(folder / f"{stem}_timeline.json")
        self.tracker.note(action_tracking.RECORDINGS, "succeeded", saved_at, (time.time() - saved_at) * 1000,
                          summary="the call's recordings were written to disk", key="recordings")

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
        if self.failure is not None:
            lines.append(f"  FAILED    {self.failure.headline}: {self.failure.service} refused the call "
                         f"({self.failure.detail})")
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
            if self.details_noted is not None:  # the values are on /ops, not in the log
                lines.append(f"  details   {sum(d['value'] is not None for d in self.details_noted)} of "
                             f"{len(self.details_noted)} noted for the team")
            lines.append(f"  barge-in  {self.barge_ins['interrupted']} reply(s) interrupted, "
                         f"{self.barge_ins['carried on']} paused and carried on, "
                         f"{self.barge_ins['talked over']} time(s) talked over without stopping it, "
                         f"{self.barge_ins['echo']} transcript(s) of echo ignored"
                         + (f"; STUCK {self.barge_ins['rescued']} time(s), the watchdog asked the caller to say "
                            f"it again" + (" then to call back, and ended the call"
                                           if self.barge_ins["rescued"] >= RESCUES_BEFORE_HANG_UP else "")
                            if self.barge_ins["rescued"] else "")
                         if self.barge_in else f"  barge-in  off for {self.telephony.label} (BARGE_IN)")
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


def shown_path(path: Path) -> str:
    """`path` for the log: relative to the app if it is inside it. An employee's greeting clip
    is not (EMPLOYEES_DIR on the server), and relative_to() raised for it, at start-up."""
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def prompt_synthesis_on() -> bool:
    """PROMPT_SYNTHESIS=on: the loopback and transcribe test lines may be made through the paid TTS when
    their clip is missing. Off by default (21 Dec 2026): starting a test mode made one without anyone
    asking, and a test mode must not spend on its own. Agent mode is the paid mode and is not asked."""
    return (os.getenv("PROMPT_SYNTHESIS") or "").strip().lower() in ("1", "on", "yes", "true")


def _chime() -> bytes:
    """A two-tone chime: what stands in for a prompt that is not recorded, so a test still proves that
    audio reaches the caller. Made here, from nothing: no service is asked."""
    t = np.arange(int(PROMPT_RATE * 0.25)) / PROMPT_RATE
    envelope = np.minimum(1, np.minimum(t, t[::-1]) * 40)
    beep = lambda f: np.rint(9000 * envelope * np.sin(2 * np.pi * f * t)).astype("<i2").tobytes()  # noqa: E731
    return beep(660) + bytes(2 * PROMPT_RATE // 10) + beep(880)


def load_or_make_clip(path: Path, text: str, voice: VoiceConfig, *, synthesize: bool = True) -> bytes:
    """A fixed line in `voice`, synthesized once and cached at `path`, like the goodbye clips
    (and next to them: voice_agent/assets/, or assets/sarvam/ for Bulbul).

    With `synthesize` False (the test modes, unless PROMPT_SYNTHESIS=on) a clip that is not there is
    never made through the paid TTS: the chime stands in, and the log says how to record it.
    If the TTS is unavailable, the chime stands in too, so the test still proves that
    audio reaches the caller.
    """
    if path.exists():
        with wave.open(str(path), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, PROMPT_RATE):
                log.info("prompt: %s (%.1f s)", shown_path(path), w.getnframes() / PROMPT_RATE)
                return w.readframes(w.getnframes())
        log.warning("%s is not 16-bit mono %d Hz; regenerating", path.name, PROMPT_RATE)

    if not synthesize:
        log.warning("prompt %s is not recorded, and this is a test mode: using a chime, and nothing was sent to a "
                    "paid service. To record it once (a paid request) start with PROMPT_SYNTHESIS=on.", shown_path(path))
        return _chime()
    try:
        pcm = asyncio.run(_synthesize_prompt(text, voice))
    except Exception as exc:  # the test must not depend on Cartesia being up
        log.warning("could not synthesize the prompt (%s); using a chime instead", exc)
        return _chime()

    # On the server the app folder is read-only (13 Dec: TTS_BACKEND=cartesia found no
    # phone_nudge.wav, made one and crashed writing it). Not being able to cache a clip must never
    # stop the agent: it uses this one for as long as it runs, and says how to record it for good.
    part = path.with_name(f".{path.name}.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(part), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(PROMPT_RATE)
            w.writeframes(pcm)
        part.replace(path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        log.warning("synthesized %s (%.1f s) but could not save it (%s): it is used until the agent restarts, "
                    "then made again. Record it on the laptop (generate_goodbyes.py --missing) and deploy it.",
                    shown_path(path), len(pcm) / 2 / PROMPT_RATE, exc.strerror or exc)
        return pcm
    log.info("synthesized and cached %s (%.1f s)", shown_path(path), len(pcm) / 2 / PROMPT_RATE)
    return pcm


def recorded_clip(path: Path) -> bytes | None:
    """A recorded greeting at `path`, as load_or_make_clip reads it; None if it is not there or
    not 16-bit mono 24 kHz. Never synthesizes: routing must not wait for, or pay for, speech."""
    try:
        with wave.open(str(path), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, PROMPT_RATE):
                return w.readframes(w.getnframes())
    except (OSError, EOFError, wave.Error):
        pass
    return None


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
        raw_audio = (os.getenv("VOBIZ_AUDIO") or "").strip()
        if raw_audio and raw_audio.lower() not in vobiz.FORMATS:
            log.warning("VOBIZ_AUDIO=%r is not one of %s; Vobiz calls use mulaw_8k",
                        raw_audio, ", ".join(vobiz.FORMATS))
        log.info("Vobiz audio: %s (%s; VOBIZ_AUDIO), clips converted to %s Hz",
                 vobiz_audio().name, vobiz_audio().stream_content_type, "/".join(map(str, line_rates())))
        # Who answers: EMPLOYEE in .env (voice_agent/employee.py), Trana when it is unset. One
        # employee for every call today; routing by the dialled number will pick one per call.
        settings = load_settings()
        employee = state["employee"] = load_employee(settings)
        log.info("employee: %s (%s), %d facts, languages %s", employee.id, employee.business,
                 len(employee.facts.facts), ",".join(employee.languages))
        # What each call's LLM is (make_llm): LLM_PROVIDER, LLM_MODEL and LLM_TEMPERATURE in .env.
        model = settings.llm_model or DEFAULT_MODELS[settings.llm_provider]
        temperature = (DEFAULT_TEMPERATURES[settings.llm_provider] if settings.llm_temperature is None
                       else settings.llm_temperature)
        log.info("LLM: %s %s, reasoning %s, temperature %g", {"groq": "Groq", "sarvam": "Sarvam"}[settings.llm_provider],
                 model, MIN_REASONING_EFFORT.get(model, "the model's default"), temperature)
        voice = employee.voice
        if mode == "agent":
            prompt_clip, prompt_text = employee.greeting_clip, employee.greeting_text
        else:  # the test lines, in the same voice's clip folder
            prompt_clip, prompt_text = employee.clip_dir / PROMPTS[mode][0].name, PROMPTS[mode][1]
        # Only agent mode (the paid mode) or an explicit PROMPT_SYNTHESIS=on may make a missing prompt with the TTS.
        may_synthesize = mode == "agent" or prompt_synthesis_on()
        state["prompt"] = await asyncio.to_thread(partial(load_or_make_clip, synthesize=may_synthesize), prompt_clip,
                                                  prompt_text, voice)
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
        await asyncio.to_thread(warm_clips, employee, [state["prompt"], state["nudge"], *nudges.values()])
        if mode == "agent" and (missing := [code for code in dict.fromkeys(("en", *employee.languages))
                                            if code in CALL_BACK and load_call_back(code, PROMPT_RATE, employee.clips) is None]):
            log.warning("no call-back clip in %s for %s: if a paid service stops serving a call, the caller hears "
                        "the goodbye instead of \"please call back\" (record them: generate_goodbyes.py --missing)",
                        employee.clips, ",".join(missing))
        from voice_agent.tts_backend import make_tts

        speaking, recorded = make_tts(settings, voice=voice).label, clips_voice(voice.backend)
        if recorded != speaking:
            log.warning("VOICE MISMATCH: replies use %s, but the greeting and goodbye clips were "
                        "recorded with %s. Run generate_goodbyes.py so the whole call is one voice.",
                        speaking, recorded or "an unrecorded voice")
        # Postgres (voice_agent/agent_db.py): both off unless switched on in agent-db.env.
        pg = load_agent_db_settings()
        state["records"] = state["router"] = state["uploader"] = None
        background: list[asyncio.Task] = []
        # RUNTIME_REPORT=1: tell the dashboard what this process runs, once a minute, off the call path
        # (voice_agent/runtime_report.py). A task of its own; Postgres down costs it a few seconds and nothing else.
        state["runtime"] = None
        if action_tracking.action_tracking_on() and not (mode == "agent" and pg.calls_to_pg):
            log.warning("ACTION_TRACKING is on, but CALLS_TO_PG is not (or this is not agent mode): no action runs")
        # TASK_OBSERVE=1: the agent's loops note each pass they finish (voice_agent/task_observe.py); nothing about them changes.
        # Not the runtime reporter above, which keeps its own heartbeat (agent_instances).
        if task_observe.task_observe_on():
            if mode == "agent" and pg.url:
                if task_observe.install(task_observe.Observer("agent", task_observe.agent_writer(pg.url))):
                    log.info("task observe: on (TASK_OBSERVE=1): each loop's passes are noted, a batch at most every %g s",
                             task_observe.FLUSH_EVERY_S)
            else:
                log.warning("TASK_OBSERVE is on, but %s: loops are not observed",
                            "this is not agent mode" if mode != "agent" else "AGENT_DATABASE_URL is not set")
        reporting = mode == "agent" and runtime_report.runtime_report_on() and bool(pg.url)
        if runtime_report.runtime_report_on() and not reporting:
            log.warning("RUNTIME_REPORT is on, but %s: no runtime report",
                        "this is not agent mode" if mode != "agent" else "AGENT_DATABASE_URL is not set")
        if reporting:
            state["runtime"] = runtime_report.Reporter(pg.url, lambda: runtime_config(settings, pg))
            state["runtime"].start()
            log.info("runtime report: on (RUNTIME_REPORT=1), instance %s, every %.0f s", runtime_report.INSTANCE_ID,
                     state["runtime"].every_s)
        if mode == "agent" and pg.calls_to_pg:
            state["records"] = CallWriter(pg.url)
            state["records"].start()
            # ACTION_TRACKING=1: what each call's actions did is written after its record (voice_agent/action_tracking.py)
            if action_tracking.action_tracking_on():
                log.info("action tracking: %s", "on (ACTION_TRACKING=1): runs are written after each call's record, "
                         "in a transaction of their own" if action_tracking.tracking_active()
                         else "NOT on: the capability registry does not match (see the error above)")
            background.append(asyncio.create_task(prune_forever(pg.url, RECORDINGS_ROOT), name="retention"))
            store = recording_store.load_store()
            if store is not None:
                state["uploader"] = recording_store.Uploader(store, RECORDINGS_ROOT)
                background.append(asyncio.create_task(state["uploader"].run(), name="recordings to supabase"))
                background.append(asyncio.create_task(
                    recording_store.prune_forever(store, worker=("worker.agent_retention", "supabase_prune")),
                    name="supabase retention"))
            log.info("recordings: %s", f"copied to Supabase (bucket {store.bucket}), kept {recording_store.KEEP_DAYS} days"
                     if store else "on this machine only")
            # CALL_DELETION=1: the agent's part of deleting a call: its recording's files, its own copy of the call and the Supabase copy
            # (voice_agent/call_cleanup.py). Off, the outbox rows wait and the deletion is not reported as complete.
            if call_cleanup.call_deletion_on():
                from voice_agent.ops_store import OpsStore
                background.append(asyncio.create_task(call_cleanup.cleanup_forever(call_cleanup.Cleaner(
                    pg.url, RECORDINGS_ROOT, store=store, ops_store=OpsStore(), bus=bus)), name="call cleanup"))
                log.info("call cleanup: on (CALL_DELETION=1): deleted calls' recordings and history are removed here")
        if mode == "agent" and pg.routing:
            state["router"] = Router(pg.url, fallback=employee, fallback_prompt=state["prompt"], settings=settings,
                                     clip=recorded_clip, rates=line_rates(), warm=load_goodbyes, credits=pg.credits,
                                     booking=booking_on(), serving=reporting)
            # Every number looked up in the background, so no call waits on a cold look-up.
            background.append(asyncio.create_task(state["router"].keep_warm(), name="routing warm"))
            # And told at once when who answers a number changes (moved, paused, published: migrations/0040).
            background.append(asyncio.create_task(state["router"].listen(), name="routing changes"))
            if pg.credits:
                background.append(asyncio.create_task(rent_forever(pg.url), name="rent"))
        # Callers on a business's "numbers the AI doesn't answer" list hear busy (voice_agent/skip_list.py).
        state["skips"] = skip_list.SkipList(pg.url) if mode == "agent" and pg.routing else None
        log.info("postgres: calls written %s; routing %s", "on (CALLS_TO_PG=1)" if state["records"] else "off",
                 f"by the dialled number, {employee.id} as the fallback (ROUTING=db)" if state["router"]
                 else f"off: {employee.id} answers every call")
        log.info("booking: %s", "on (BOOKING=1): callers are offered only the times free on the owner's Google Calendar"
                 if state["router"] and booking_on() else "off (BOOKING): the agent asks for a time, as before"
                 if not booking_on() else "off: BOOKING=1 needs routing on (ROUTING=db)")
        log.info("credits: %s", "on (CREDITS=1): calls charged, no credit -> the busy line, rent taken daily"
                 if pg.credits else "off: calls are not charged, and every call is answered")
        limit = max_call_s()
        log.info("call length: %s", f"longest call {limit / 60:g} min, replies wrap up from "
                 f"{max(limit - WRAP_UP_BEFORE_S, limit / 2) / 60:g} min (MAX_CALL_MINUTES)"
                 if limit else "no limit (MAX_CALL_MINUTES=0)")
        log.info("auth: %d credential(s) accepted, via Basic auth or ?token=", len(accepted))
        log.info("vobiz: %s", f"answer URL {VOBIZ_ANSWER_PATH}/<secret> enabled" if state["vobiz_secret"]
                 else "off (no VOBIZ_STREAM_SECRET); its endpoints refuse everything")
        yield
        if state["runtime"] is not None:
            await state["runtime"].stop()  # marks this instance stopped, at most a couple of seconds
        if state["records"] is not None:
            await state["records"].stop()
        for task in background:
            task.cancel()
        await task_observe.shutdown()  # marks the loops stopped (a couple of seconds at most)

    app = FastAPI(lifespan=lifespan)
    app.state.agent = state  # the tests reach the per-app state (the skip list) here
    # The internal dashboard: /ops (not reachable from the internet, see README). It shows and
    # edits the answering employee's facts.
    mount_ops(app, store=active_store())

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
                               telephony=provider, nudges=state["nudges"], records=state["records"],
                               router=state["router"]).run()
        finally:
            state["live"] -= 1
            if state["uploader"] is not None:
                state["uploader"].wake()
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
        skips = state.get("skips")
        if skips is not None and call.direction != "outbound" and await skips.skips(call.to_number, call.from_number):
            log.info("Vobiz answer webhook: call %s from %s to %s refused, busy: the caller is on the business's "
                     "list the AI doesn't answer", call.call_uuid, skip_list.masked(call.from_number), call.to_number)
            return Response(content=vobiz.busy_xml(), media_type="application/xml")
        if call.direction != "outbound" and vobiz.calls_itself(call.from_number, call.to_number):
            log.warning("Vobiz answer webhook: call %s from %s to itself refused, busy: a call we placed came back "
                        "to us (forwarded by the phone we rang), and the agent would talk to itself",
                        call.call_uuid, call.to_number)
            return Response(content=vobiz.busy_xml(), media_type="application/xml")
        state["vobiz_pending"].add(call)
        host = request.headers.get("host", "")
        log.info("Vobiz answer webhook from %s: %s call %s from %s to %s -> wss://%s%s/<secret>?call=%s",
                 who, call.direction or "?", call.call_uuid, call.from_number, call.to_number,
                 host, VOBIZ_STREAM_PATH, call.call_uuid)
        url = vobiz.stream_url(host, VOBIZ_STREAM_PATH, state["vobiz_secret"], call.call_uuid)
        return Response(content=vobiz.answer_xml(url, vobiz_audio()), media_type="application/xml")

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
        await run_call(ws, telephony.VobizTelephony(state["vobiz_pending"], call_uuid, vobiz_audio()))

    # Browser test calls (hire flow v2, part 7c; voice_agent/test_calls.py): the dashboard's page
    # opens this with a one-use token it was given a moment ago. Caddy sends /test-call/ on the
    # dashboard's address here. Nothing about the call is kept but test_calls' own row.
    @app.websocket(test_calls.PATH)
    async def test_call(ws: WebSocket) -> None:
        router, origin = state["router"], ws.headers.get("origin", "")
        if mode != "agent" or router is None:
            refusal = (404, "test calls need the agent with ROUTING=db")
        elif not test_calls.origin_allowed(origin, ws.headers.get("host", ""), os.getenv("TEST_CALL_ORIGINS", "")):
            refusal = (403, f"origin {origin[:60]!r} not allowed")
        else:
            try:
                call = await test_calls.claim(router.url, ws.query_params.get("t", ""))
            except Exception as exc:  # noqa: BLE001 - Postgres down or slow
                call, refusal = None, (503, f"token not checked ({type(exc).__name__})")
            else:
                refusal = None if call else (401, "token unknown, used or expired")
        if refusal:
            log.warning("REJECTED test call websocket from %s: %s", caller_of(ws), refusal[1])
            await ws.send_denial_response(Response(status_code=refusal[0], content="no test call\n"))
            return
        log.info("test call %s: started for employee %s, at most %d s", call.short, str(call.employee_id)[:8],
                 call.max_seconds)
        provider = telephony.BrowserTelephony(f"test-{call.short}")
        loop = LoopbackCall(ws, state["prompt"], mode, state["nudge"], employee=state["employee"], telephony=provider,
                            nudges=state["nudges"], records=None, router=test_calls.TestRouter(router, call))
        loop.max_seconds = call.max_seconds
        loop.placed = call.placed  # a campaign practice call: opened and noted as the campaign's calls are
        await ws.accept()
        state["live"] += 1
        forward = asyncio.create_task(test_calls.forward_turns(provider.call_id, ws.send_text, bus))
        started = time.monotonic()
        try:
            await loop.run()
        finally:
            state["live"] -= 1
            forward.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await forward
            seconds = time.monotonic() - started
            said = test_calls.transcript_of(bus.calls.get(provider.call_id))
            saved = await test_calls.finish(router.url, call, seconds, loop.stop_reason, said)
            log.info("test call %s: ended after %.0f s (%s), %d turn(s)%s", call.short, seconds, loop.stop_reason,
                     len(said["turns"]), "" if saved else "; its end was NOT written")
        with suppress(Exception):
            await ws.close()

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
    # On a restart, uvicorn waits for open connections to close. An open /ops page keeps its
    # event stream open for ever, so every restart waited 90 s for systemd to kill the agent.
    # ./deploy.sh only restarts once no call is live, so 5 s (as the dashboard) loses nothing.
    uvicorn.run(build_app(args.mode), host=HOST, port=args.port, log_level="warning",
                timeout_graceful_shutdown=SHUTDOWN_GRACE_S)


if __name__ == "__main__":
    run()
