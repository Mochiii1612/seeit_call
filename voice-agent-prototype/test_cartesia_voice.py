"""A dashboard employee with a Cartesia voice (Divya, voice_agent/tts.py CARTESIA_VOICES): what
it speaks in, the clips it plays, its pauses, its greeting, and Cartesia running out of credit.
No network and no API calls: Cartesia's websocket is a stand-in.

    python test_cartesia_voice.py
"""

import asyncio
import base64
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
from websockets.protocol import State

from dashboard import catalogue, clips
from voice_agent import failures
from voice_agent.call_cost import tts_model
from voice_agent.config import Settings
from voice_agent.employee_db import voice_of
from voice_agent.goodbye import call_back_path, clip_path, clip_set_for, voice_dir
from voice_agent.style import CALL_BACK, NUDGE_TEXTS
from voice_agent.tts import CARTESIA_VOICES, CartesiaTTS, CartesiaTTSError
from voice_agent.tts_backend import VoiceConfig, cartesia_voice, make_tts

problems = 0
RATE = 8000


def check(label: str, ok: bool, detail: object = "") -> None:
    global problems
    problems += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def settings(**kw) -> Settings:
    return Settings("sarvam-test", "groq-test", "cartesia-test", tts_backend="sarvam", sarvam_tts_speaker="rahul", **kw)


print("the voice an employee's settings name")
s = settings()
divya = voice_of(s, {"voice": {"backend": "cartesia", "speaker": "divya"}})
check("Cartesia Divya", divya.backend == "cartesia" and divya.cartesia_voice_id == CARTESIA_VOICES["divya"], divya)
check("its pauses shaped, tight by default", divya.pauses == "tight", divya.pauses)
check("CARTESIA_TTS_PAUSES=off: Cartesia's own pauses, as before",
      voice_of(settings(cartesia_tts_pauses="off"), {"voice": {"backend": "cartesia", "speaker": "divya"}}).pauses == "off")
check("a Cartesia name this code does not know: .env's voice",
      voice_of(s, {"voice": {"backend": "cartesia", "speaker": "nobody"}}) == VoiceConfig("sarvam", "rahul", 1.0, None, "tight"))
check("a Bulbul speaker as before", voice_of(s, {"voice": {"backend": "sarvam", "speaker": "rahul"}}).backend == "sarvam")
tts = make_tts(s, sample_rate=RATE, voice=divya)
check("it speaks with Cartesia, in Divya's voice", isinstance(tts, CartesiaTTS) and "(divya)" in tts.label
      and "tight pauses" in tts.label, tts.label)
check("the call's cost finds Cartesia's price", tts_model(tts) == "cartesia:sonic-3.6"
      and json.loads(Path("voice_agent/assets/rates.json").read_text())["tts"]["cartesia:sonic-3.6"]["rupees_per_1k_characters"])
try:
    CartesiaTTS("", CARTESIA_VOICES["divya"], pauses="loud")
    check("an unknown pause style is refused", False)
except ValueError:
    check("an unknown pause style is refused", True)

print("its clips: its own set, every language")
clip_set, matches = clip_set_for(divya)
check("Divya's own nudges, goodbyes and call-back lines, recorded in this voice",
      (clip_set, matches) == ("cartesia/divya", True), (clip_set, matches))
missing = [p.name for p in [*(clip_path(c, clip_set) for c in ("en", "hi", "te", "ta", "kn", "ml")),
                            *(call_back_path(c, clip_set) for c in CALL_BACK),
                            voice_dir(clip_set) / "phone_nudge.wav",
                            *(voice_dir(clip_set) / f"phone_nudge_{c}.wav" for c in NUDGE_TEXTS)] if not p.is_file()]
check("none missing", not missing, missing)
check("with pauses off, it is not the recorded voice (the agent warns)",
      clip_set_for(cartesia_voice(settings(cartesia_tts_pauses="off"), "divya"))[1] is False)

print("its pauses, shaped as it streams")


def tone_ms(ms: int) -> bytes:
    t = np.arange(RATE * ms // 1000) / RATE
    return np.rint(8000 * np.sin(2 * np.pi * 300 * t)).astype("<i2").tobytes()


def quiet_ms(ms: int) -> bytes:
    return bytes(2 * RATE * ms // 1000)


class FakeSocket:
    """Cartesia's websocket: takes the text, answers with chunks, then done."""

    def __init__(self, audio: list[bytes]) -> None:
        self.state = State.OPEN
        self.sent: list[dict] = []
        self.audio = audio
        self.replies: asyncio.Queue = asyncio.Queue()

    async def send(self, message: str) -> None:
        request = json.loads(message)
        self.sent.append(request)
        if request.get("continue") is False:
            for chunk in self.audio:
                await self.replies.put(json.dumps({"type": "chunk", "context_id": request["context_id"],
                                                   "data": base64.b64encode(chunk).decode(), "done": False}))
            await self.replies.put(json.dumps({"type": "done", "context_id": request["context_id"], "done": True}))

    async def recv(self) -> str:
        return await self.replies.get()


async def speak(pauses: str, audio: list[bytes], error: dict | None = None) -> tuple[bytes, CartesiaTTS, FakeSocket]:
    tts = CartesiaTTS("cartesia-test", CARTESIA_VOICES["divya"], sample_rate=RATE, pauses=pauses)
    ws = FakeSocket(audio)
    if error is not None:
        async def send(message: str) -> None:
            await ws.replies.put(json.dumps({"type": "error", "context_id": json.loads(message)["context_id"], **error}))
        ws.send = send

    async def connected():
        return ws
    tts._ensure_connected = connected
    out = b"".join([c async for c in tts.synthesize("సరే అండి, చెప్పండి.", language="te")])
    return out, tts, ws


said = [quiet_ms(300), tone_ms(400), quiet_ms(500), tone_ms(400), quiet_ms(200)]
raw = b"".join(said)
shaped, t1, ws = asyncio.run(speak("tight", said))
check("the Telugu text and language reach Cartesia", ws.sent[-1]["transcript"].strip() == "సరే అండి, చెప్పండి."
      and ws.sent[-1]["language"] == "te" and ws.sent[-1]["voice"]["id"] == CARTESIA_VOICES["divya"], ws.sent[-1])
check("tight: the dead air before speech and the long pause cut", len(shaped) < len(raw) and t1.last_silence_removed_ms > 0,
      (len(raw), len(shaped), t1.last_silence_removed_ms))
check("the speech itself is all there", len(shaped) >= len(tone_ms(800)))
untouched, t2, _ = asyncio.run(speak("off", said))
check("off: Cartesia's audio exactly as sent", untouched == raw and t2.last_silence_removed_ms == 0)

print("Cartesia out of credit")
try:
    asyncio.run(speak("tight", said, {"title": "Payment Required", "message": "Model credits limit reached",
                                      "status_code": 402}))
    check("an error is raised", False)
except CartesiaTTSError as exc:
    failure = failures.classify(exc, "Cartesia", "the voice")
    check("it is a credit failure, so the caller hears the call-back line",
          failure is not None and failure.kind == failures.CREDIT, failure)
    check("the log says how to fix it", failure is not None and "cartesia-key" in failure.fix, failure and failure.fix)
    check("the dashboard tells the owner it is Cartesia's credit",
          "(Cartesia) is out of credit" in clips.explain(exc, "divya", "Cartesia"), clips.explain(exc, "divya", "Cartesia"))

print("the dashboard: the voice, and its greeting")
voice = catalogue.voice("divya")
check("Divya is offered, a female Cartesia voice", voice.backend == "cartesia" and voice.gender == "female"
      and voice.key in CARTESIA_VOICES)
check("every Cartesia voice offered is one the agent knows",
      all(v.key in CARTESIA_VOICES for v in catalogue.VOICES if v.backend == "cartesia"))
check("three women's voices and three men's, all Cartesia (no Sarvam voice is offered: 18 Dec 2026)",
      [v.gender for v in catalogue.VOICES].count("female") == 3 and [v.gender for v in catalogue.VOICES].count("male") == 3
      and all(v.backend == "cartesia" for v in catalogue.VOICES))
check("each made in Telugu, Tamil or Hindi, and speaking all six languages",
      {v.accent for v in catalogue.VOICES} == {"te", "ta", "hi"}
      and set(catalogue.VOICE_LANGUAGES) == {"te", "ta", "hi", "kn", "ml", "en"})
check("a retired Sarvam voice becomes a Cartesia voice of the same kind",
      all(catalogue.voice(old).backend == "cartesia" and catalogue.voice(old).gender == gender
          for old, gender in (("priya", "female"), ("kavya", "female"), ("rahul", "male"), ("aditya", "male"))))
divya_set = Path("voice_agent/assets/cartesia") / "divya"
check("Divya's lines are recorded in all six languages (the set the other voices borrow)",
      all((divya_set / f"{kind}_{lang}.wav").is_file() for kind in ("goodbye", "busy", "closed", "call_back")
          for lang in catalogue.VOICE_LANGUAGES))
for v in catalogue.VOICES:
    own = (Path("voice_agent/assets/cartesia") / v.key / "voice.json").is_file()
    clip_set, exact = clip_set_for(cartesia_voice(settings(), v.key))
    # Without its own recordings (generate_goodbyes.py --cartesia <name>), a voice borrows Divya's call-back,
    # busy and closed lines, and LIVE_LINES speaks its goodbye and nudges live in its own voice.
    check(f"{v.name}: its own lines, or Divya's with its goodbye spoken live",
          (own and exact and clip_set == f"cartesia/{v.key}") or (not own and clip_set == "cartesia/divya" and not exact),
          (clip_set, exact))

version = {"greeting": "నమస్తే అండి, Example Solar నుంచి మాట్లాడుతున్నాను.", "languages": ["te", "en"],
           "voice": {"backend": "cartesia", "speaker": "divya"}}


class Bulbul:
    mode, model = "sarvam", "bulbul:v3"
    spoken = 0

    async def speak(self, text, language, speaker):
        Bulbul.spoken += 1
        return bytes(clips.CLIP_RATE)


with tempfile.TemporaryDirectory() as tmp:
    stored = asyncio.run(clips.Recorder(clips.FakeSpeaker(), Path(tmp)).clip_for("e1", version))
    check("recorded as the Cartesia clip, the backend left for the agent to fill",
          stored.endswith("_{backend}.wav") and Path(stored.replace("{backend}", "cartesia")).is_file(), stored)
    try:
        asyncio.run(clips.Recorder(Bulbul(), Path(tmp)).clip_for("e2", version))
        check("no Cartesia key on the dashboard: refused, saying why", False)
    except clips.ClipError as exc:
        check("no Cartesia key on the dashboard: refused, saying why", "Cartesia voice isn't set up" in str(exc), str(exc))
    check("and Bulbul was not paid to say it instead", Bulbul.spoken == 0)
    bulbul = asyncio.run(clips.Recorder(Bulbul(), Path(tmp)).clip_for(
        "e3", {**version, "voice": {"backend": "sarvam", "speaker": "kavya"}}))
    check("a Bulbul voice is recorded as before", Path(bulbul.replace("{backend}", "sarvam")).is_file()
          and Bulbul.spoken == 1, bulbul)
    check("no key, no Cartesia speaker", clips.make_cartesia_speaker("sarvam", "") is None
          and isinstance(clips.make_cartesia_speaker("sarvam", "k" * 20), clips.CartesiaSpeaker)
          and clips.make_cartesia_speaker("off", "k" * 20) is None)

print("\nLIVE_LINES: a voice with no recordings of its own says goodbye live, in its own voice")
import dataclasses  # noqa: E402

import call_fakes  # noqa: E402,F401
from call_fakes import FakeLLM, FakeTTS, agent_call, caller_says, default_employee  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.goodbye import GOODBYES  # noqa: E402


async def live_goodbye(live: bool) -> tuple[FakeTTS, object]:
    employee = dataclasses.replace(default_employee(load_settings()), live_lines=live)
    tts = FakeTTS()
    call = agent_call(FakeLLM(), tts=tts, employee=employee)
    await caller_says(call, "ok bye", "en-IN")
    return tts, call

tts, call = asyncio.run(live_goodbye(True))
check("the goodbye is spoken live, in the call's language, and its characters counted",
      tts.texts()[-1:] == [GOODBYES["en"]] and call.live_chars == len(GOODBYES["en"]), (tts.texts(), call.live_chars))
check("  and the call ends after it", call._hang_up_after == "goodbye")
tts, call = asyncio.run(live_goodbye(False))
check("a voice with its own recordings plays the recording: nothing is sent to the TTS",
      tts.texts() == [] and call.live_chars == 0, tts.texts())

print(f"\n{problems} FAILED" if problems else "\nall ok")
sys.exit(1 if problems else 0)
