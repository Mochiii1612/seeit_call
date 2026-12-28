"""Barge-in: the caller talking over the agent (voice_agent/barge_in.py, exotel_app.py). No
network and no API calls: Groq and the TTS are stand-ins, the Vobiz line is call_fakes.FakeWire
(it plays in real time, obeys clearAudio and answers clearedAudio), and the caller is a fake
line that sends a 20 ms frame every 20 ms. Sarvam's words arrive 0.9 s after the caller stops.

Levels are RMS per 20 ms frame, as measured on the real Vobiz call of 5 Dec 2026: the line's
noise is ~8 while the agent plays, the caller's voice 1,000-6,000.

    python test_barge_in.py
"""

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeLLM, FakeTTS, agent_call, end_call, phone_call, tone
from voice_agent import barge_in, telephony
from voice_agent.barge_in import TalkOver
from voice_agent.conversation import CUT_OFF_MARKER
from voice_agent.ops import bus

failures = 0
PACE = 15.0  # characters a second, the fake TTS's (Bulbul's is about the same)
REPLY = "Trana answers phone calls in six languages, at any hour of the day."  # 4.5 s
SARVAM_LAG_S = 0.9  # caller stops -> Sarvam's final
TELUGU = "నమస్కారం మీరు ఎలా ఉన్నారు"  # "hello, how are you": enough words to switch a call to Telugu


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")
    if not ok:
        for line in [l for l in LOG.lines if "barge-in" in l or "heard" in l][-8:]:
            print(f"         log: {line[:160]}")


def loop_time() -> float:
    return asyncio.get_running_loop().time()


async def until(condition, timeout: float = 10.0) -> bool:
    deadline = loop_time() + timeout
    while not condition():
        if loop_time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


class Line:
    """The caller's end of the line: a 20 ms frame every 20 ms. Line noise; the echo of the
    agent's audio while the line plays it (`echo`, 0 for none, as measured); the caller's
    voice while they talk. Sarvam's words come SARVAM_LAG_S after they stop."""

    def __init__(self, call, wire, *, noise: float = 8.0, echo: float = 0.0, spikes: float = 0.0) -> None:
        self.call, self.wire = call, wire
        self.noise, self.echo, self.spikes = noise, echo, spikes
        self.rng = np.random.default_rng(5)
        self.voice_until, self.voice_level = 0.0, 0.0
        self.task = asyncio.create_task(self.run())

    def frame(self, level: float) -> bytes:
        return np.clip(np.rint(self.rng.normal(0, level, 160)), -32768, 32767).astype("<i2").tobytes()

    async def run(self) -> None:
        began, n = loop_time(), 0
        while True:
            level = self.noise
            if self.spikes and n % 50 == 25:
                level = self.spikes
            if self.echo and self.wire.playing():
                level = max(level, self.echo)
            if loop_time() < self.voice_until:
                level = max(level, self.voice_level)
            self.call.on_media(telephony.Audio(self.frame(level)))
            n += 1
            await asyncio.sleep(max(0.0, began + n * 0.02 - loop_time()))

    async def say(self, seconds: float, text: str | None = None, *, level: float = 3000,
                  language: str = "en-IN") -> float:
        """The caller talks for `seconds`; returns when their voice began (event-loop time)."""
        began = loop_time()
        self.voice_until, self.voice_level = began + seconds, level
        await asyncio.sleep(seconds)
        if text is not None:
            await asyncio.sleep(SARVAM_LAG_S)
            self.call.on_stt_event(SimpleNamespace(kind="final", text=text, language=language))
        return began

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def greeted(*replies, word_delay: float = 0.0, **line):
    """A Vobiz call past its greeting (1 s, over which the line's level is learnt)."""
    llm = FakeLLM(*replies, word_delay=word_delay)
    call, wire = phone_call(llm, tts=FakeTTS(chars_per_s=PACE))
    caller = Line(call, wire, **line)
    call.play("prompt", tone(1.0))
    await until(lambda: call.state == "listening")
    return call, wire, caller, llm


def ask(call, text: str, language: str = "en-IN") -> None:
    call.on_stt_event(SimpleNamespace(kind="final", text=text, language=language))


async def into_reply(call, name: str, seconds: float) -> None:
    """Until `seconds` of reply `name` have played."""
    await until(lambda: call._sent_s.get(name, 0) > 0)
    await asyncio.sleep(seconds)  # the line starts playing the first chunk as it arrives


def history(llm, request: int) -> list[dict]:
    """The exchanges in a request, after the greeting (the agent's first turn, every call)."""
    turns = [m for m in llm.requests[request]["messages"] if m["role"] != "system"]
    return turns[1:] if turns and turns[0]["role"] == "assistant" else turns


async def hang_up(call, caller) -> None:
    await caller.stop()
    await end_call(call)


def spy_on_language(call) -> list[tuple[str, str]]:
    """Every (label, words) shown to the call's language tracker from now on."""
    seen, observe = [], call.languages.observe

    def spy(language, text):
        seen.append((language, text))
        return observe(language, text)

    call.languages.observe = spy
    return seen


# ---------------------------------------------------------------- the rules alone


def rules() -> None:
    print("the word lists: English always, plus the call's language; all of them before it is known")
    check("English call", barge_in.lists_for("en") == ("en",))
    check("Hindi call: English and Hindi", barge_in.lists_for("hi") == ("en", "hi"))
    check("language not known yet: every list", barge_in.lists_for(None) == ("en", "hi", "te", "ta", "kn", "ml"))
    hi, te, every = barge_in.lists_for("hi"), barge_in.lists_for("te"), barge_in.lists_for(None)
    for text, lists in (("Wait.", hi), ("Stop, stop!", ("en",)), ("No.", ("en",)), ("One minute please", ("en",)),
                        ("रुको", hi), ("ruko", hi), ("नहीं नहीं", hi), ("एक minute", hi), ("ఆగు", te),
                        ("vaddu", te), ("நில்லு", every), ("ಬೇಡ", every), ("വേണ്ട", every)):
        check(f"stop word in {text!r}", barge_in.stop_word(text, lists) is not None)
    check("'I know' holds no 'no'", barge_in.stop_word("I know.", ("en",)) is None)
    for text, lists in (("Hmm.", ("en",)), ("Okay okay.", ("en",)), ("OK", ("en",)), ("Yes.", ("en",)),
                        ("हाँ जी", hi), ("Haan, theek hai.", hi), ("ठीक है", hi), ("అవును", te), ("సరే", te),
                        ("சரி", every), ("ಹೌದು", every), ("ശരി", every)):
        check(f"only an acknowledgement: {text!r}", barge_in.only_acknowledgement(text, lists))
    for text in ("Okay, but how much is it?", "Hmm, what?", "", "Yes please tell me"):
        check(f"not only an acknowledgement: {text!r}", not barge_in.only_acknowledgement(text, ("en",)))

    print("\nthe core words count on every call, whatever its language (8 Dec: 'Han.' on an English call)")
    calls = {code: barge_in.lists_for(code) for code in ("en", "hi", "te", "ta", "kn", "ml")}
    for text in ("Han.", "haan", "Ha.", "Haa.", "Avunu.", "sare", "Sari.", "Seri", "okay", "OK", "Hmm.", "Yes.",
                 "Haan haan.", "accha", "Achha.", "Ji.", "Theek hai.", "हाँ", "अच्छा", "हाँ जी", "ठीक है",
                 "అవును", "సరే", "Aamaa.", "ஆமாம்", "சரி", "Haudu.", "Houdu.", "ಹೌದು", "ಸರಿ", "Athe.", "അതെ",
                 "Sheri.", "ശരി"):
        missed = [code for code, lists in calls.items() if not barge_in.only_acknowledgement(text, lists)]
        check(f"acknowledgement on every call: {text!r}", not missed, missed)
    print("  the polite forms, in Latin letters and their own script")
    for text in ("Avunandi.", "Avunu andi.", "అవునండి", "అవును అండి", "Sare andi.", "సరే అండి", "సరేనండి",
                 "Haa andi.", "హా అండి", "Ok andi.", "Okay andi.", "ok అండి", "ఓకే అండి", "Aamaanga.", "ஆமாங்க",
                 "Seringa.", "சரிங்க", "Sari ri.", "ಸರಿ ರೀ", "Aa.", "ఆ", "ಆ", "Sare sare andi.", "Aa, avunandi."):
        missed = [code for code, lists in calls.items() if not barge_in.only_acknowledgement(text, lists)]
        check(f"acknowledgement on every call: {text!r}", not missed, missed)
    for text in ("Hello.", "Avunandi, cheppandi.", "Aa, how much is it?", "Seringa, enna price?", "andi", "ri"):
        check(f"not only an acknowledgement on any call: {text!r}",
              not any(barge_in.only_acknowledgement(text, lists) for lists in calls.values()))
    for text in ("Ruko.", "aagu", "Nillu!", "wait", "Stop.", "No.", "One minute.", "nahi", "Ek minute.", "vaddu",
                 "venaam", "Beda.", "nikku", "Venda.", "रुको", "नहीं", "एक मिनट", "ఆగు", "వద్దు", "நில்லு",
                 "வேணாம்", "ನಿಲ್ಲು", "ಬೇಡ", "നിക്ക്", "വേണ്ട"):
        missed = [code for code, lists in calls.items() if barge_in.stop_word(text, lists) is None]
        check(f"stop word on every call: {text!r}", not missed, missed)
    every_ack = {p for words in barge_in.ACKNOWLEDGEMENTS.values() for p in words}
    every_stop = {p for words in barge_in.STOP_WORDS.values() for p in words}
    check("every per-language acknowledgement is in the core",
          every_ack <= set(barge_in.CORE_ACKNOWLEDGEMENTS), every_ack - set(barge_in.CORE_ACKNOWLEDGEMENTS))
    check("every per-language stop word is in the core",
          every_stop <= set(barge_in.CORE_STOP_WORDS), every_stop - set(barge_in.CORE_STOP_WORDS))
    check("no word is both an acknowledgement and a stop word",
          not {tuple(barge_in.words(p)) for p in barge_in.CORE_ACKNOWLEDGEMENTS}
          & {tuple(barge_in.words(p)) for p in barge_in.CORE_STOP_WORDS})
    check("Hindi 'आ' (come) is not an acknowledgement", not barge_in.only_acknowledgement("आ", calls["hi"]))
    check("'Han, but how much?' is more than an acknowledgement",
          not barge_in.only_acknowledgement("Han, but how much?", calls["en"]))
    core_ack, core_stop = barge_in.CORE_ACKNOWLEDGEMENTS, barge_in.CORE_STOP_WORDS
    barge_in.CORE_ACKNOWLEDGEMENTS = tuple(p for p in core_ack if p not in ("accha", "aa", "ఆ"))
    barge_in.CORE_STOP_WORDS = tuple(p for p in core_stop if p not in ("vaddu", "వద్దు"))
    try:
        check("a word native review takes out of the core still counts on its own language's calls",
              barge_in.only_acknowledgement("accha", calls["hi"]) and barge_in.only_acknowledgement("ఆ", calls["te"])
              and barge_in.stop_word("వద్దు", calls["te"]) is not None)
        check("  and before the call's language is known",
              barge_in.only_acknowledgement("aa", barge_in.lists_for(None))
              and barge_in.stop_word("vaddu", barge_in.lists_for(None)) is not None)
        check("  but no longer on other languages' calls",
              not barge_in.only_acknowledgement("accha", calls["en"]) and not barge_in.only_acknowledgement("ఆ", calls["ta"])
              and barge_in.stop_word("vaddu", calls["hi"]) is None)
    finally:
        barge_in.CORE_ACKNOWLEDGEMENTS, barge_in.CORE_STOP_WORDS = core_ack, core_stop
    check("every core word is marked for native review in the code",
          "CORE_ACKNOWLEDGEMENTS: tuple[str, ...] = (  # NATIVE REVIEW NEEDED" in Path(barge_in.__file__).read_text()
          and "CORE_STOP_WORDS: tuple[str, ...] = (  # NATIVE REVIEW NEEDED" in Path(barge_in.__file__).read_text())

    print("\nwhat words over a reply mean")
    ours = "Trana answers phone calls in six languages."

    def stops(text, paused=False, heard_ms=400, lists=("en",), **kw):
        return barge_in.verdict(text, languages=lists, paused=paused, heard_ms=heard_ms, ours=ours, **kw).stop

    check("a short 'wait': stop", stops("Wait.", heard_ms=300))
    check("a short 'hmm': carry on", not stops("Hmm.", heard_ms=300))
    check("a long 'okay okay': carry on, even though it paused the agent", not stops("Okay okay.", paused=True))
    check("a long sound with words: stop", stops("What does it cost?", paused=True))
    check("a short sound, no stop word: carry on", not stops("What?", heard_ms=200))
    check("three words or more: stop, however short it seemed", stops("tell me the price", heard_ms=200))
    check("an end-call phrase: stop", stops("bye", heard_ms=200, ends_call=True))
    check("no voice on the line: not the caller (echo or noise)", not stops("Wait.", heard_ms=0))
    check("the agent's own words: echo, carry on", not stops("answers phone calls in six", paused=True))
    check("the agent's own words in a loud voice: the caller's, and they stop it (5 Dec: 'check చేస్తాను.')",
          stops("answers phone calls in six", paused=True, loud=True))
    check("one word is never judged as echo", stops("languages, wait", heard_ms=300) and stops("no", heard_ms=200))

    print("\nhow long a sound is, frame by frame (levels as RMS per 20 ms)")

    def events(levels, rate=8000, before=()):
        """Events for `levels` over one playback; `before`: an earlier playback (the greeting)."""
        talk, rng, found = TalkOver(rate), np.random.default_rng(1), []
        for lv in before:
            talk.feed(np.rint(rng.normal(0, lv, 160)).astype("<i2").tobytes(), our_audio_playing=True)
        talk.reset()
        for i, lv in enumerate(levels):
            frame = np.rint(rng.normal(0, lv, 160)).astype("<i2").tobytes()
            found += [(i, e) for e in talk.feed(frame, our_audio_playing=True)]
        return found, talk

    quiet = [8] * 50
    found, _ = events(quiet + [1300] * 5 + quiet)
    check("a 100 ms blip (5 Dec's reply-4: 80-140 ms) does nothing", found == [], found)
    found, _ = events(quiet + [3000] * 19 + quiet)
    check("380 ms of voice does not pause", found == [], found)
    found, _ = events(quiet + [3000] * 20 + quiet)
    check("400 ms pauses, at the 400th ms", found == [(69, "pause")], found)
    found, _ = events(quiet + [3000] * 6 + [8] * 2 + [3000] * 6 + [8] * 2 + [3000] * 4 + quiet)
    check("5 Dec's reply-6: 400 ms with gaps, 320 ms voiced, pauses", [e for _, e in found] == ["pause"], found)
    found, _ = events(quiet + ([3000] * 6 + [8] * 7) * 3 + [3000] * 6 + quiet)
    check("syllables with 140 ms gaps are one sound", [e for _, e in found] == ["pause"], found)
    found, _ = events(quiet + ([3000] * 1 + [8] * 7) * 6 + quiet)
    check("clicks 140 ms apart are not a voice (under half of it voiced)", found == [], found)
    found, _ = events(quiet + ([3000] * 3 + [8] * 9) * 6 + quiet)
    check("a gap of 180 ms ends a sound", found == [], found)
    found, _ = events(quiet + [3000] * 31 + quiet)
    check("600 ms voiced: really talking", [e for _, e in found] == ["pause", "talking"], found)
    _, talk = events([400] * 150)
    check(f"the threshold rises with the line's level while we play (echo 400 -> {talk.threshold:.0f})",
          1400 < talk.threshold < 1800, talk.threshold)
    found, talk = events([400] * 50 + [1000] * 30, before=[400] * 50)
    check("so, after the greeting, echo-loud sound does not count, and does not pause",
          found == [] and talk.heard_ms == 0, found)
    found, _ = events([400] * 50 + [5000] * 25, before=[400] * 50)
    check("the caller's voice over it still does", [e for _, e in found] == ["pause"], found)

    print("\na loud voice cannot be echo: long enough to pause, peaking at twice the threshold")
    _, talk = events(quiet + [3000] * 20 + quiet)
    check("400 ms at 3,000 (threshold 250): loud", talk.loud)
    _, talk = events(quiet + [400] * 30 + quiet)
    check("600 ms at 400, under twice the threshold: not loud", not talk.loud and talk.heard_ms >= 500,
          (talk.loud, talk.heard_ms))
    _, talk = events(quiet + [3000] * 15 + quiet)
    check("300 ms at 3,000, too short to pause: not loud", not talk.loud)
    _, talk = events([400] * 50 + [2500] * 25, before=[400] * 50)
    check(f"over echo (threshold {talk.threshold:.0f}), 500 ms at 2,500: under twice it, not loud",
          not talk.loud and talk.heard_ms > 0, (talk.loud, talk.threshold))
    _, talk = events([400] * 50 + [5000] * 25, before=[400] * 50)
    check("but at 5,000: loud", talk.loud, talk.threshold)
    talk.reset()
    check("and each playback starts with none heard", not talk.loud)


# ---------------------------------------------------------------- whole calls


async def talk_over() -> None:
    print("\nthe caller talks over a reply (5 Dec's reply-3: 1 s of voice)")
    call, wire, caller, llm = await greeted(REPLY, "It costs nothing to try.")
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    onset = await caller.say(1.0, "And how much does it cost?")
    cleared = wire.times("clearAudio")
    # 0.4 s of sound is 20 frames; the 20th arrives 19 ticks (0.38 s) after the first, a little
    # less when the fake line's first tick woke late (seen once: 0.3796 s).
    check("the agent was stopped 0.4-0.6 s after the caller began",
          len(cleared) == 1 and 0.36 <= cleared[0] - onset <= 0.6, [c - onset for c in cleared])
    sent_then = call._sent_s.get("reply-1", 0)
    await until(lambda: len(llm.requests) == 2 and call.state == "listening", timeout=10)
    check("no more of the reply went out after the pause", call._sent_s.get("reply-1", 0) == sent_then)
    check("nothing was sent between clearAudio and Vobiz's clearedAudio", wire.raced == 0, wire.raced)
    # REPLY is one sentence, so the caller heard only part of it: a fragment never goes into
    # the call's memory (8 Dec 2026: Qwen copied cut-off turns until it said nothing).
    check("memory: no agent turn for a reply heard only in part; the caller's words are asked together",
          history(llm, 1) == [{"role": "user", "content": "What does Trana do? And how much does it cost?"}],
          history(llm, 1))
    note = "\n".join(m["content"] for m in llm.requests[1]["messages"] if m["role"] == "system")
    check("  and no note about a reply the model cannot see", "interrupted your last reply" not in note)
    turn = [t for t in bus.calls[call.call_id]["turns"] if t["n"] == 1][0]
    shown = turn["reply"]
    heard_chars = len(shown) - 2
    started = first_reply_audio(wire, call)
    reply_played = cleared[0] - started if started and cleared else 0
    check("the dashboard shows the reply as far as the caller heard it", shown.endswith(" …")
          and REPLY.startswith(shown[:-2]) and len(shown) < len(REPLY), shown)
    check(f"  about as much as played (~{reply_played * PACE:.0f} characters; shown {heard_chars})",
          abs(heard_chars - reply_played * PACE) <= 14, (heard_chars, reply_played * PACE))
    check("the dashboard marks the turn as interrupted",
          turn.get("interrupted") and any(g.startswith("barge-in: interrupted after") for g in turn["guards"]),
          turn["guards"])
    await hang_up(call, caller)


async def talk_over_after_a_sentence() -> None:
    print("\nthe caller talks over a reply after its first sentence (8 Dec's 'Han.' over 'No worries.')")
    reply = "Happy to help. Trana answers phone calls in six languages, at any hour of the day."
    call, wire, caller, llm = await greeted(reply, "It costs nothing to try.")
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    await caller.say(1.0, "And how much does it cost?")
    await until(lambda: len(llm.requests) == 2 and call.state == "listening", timeout=10)
    check("memory: the whole sentence heard, then the cut-off marker, then the caller's words",
          history(llm, 1) == [{"role": "user", "content": "What does Trana do?"},
                              {"role": "assistant", "content": f"Happy to help. {CUT_OFF_MARKER}"},
                              {"role": "user", "content": "And how much does it cost?"}], history(llm, 1))
    note = "\n".join(m["content"] for m in llm.requests[1]["messages"] if m["role"] == "system")
    check("  the model is told, once, what they heard", 'they heard only: "Happy to help."' in note, note[-300:])
    await hang_up(call, caller)


def first_reply_audio(wire, call) -> float | None:
    """When the line started playing the first reply: after the greeting's 1 s of audio."""
    plays = wire.times("playAudio")
    greeting_chunks = int(round(1.0 / call.seconds(call.chunk_bytes)))
    return plays[greeting_chunks] if len(plays) > greeting_chunks else None


async def blip() -> None:
    print("\na 100 ms blip over a reply (5 Dec's reply-4)")
    call, wire, caller, llm = await greeted(REPLY)
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    await caller.say(0.1, level=1300)
    await until(lambda: call.state == "listening", timeout=10)
    check("the reply played to the end, nothing cleared", not wire.times("clearAudio") and wire.dropped_s == 0)
    check("memory holds the whole reply", call.conversation.messages("x")[-2]["content"] == REPLY)
    check("no second request", len(llm.requests) == 1)
    await hang_up(call, caller)


async def echo_noise() -> None:
    print("\nthe line's own noise while the agent plays (8, with spikes to 30, as measured)")
    call, wire, caller, llm = await greeted(REPLY, spikes=30)
    ask(call, "What does Trana do?")
    await until(lambda: call.state == "playing")
    await until(lambda: call.state == "listening", timeout=10)
    check("the reply played to the end", not wire.times("clearAudio") and wire.dropped_s == 0)
    check(f"the threshold stayed at the floor ({call.talk.threshold:.0f})", call.talk.threshold == barge_in.MIN_LEVEL)
    await hang_up(call, caller)

    print("\na leaky line: our own voice comes back at 400 (not measured on a real line yet)")
    call, wire, caller, llm = await greeted(REPLY, REPLY, "English, Hindi and Telugu, among others.", echo=400)
    ask(call, "What does Trana do?")
    await until(lambda: call.state == "playing")
    await until(lambda: call.state == "listening", timeout=10)
    check(f"the echo alone does not stop the reply (threshold {call.talk.threshold:.0f})",
          not wire.times("clearAudio") and call.talk.threshold > 4 * 300, call.talk.threshold)
    ask(call, "Say that again?")
    await into_reply(call, "reply-2", 1.5)
    onset = await caller.say(0.8, "Sorry, which languages?")
    cleared = wire.times("clearAudio")
    check("the caller's voice over the echo still does", len(cleared) == 1 and cleared[0] - onset <= 0.6,
          [c - onset for c in cleared])
    await until(lambda: len(llm.requests) == 3 and call.state == "listening", timeout=10)
    await hang_up(call, caller)


async def acknowledgements() -> None:
    print("\n'hmm' over a reply: shorter than 0.4 s, so the agent never pauses")
    call, wire, caller, llm = await greeted(REPLY)
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    await caller.say(0.3, "Hmm.", level=1500)
    await until(lambda: call.state == "listening", timeout=10)
    check("not paused, nothing cleared", not wire.times("clearAudio"))
    check("the reply played to the end and memory holds all of it",
          call.conversation.messages("x")[-2]["content"] == REPLY and wire.dropped_s == 0)
    check("'hmm' is not answered", len(llm.requests) == 1)
    await hang_up(call, caller)

    print("\n'Han.' over a reply on an English call: pauses it, then it carries on (8 Dec 2026)")
    call, wire, caller, llm = await greeted(REPLY)
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    await caller.say(0.7, "Han.")
    await until(lambda: call.state == "listening", timeout=10)
    check("the call is English", call.languages.current == "en", call.languages.current)
    check("carried on, not answered", len(llm.requests) == 1 and call.barge_ins["carried on"] == 1
          and call.barge_ins["interrupted"] == 0, call.barge_ins)
    check("memory holds the whole reply", call.conversation.messages("x")[-2]["content"] == REPLY)
    await hang_up(call, caller)

    print("\n'okay okay' over a reply: long enough to pause it, then it carries on")
    call, wire, caller, llm = await greeted(REPLY)
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    onset = await caller.say(0.7, "Okay okay.")
    await until(lambda: call.state == "listening", timeout=10)
    cleared = wire.times("clearAudio")
    check("paused at 0.4 s", len(cleared) == 1 and cleared[0] - onset <= 0.6, [c - onset for c in cleared])
    check("then carried on: the caller heard the whole reply, the dropped part sent again",
          abs(wire.played_s - 1.0 - len(REPLY) / PACE) <= 0.1, (wire.played_s, 1.0 + len(REPLY) / PACE))
    check("nothing sent between clearAudio and clearedAudio", wire.raced == 0, wire.raced)
    check("memory holds the whole reply", call.conversation.messages("x")[-2]["content"] == REPLY)
    check("not answered", len(llm.requests) == 1 and call.barge_ins["carried on"] == 1)
    await hang_up(call, caller)

    print("\na pause that comes to nothing (no words from Sarvam): carries on after 1.5 s")
    call, wire, caller, llm = await greeted(REPLY)
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.0)
    onset = await caller.say(0.5)  # a cough: Sarvam returns nothing
    await until(lambda: call._pause is None and call._unpaused.is_set(), timeout=5)
    resumed = loop_time() - onset
    await until(lambda: call.state == "listening", timeout=10)
    check(f"paused, then carried on {resumed:.1f} s after the sound began",
          len(wire.times("clearAudio")) == 1 and 1.4 <= resumed <= 2.6, resumed)
    check("the whole reply was heard", abs(wire.played_s - 1.0 - len(REPLY) / PACE) <= 0.1, wire.played_s)
    await hang_up(call, caller)

    print("\npaused after the reply's checkpoint was sent: the clear voids it, and a new one goes out")
    call, wire, caller, llm = await greeted("Short reply here.")
    ask(call, "Hi")
    await until(lambda: "reply-1" in call._markers)
    call.pause_reply()
    await until(lambda: wire.times("clearAudio"))
    check("the line was told to drop what it had queued", len(wire.times("clearAudio")) == 1)
    await call.resume_reply("a test")
    await until(lambda: call.state == "listening", timeout=5)
    check("the reply's end was asked for again, as reply-1#2, and came back",
          [w for _, w in wire.events if w.startswith("checkpoint reply-1")] == ["checkpoint reply-1",
                                                                                "checkpoint reply-1#2"]
          and "reply-1#2" in call.marks_back)
    check("the whole reply was heard", abs(wire.played_s - 1.0 - len("Short reply here.") / PACE) <= 0.1,
          wire.played_s)
    await hang_up(call, caller)


async def stop_words() -> None:
    print("\n'wait' over a reply: too short to pause it, so it stops when Sarvam's word arrives")
    call, wire, caller, llm = await greeted(REPLY, "Sure, go ahead.")
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.5)
    onset = await caller.say(0.3, "Wait.")
    await until(lambda: len(llm.requests) == 2 and call.state == "listening", timeout=10)
    cleared = wire.times("clearAudio")
    check("stopped when the word came, not before",
          len(cleared) == 1 and cleared[0] - onset >= 0.3 + SARVAM_LAG_S - 0.05, [c - onset for c in cleared])
    check("and the caller's 'wait' is answered, with their question: they heard no whole sentence",
          history(llm, 1) == [{"role": "user", "content": "What does Trana do? Wait."}], history(llm, 1))
    await hang_up(call, caller)

    print("\n'रुको' on a Hindi call")
    reply = "Trana छह भाषाओं में phone calls का जवाब देता है, दिन हो या रात।"
    call, wire, caller, llm = await greeted(reply, "ठीक है।")
    ask(call, "Trana क्या करता है?", "hi-IN")
    await into_reply(call, "reply-1", 1.0)
    await caller.say(0.3, "रुको", language="hi-IN")
    await until(lambda: len(llm.requests) == 2, timeout=10)
    check("stopped, and answered", len(wire.times("clearAudio")) == 1 and len(llm.requests) == 2
          and history(llm, 1)[-1]["content"].endswith("रुको"), history(llm, 1))
    check("'ruko' alone ends a call when the agent is quiet, but said over it, the call goes on",
          not wire.closed and call._hang_up_after is None)
    await until(lambda: call.state == "listening", timeout=10)
    ask(call, "रुको", "hi-IN")
    await until(lambda: call._hang_up_after == "goodbye", timeout=5)
    check("(said when the agent is quiet, it still ends the call)", call._hang_up_after == "goodbye")
    await hang_up(call, caller)


async def over_the_greeting() -> None:
    print("\nthe caller says 'hello?' over the greeting: it plays on, then the agent answers")
    llm = FakeLLM("Hi! How can I help?")
    call, wire = phone_call(llm, tts=FakeTTS(chars_per_s=PACE))
    caller = Line(call, wire)
    call.play("prompt", tone(2.5))
    await asyncio.sleep(0.4)
    await caller.say(0.6, "Hello?")
    check("heard while the greeting still played", call.state == "playing" and call._awaiting_mark == "prompt")
    await until(lambda: len(llm.requests) == 1, timeout=10)
    check("the greeting was not cut", not wire.times("clearAudio") and wire.dropped_s == 0)
    check("its end came first, then the answer to 'hello?'",
          "prompt" in call.marks_back and history(llm, 0)[-1]["content"] == "Hello?", history(llm, 0))
    check("and the caller's words counted towards the call's language", call.languages.current == "en",
          call.languages.current)

    def timings() -> dict:
        turns = [t for t in bus.calls[call.call_id]["turns"] if t["n"] == 1]
        return (turns[0].get("timings") or {}) if turns else {}

    await until(lambda: timings().get("total_ms") is not None, timeout=10)
    got = timings()
    check("its latency shows the wait for the greeting as its own row, not as the LLM's",
          (got.get("held_ms") or 0) >= exotel_app.HELD_ROW_S * 1000 and (got.get("llm_first_ms") or 0) < 100, got)
    await hang_up(call, caller)

    print("\nwords over the greeting with no voice on the line, or that are the greeting itself: echo, "
          "ignored completely")
    llm = FakeLLM("Hi!")
    call, wire = phone_call(llm, tts=FakeTTS(chars_per_s=PACE))
    caller = Line(call, wire)
    seen = spy_on_language(call)
    call.play("prompt", tone(2.0))
    await asyncio.sleep(0.5)
    ask(call, TELUGU, "te-IN")  # Sarvam heard words, the line carried no voice
    await caller.say(0.6, level=400)
    ask(call, call.employee.greeting_text)  # a faint voice (not LOUD_VOICE), and our own greeting's words
    await until(lambda: call.state == "listening", timeout=10)
    await asyncio.sleep(0.2)
    check("no turn started", not llm.requests, [r["messages"][-1] for r in llm.requests])
    check("the language tracker never saw them: the call's language is still unknown",
          not seen and call.languages.current is None and not call.languages.ignored,
          (seen, call.languages.current, call.languages.ignored))
    check("nor did they count as the caller's words", not call.finals and call.barge_ins["echo"] == 2,
          (call.finals, call.barge_ins))
    await hang_up(call, caller)


async def echo_and_language() -> None:
    print("\necho over a reply: no pause, no turn, and the call's language unchanged")
    call, wire, caller, llm = await greeted(REPLY, "సరే, చెప్పండి.")
    ask(call, "What does Trana do?")  # the call settles on English
    seen = spy_on_language(call)
    await into_reply(call, "reply-1", 1.0)
    call._nudges = 1  # one nudge so far: echo must not count as the caller being there
    ask(call, TELUGU, "te-IN")  # Sarvam heard words, the line carried no voice
    await caller.say(0.2)  # a cough: a voice, too short to pause the agent
    ask(call, "six languages at any hour", "hi-IN")  # then our own words, labelled Hindi
    await asyncio.sleep(0.3)
    check("the reply played on, never paused", call._pause is None and not wire.times("clearAudio"))
    check("the language tracker never saw the echo: the call is still in English",
          not seen and call.languages.current == "en" and not call.languages.ignored,
          (seen, call.languages.current, call.languages.ignored))
    check("no turn, and the echo did not count as the caller's words",
          len(llm.requests) == 1 and len(call.finals) == 1 and call._nudges == 1 and call.barge_ins["echo"] == 2,
          (len(llm.requests), call.finals, call._nudges, call.barge_ins))

    print("\nthe caller's own words over the same reply do count")
    said = "నాకు తెలుగులో చెప్పండి దయచేసి"  # "tell me in Telugu, please"
    await caller.say(1.0, said, language="te-IN")
    await until(lambda: len(llm.requests) == 2, timeout=10)
    check("they stopped the reply and switched the call to Telugu",
          len(wire.times("clearAudio")) == 1 and seen == [("te-IN", said)]
          and call.languages.current == "te" and call.barge_ins["interrupted"] == 1,
          (wire.times("clearAudio"), seen, call.languages.current, call.barge_ins))
    await hang_up(call, caller)


async def loud_own_words() -> None:
    print("\nthe caller says the agent's own words in a loud voice: theirs, not echo (5 Dec, 'check చేస్తాను.')")
    call, wire, caller, llm = await greeted(REPLY, "Yes, six: English, Hindi, Telugu, Tamil, Kannada and Malayalam.")
    ask(call, "What does Trana do?")
    await into_reply(call, "reply-1", 1.0)
    await caller.say(1.0, "Six languages?", level=5000)  # both words are in the reply
    await until(lambda: len(llm.requests) == 2, timeout=10)
    check("not taken for echo", call.barge_ins["echo"] == 0, call.barge_ins)
    check("they stopped the reply, and were answered",
          call.barge_ins["interrupted"] == 1 and len(llm.requests) == 2
          and history(llm, 1)[-1]["content"].endswith("Six languages?"), (call.barge_ins, history(llm, 1)[-1:]))
    await hang_up(call, caller)


async def heard_nothing() -> None:
    print("\nthe caller keeps talking while the model is still thinking: one question, and Groq stopped")
    words = "It is sunny today, about thirty one degrees, with a light breeze in the evening."
    llm = FakeLLM(words, "It is sunny in Chennai, about thirty one degrees.", word_delay=0.25)
    call, wire, caller, _ = await greeted()
    call.llm = llm
    ask(call, "What's the weather")
    await asyncio.sleep(0.2)
    await caller.say(0.8, "in Chennai today?")
    await until(lambda: len(llm.requests) == 2, timeout=10)
    check("the reply being made was stopped: Groq's stream closed early", llm.stopped_early == 1, llm.stopped_early)
    check("none of it was played", "reply-1" not in call._sent_s)
    check("both parts are answered as one question",
          history(llm, 1)[-1]["content"] == "What's the weather in Chennai today?", history(llm, 1))
    check("and memory has no half-exchange for the first part", len(history(llm, 1)) == 1, history(llm, 1))
    await hang_up(call, caller)


async def goodbye() -> None:
    print("\nthe goodbye cannot be interrupted")
    call, wire, caller, llm = await greeted()
    call._hang_up_after = "goodbye"
    call.play("goodbye", tone(1.5))
    await asyncio.sleep(0.3)
    await caller.say(0.8, "Wait wait, one more thing")
    await until(lambda: wire.closed, timeout=5)
    check("not paused or cleared, and the call ended", not wire.times("clearAudio") and wire.closed)
    check("the words were ignored", not llm.requests and any("heard while the agent was speaking, ignored" in l
                                                            for l in LOG.lines[-20:]))
    await hang_up(call, caller)


async def exotel() -> None:
    print("\nExotel: off unless BARGE_IN names it")
    call = agent_call(FakeLLM())
    check("BARGE_IN unset: on for Vobiz only", exotel_app.barge_in_providers() == {"vobiz"} and not call.barge_in)
    call.info = telephony.CallStarted("c", "s", "", "", 8000, "")
    call.state = "playing"
    call.on_media(telephony.Audio(tone(0.02)))
    check("Sarvam hears silence while the agent speaks, as before", call._stt_queue.get_nowait() == bytes(320))
    ask(call, "Wait.")
    check("and words over the agent are ignored, as before",
          "(heard while the agent was speaking, ignored)" in LOG.lines[-1], LOG.lines[-1])
    os.environ["BARGE_IN"] = "vobiz,exotel"
    check("BARGE_IN=vobiz,exotel: on for Exotel too", agent_call(FakeLLM()).barge_in)
    os.environ["BARGE_IN"] = ""
    call, wire = phone_call()
    check("BARGE_IN= (empty): off for Vobiz too", not call.barge_in)
    del os.environ["BARGE_IN"]
    await end_call(call)


# ---------------------------------------------------------------- the 9 Dec 18:11 test call


def long_speech_rule() -> None:
    print("\n1 s or more of speech is never 'a short sound' (9 Dec: 4.4 s came back as 'Hello.')")
    en = ("en",)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=4400, ours=REPLY, spoke_ms=4410)
    check("'Hello.' after 4.4 s of speech: stops the reply", said.stop and said.why == "4.4 s of speech", said)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=1000, ours=REPLY, spoke_ms=1000)
    check("  exactly 1.0 s: stops it too", said.stop, said)
    said = barge_in.verdict("I", languages=en, paused=False, heard_ms=800, ours=REPLY, spoke_ms=820)
    check("'I' after 0.8 s: still a short sound, the reply carries on", not said.stop
          and said.why == "a short sound with no stop word", said)
    said = barge_in.verdict("Okay.", languages=en, paused=False, heard_ms=1600, ours=REPLY, spoke_ms=1620)
    check("'Okay.' after 1.6 s: an acknowledgement still carries on", not said.stop
          and said.why == "an acknowledgement", said)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=40, ours=REPLY, spoke_ms=4410)
    check("no voice on our side of the line: still not the caller's", not said.stop, said)


def go_ahead_rule() -> None:
    print("\n'go on' words never stop a reply (28 Dec: 'ఆ చెప్పండి.', 'చెప్పండి Sir.' stopped four replies in a row)")
    te = barge_in.lists_for("te")
    for text, ms in (("ఆ చెప్పండి.", 2900), ("చెప్పండి Sir.", 1800), ("చెప్పండి.", 900), ("Cheppandi sir", 1200),
                     ("Haan ji, boliye.", 1500), ("Go ahead.", 700), ("சொல்லுங்க", 800), ("Sir.", 500)):
        said = barge_in.verdict(text, languages=te, paused=True, heard_ms=ms, ours=REPLY, spoke_ms=ms)
        check(f"{text!r} ({ms / 1000:.1f} s) over a reply: it carries on", not said.stop and "go on" in said.why, said)
    for text, ms, why in (("Cheppandi, fee entha?", 1800, "a question after it"), ("తెలుగు.", 900, "not a go-on word"),
                          ("చెప్పండి.", 4000, "4 s of speech is real speech"), ("Wait, sir.", 900, "a stop word")):
        said = barge_in.verdict(text, languages=te, paused=True, heard_ms=ms, ours=REPLY, spoke_ms=ms)
        check(f"  {text!r} ({ms / 1000:.1f} s) still stops it: {why}", said.stop, said)
    check("  'చెప్పండి' said while the agent is quiet is still a turn, not an acknowledgement",
          not barge_in.only_acknowledgement("చెప్పండి", te))
    check("  no go-on word is a stop word",
          not {tuple(barge_in.words(p)) for p in barge_in.GO_AHEADS}
          & {tuple(barge_in.words(p)) for p in barge_in.CORE_STOP_WORDS})


def noisy_line_rules() -> None:
    print("\nNOISY_LINE (10 Dec 14:18: background under the caller, and 'Hello.' threw away a reply not yet heard)")
    en = ("en",)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=1100, ours=REPLY, spoke_ms=1120,
                            nothing_heard=True)
    check("'Hello.' (1.1 s) over a reply the caller has heard none of: the reply plays", not said.stop, said)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=1100, ours=REPLY, spoke_ms=1120)
    check("  NOISY_LINE off (or some of it heard): stopped, as before", said.stop, said)
    said = barge_in.verdict("Hello? Can you hear me?", languages=en, paused=False, heard_ms=2000, ours=REPLY,
                            spoke_ms=2100, nothing_heard=True)
    check("'Hello? Can you hear me?' (2.1 s): the reply plays", not said.stop, said)
    said = barge_in.verdict("హలో", languages=("en", "te"), paused=False, heard_ms=800, ours=REPLY, spoke_ms=1200,
                            nothing_heard=True)
    check("'హలో': the reply plays", not said.stop, said)
    said = barge_in.verdict("Hello.", languages=en, paused=False, heard_ms=4400, ours=REPLY, spoke_ms=4410,
                            nothing_heard=True)
    check("9 Dec's 4.4 s that came back as 'Hello.': still stops it", said.stop, said)
    said = barge_in.verdict("Hello, I want solar for my shop.", languages=en, paused=False, heard_ms=2000,
                            ours=REPLY, spoke_ms=2000, nothing_heard=True)
    check("'Hello, I want solar for my shop.': a real addition, stops it", said.stop, said)
    said = barge_in.verdict("Hello, wait.", languages=en, paused=False, heard_ms=900, ours=REPLY, spoke_ms=900,
                            nothing_heard=True)
    check("'Hello, wait.': the stop word wins", said.stop and "stop word" in said.why, said)

    rate, frame = 8000, 160  # 20 ms at 8 kHz
    rng = np.random.default_rng(3)

    def noise(level: float, seconds: float) -> bytes:
        return np.clip(rng.normal(0, level, int(rate * seconds)), -32768, 32767).astype("<i2").tobytes()

    def pauses(talk: TalkOver, pcm: bytes) -> list[str]:
        return [e for i in range(0, len(pcm), frame * 2) for e in talk.feed(pcm[i:i + frame * 2], our_audio_playing=False)
                if e == "pause"]

    for on in (True, False):
        talk = TalkOver(rate, noise_floor=on)
        talk.listen(noise(800, 2.0))  # 2 s of background while listening
        background = pauses(talk, noise(800, 1.0) + noise(1500, 0.6))  # a reply being made; a little louder
        caller = pauses(talk, noise(6000, 0.6))
        if on:
            check("background (RMS ~800) learned while listening", 600 < talk.background < 900, talk.background)
            check("  a sound only twice the background does not pause the reply", not background, background)
            check("  the caller's voice (RMS ~6,000) still does", caller == ["pause"], caller)
        else:
            check("NOISY_LINE off: the background is not learned, and that sound pauses it, as before",
                  talk.background == 0 and background == ["pause"], (talk.background, background))


async def hello_over_a_reply_being_made() -> None:
    print("\n'Hello.' (1.1 s) while a reply is still being made (10 Dec 14:18 reply-2)")
    for on in (True, False):
        llm = FakeLLM("Yes, I can hear you. Is this for your home or a business?", "unused", word_delay=0.3)
        call, wire, caller, _ = await greeted()
        call.llm, call.noisy_line = llm, on
        ask(call, "Can you speak in Telugu?")
        await asyncio.sleep(0.2)
        await talks_with_vad(call, caller, 1.1, "Hello.")
        if on:
            await until(lambda: call.state == "listening", timeout=10)
            check("the reply carries on and plays: one request", len(llm.requests) == 1
                  and call._sent_s.get("reply-1", 0) > 1, (len(llm.requests), call._sent_s))
        else:
            await until(lambda: len(llm.requests) == 2, timeout=10)
            check("  NOISY_LINE off: thrown away and asked again, as before", len(llm.requests) == 2, len(llm.requests))
        await hang_up(call, caller)


async def talks_with_vad(call, caller, seconds: float, text: str, language: str = "en-IN") -> None:
    """The caller talks for `seconds`, with Sarvam's VAD events around it, then Sarvam's final."""
    call.on_stt_event(SimpleNamespace(kind="speech_start"))
    await caller.say(seconds)
    call.on_stt_event(SimpleNamespace(kind="speech_end"))
    await asyncio.sleep(0.25)
    call.on_stt_event(SimpleNamespace(kind="final", text=text, language=language))


async def long_speech_over_a_reply_being_made() -> None:
    print("\nthe caller talks 4.4 s while a reply is still being made, and Sarvam returns only 'Hello.' "
          "(9 Dec reply-9)")
    llm = FakeLLM("I speak English, Telugu, Hindi and Tamil. How can I help with your home solar setup?",
                  "Sure, what would you like to learn?", word_delay=0.3)
    call, wire, caller, _ = await greeted()
    call.llm = llm
    ask(call, "Can you speak in Japanese?")
    await asyncio.sleep(0.2)
    await talks_with_vad(call, caller, 4.4, "Hello.")
    await until(lambda: len(llm.requests) == 2, timeout=10)
    check("the reply was stopped, not carried on over them", len(llm.requests) == 2
          and any("4.4 s of speech" in line for line in LOG.lines[-30:]), [l for l in LOG.lines[-30:] if "barge-in" in l])
    check("  and their words are answered", llm.requests[1]["messages"][-1]["content"].endswith("Hello.")
          or any(m["role"] == "user" and "Hello." in m["content"] for m in llm.requests[1]["messages"]),
          history(llm, 1))
    await hang_up(call, caller)

    print("  the same with 0.6 s of speech: a short sound, the reply carries on")
    llm = FakeLLM("I speak English, Telugu, Hindi and Tamil.", "unused", word_delay=0.1)
    call, wire, caller, _ = await greeted()
    call.llm = llm
    ask(call, "Can you speak in Japanese?")
    await asyncio.sleep(0.2)
    await talks_with_vad(call, caller, 0.6, "Hello.")
    await until(lambda: call.state == "listening", timeout=10)
    check("  one request only, and the reply played", len(llm.requests) == 1 and call._sent_s.get("reply-1", 0) > 1,
          (len(llm.requests), call._sent_s))
    await hang_up(call, caller)


async def fuller_final() -> None:
    print("\nSarvam's final has fewer words than its last partial: the partial is used (9 Dec, twice)")
    call = agent_call(FakeLLM())
    call.mode = "transcribe"  # the finals are recorded, and no turn starts

    def utterance(idx, partials, final, language="en-IN", final_idx=None):
        for text in partials:
            call.on_stt_event(SimpleNamespace(kind="partial", text=text, utterance_idx=idx, language=None))
        call.on_stt_event(SimpleNamespace(kind="final", text=final, utterance_idx=idx if final_idx is None
                                          else final_idx, language=language))
        return call.finals[-1][1]

    got = utterance(7, ["I", "I mean, exactly", "I mean, exactly. I speak"], "Hello.")
    check("'Hello.' after the partial 'I mean, exactly. I speak': the partial", got == "I mean, exactly. I speak", got)
    check("  and the log says so", "has fewer words than its last partial" in LOG.lines[-2], LOG.lines[-2])
    check("  the final's line names its utterance", "(utterance 7)" in LOG.lines[-1], LOG.lines[-1])
    got = utterance(8, ["I want to learn"], "")
    check("an empty final after the partial 'I want to learn': the partial", got == "I want to learn", got)
    got = utterance(9, ["Can you"], "Can you speak in Japanese?")
    check("a final with more words than the partial: the final", got == "Can you speak in Japanese?", got)
    telugu = "నాకు తెలిసినంతవరకు అంతే"
    got = utterance(10, ["However, whatever happens been said, whatever happens, with"], telugu, "te-IN")
    check("a partial in another script (an English rendering of Telugu): the final", got == telugu, got)
    got = utterance(11, ["I mean, exactly. I speak"], "Hello.", final_idx=12)
    check("a partial of another utterance: the final", got == "Hello.", got)
    call.on_stt_event(SimpleNamespace(kind="partial", text="Some words here", utterance_idx=13, language=None))
    call.on_stt_event(SimpleNamespace(kind="final", text="Words.", utterance_idx=13, language="en-IN"))
    got = utterance(14, [], "Yes.")
    check("a partial is used once, for its own final only", got == "Yes.", got)
    check("three finals in all were replaced by their partial", call.fuller_partials == 3, call.fuller_partials)

    print("\n10 Dec 23:45 (STT_FINALS): a keyterm Sarvam added, and a partial only a word longer")
    call._keyterms = ("Power Astra Solar", "Power Astra", "Nellore")
    final = "Like around ஒரு 2000 இருக்கும்."
    got = utterance(20, ["லைக் அரௌண்ட் ஒரு டூ தௌசண்ட் இருக்கும்"], final, "ta-IN")
    check("a partial with one more word (English spelled in Tamil letters): the final", got == final, got)
    got = utterance(21, ["நான் வந்து உன்னை பற்றி கேட்டேன் உங்கள் டீம் பற்றி இல்லை"],
                    "நான் வந்து உன்ன பத்தி கேட்டேன். Power Astra Solar.", "ta-IN")
    check("'Power Astra Solar.' the partial does not have is left out; what is left is short: the partial",
          got == "நான் வந்து உன்னை பற்றி கேட்டேன் உங்கள் டீம் பற்றி இல்லை", got)
    check("  and the log says so", any("a keyterm its partial does not have" in line for line in LOG.lines[-4:]))
    got = utterance(22, ["எனக்கு solar வேணும்"], "எனக்கு solar வேணும். Power Astra Solar.", "ta-IN")
    check("the keyterm left out, the rest of the final kept", got == "எனக்கு solar வேணும்.", got)
    got = utterance(23, ["Is Power Astra"], "Is Power Astra Solar in Nellore?")
    check("a keyterm inside a sentence the caller said is theirs: the final", got == "Is Power Astra Solar in Nellore?", got)
    got = utterance(24, ["Power Astra Solar"], "Power Astra Solar.")
    check("a keyterm the partial has too is the caller's", got == "Power Astra Solar.", got)

    print("\n11 Dec 22:34 (KEYTERM_SWAPS): the business name put in place of what the caller said")
    got = utterance(25, ["మా", "మా ఇల్లు కాంక్ర"], "మా ఇల్లు Power Astra Solar ఉంది.", "te-IN")
    check("'మా ఇల్లు Power Astra Solar ఉంది.' after the partial 'మా ఇల్లు కాంక్ర': the partial's word put back",
          got == "మా ఇల్లు కాంక్ర ఉంది.", got)
    check("  and the log says so", any("where its partial heard 'కాంక్ర'" in line for line in LOG.lines[-4:]))
    got = utterance(26, ["నేను అడగలేదు నాకు సబ్సిడీ గురించి అసలు అవసరమే"],
                    "నేను అడగలేదు. నాకు Power Astra Solar గురించి అసలు అవసరమే లేదు.", "te-IN")
    check("mid-sentence, with the final's last word ('లేదు', not) kept",
          got == "నేను అడగలేదు. నాకు సబ్సిడీ గురించి అసలు అవసరమే లేదు.", got)
    got = utterance(27, ["Once again, make a call to"], "Once I make a call to Ongole.")
    check("an area after the partial's last word (it lags): the final", got == "Once I make a call to Ongole.", got)
    got = utterance(28, ["I want Power Astra Solar"], "I want Power Astra Solar panels.")
    check("a keyterm the partial heard too: the final", got == "I want Power Astra Solar panels.", got)
    swapped = exotel_app.keyterm_swaps("మా ఇల్లు Power Astra Solar ఉంది.", call._keyterms,
                                       "మా ఇల్లు ఒక పెద్ద పాత పెంకుటిల్లు ఇంకా ఏమో తెలియదు")
    check("far more words there than the keyterm's (not lined up): no swap", swapped[1] == [], swapped)
    os.environ["KEYTERM_SWAPS"] = "off"
    try:
        no_swaps = agent_call(FakeLLM())
    finally:
        del os.environ["KEYTERM_SWAPS"]
    no_swaps.mode, no_swaps._keyterms = "transcribe", call._keyterms
    no_swaps.on_stt_event(SimpleNamespace(kind="partial", text="మా ఇల్లు కాంక్ర", utterance_idx=1, language=None))
    no_swaps.on_stt_event(SimpleNamespace(kind="final", text="మా ఇల్లు Power Astra Solar ఉంది.", utterance_idx=1,
                                          language="te-IN"))
    check("KEYTERM_SWAPS=off: the final as before", no_swaps.finals[-1][1] == "మా ఇల్లు Power Astra Solar ఉంది.",
          no_swaps.finals[-1][1])

    os.environ["STT_FINALS"] = "off"
    try:
        old_rule = agent_call(FakeLLM())
    finally:
        del os.environ["STT_FINALS"]
    old_rule.mode, old_rule._keyterms = "transcribe", call._keyterms
    for text in ["லைக் அரௌண்ட் ஒரு டூ தௌசண்ட் இருக்கும்"]:
        old_rule.on_stt_event(SimpleNamespace(kind="partial", text=text, utterance_idx=1, language=None))
    old_rule.on_stt_event(SimpleNamespace(kind="final", text=final, utterance_idx=1, language="ta-IN"))
    check("STT_FINALS=off: any partial with more words wins, as before",
          old_rule.finals[-1][1] == "லைக் அரௌண்ட் ஒரு டூ தௌசண்ட் இருக்கும்", old_rule.finals[-1][1])


async def cut_off_question() -> None:
    print("\nthe caller cuts off the agent's question: it is asked again in full next turn (9 Dec 'What is your name?')")
    call, wire, caller, llm = await greeted("Got it, for a home. What is your name, please?", "Sure.",
                                            "Okay.")
    ask(call, "Home.")
    await into_reply(call, "reply-1", 1.6)  # "Got it, for a home." is 19 characters: ~1.3 s
    await caller.say(1.0, "Can you speak in Telugu?")
    await until(lambda: len(llm.requests) == 2, timeout=10)
    note = "\n".join(m["content"] for m in llm.requests[1]["messages"] if m["role"] == "system")
    check("the model is told the question they did not hear, and to ask it again in full",
          'cut you off before they heard your question: "What is your name, please?"' in note
          and "ask that question again in full" in note, note[-500:])
    check("  and not to say the rest 'only if it still matters'", "only if it still matters" not in note)
    await until(lambda: call.state == "listening", timeout=10)
    ask(call, "Hmm.")
    await until(lambda: len(llm.requests) == 3, timeout=10)
    note = "\n".join(m["content"] for m in llm.requests[2]["messages"] if m["role"] == "system")
    check("  once: not on the request after", "cut you off" not in note, note[-300:])
    await hang_up(call, caller)


class HangingUpWire(call_fakes.FakeWire):
    """A Vobiz line the caller hangs up: every send after that fails, as Starlette's does."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error, self.gone = error, False

    async def send_text(self, raw: str) -> None:
        if self.gone:
            raise self.error
        await super().send_text(raw)


async def hang_up_mid_reply() -> None:
    print("\nthe caller hangs up while a reply plays: no ERROR (9 Dec: two ERRORs and a traceback a call)")
    for label, error, noticed in (
            ("the socket's close seen first, then the send fails", RuntimeError(
                'Cannot call "send" once a close message has been sent.'), True),
            ("the send fails first", exotel_app.WebSocketDisconnect(1000), False)):
        llm = FakeLLM(REPLY)
        wire = HangingUpWire(error)
        call, wire = phone_call(llm, wire=wire, tts=FakeTTS(chars_per_s=PACE))
        caller = Line(call, wire)
        call.play("prompt", tone(1.0))
        await until(lambda: call.state == "listening")
        ask(call, "What does Trana do?")
        await into_reply(call, "reply-1", 0.5)
        wire.gone = True
        call.line_closed = noticed
        await until(lambda: call._sending is None, timeout=10)
        await asyncio.sleep(0.1)
        lines = LOG.lines[-15:]
        check(f"{label}: no ERROR, nothing in the call's errors",
              not call.errors and not any("ERROR" in line for line in lines), (call.errors, lines))
        check("  the log says the line closed mid-reply",
              any("the line closed while 'reply-1' was going out" in line for line in lines), lines)
        await caller.stop()
        await end_call(call)


async def main() -> None:
    rules()
    long_speech_rule()
    go_ahead_rule()
    noisy_line_rules()
    for scenario in (talk_over, talk_over_after_a_sentence, blip, echo_noise, acknowledgements, stop_words, over_the_greeting,
                     echo_and_language, loud_own_words, heard_nothing, goodbye, exotel,
                     long_speech_over_a_reply_being_made, hello_over_a_reply_being_made, fuller_final,
                     cut_off_question, hang_up_mid_reply):
        await scenario()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
