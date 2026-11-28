"""Standalone check for what voice_agent/tts_sarvam.py sends to Bulbul. No network needed.

    python test_tts_sarvam.py
"""

import asyncio
import json
import sys

from voice_agent.tts_sarvam import SarvamTTS

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


class FakeSocket:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.flushed = False

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        if msg["type"] == "text":
            self.texts.append(msg["data"]["text"])
        elif msg["type"] == "flush":
            self.flushed = True


def sent(chunks: list[str]) -> tuple[list[str], bool, bool]:
    async def stream():
        for chunk in chunks:
            yield chunk

    ws = FakeSocket()
    any_sent = asyncio.run(SarvamTTS._send_text(ws, stream()))
    return ws.texts, any_sent, ws.flushed


def words(text: str) -> list[str]:
    return text.split()


def main() -> None:
    print("a closing quote after the last full stop is not sent (Bulbul answers it with a 400)")
    joke = "ఒక పుస్తకాన్ని చూసి: “నేను పేజీలు తిప్పుతుంటే, పాఠకుడు నన్ను మళ్లీ చదవడు!”"
    texts, _, _ = sent([w + " " for w in joke.split()])
    check("the 20 Sep joke ends at '!'", "".join(texts).rstrip().endswith("చదవడు!"), texts)
    texts, _, _ = sent(["என் Wi‑Fi “சொல்லும்”: “நீயும் நானும் இணைதோ?”"])
    check("the 20 Sep Tamil joke ends at '?'", texts == ["என் Wi‑Fi “சொல்லும்”: “நீயும் நானும் இணைதோ?"], texts)
    texts, _, _ = sent(["Okay. ”"])
    check("also with a space before the quote", texts == ["Okay."], texts)
    texts, _, _ = sent(["సరే, బాగుంది!😊"])
    check("an emoji after the last '!' goes too", texts == ["సరే, బాగుంది!"], texts)

    print("\nquotes mid-text and ordinary text are untouched")
    for text in ["మీ మొదటి ప్రశ్న “మాట్లాడగలుగుతామండి?” అని అడిగారు.", "He said “yes”.", "Call me at 6.30 today.",
                 "नमस्ते! मैं आपकी कैसे मदद कर सकता हूँ?"]:
        texts, _, _ = sent([text])
        check(text[:40], texts == [text], texts)

    print("\nnothing speakable: nothing sent, no flush")
    texts, any_sent, flushed = sent(["” "])
    check("a lone quote", not texts and not any_sent and not flushed, texts)
    texts, any_sent, flushed = sent([])
    check("no text at all", not texts and not any_sent and not flushed, texts)
    texts, any_sent, flushed = sent(["Okay. ", "”"])
    check("a reply whose tail is a lone quote still flushes once", texts == ["Okay."] and any_sent and flushed,
          texts)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
