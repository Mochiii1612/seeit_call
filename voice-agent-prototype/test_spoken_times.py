"""Times are said in English words in every language (voice_agent/spoken_times.py, SPOKEN_TIMES):
on 13 Dec 2026 a Telugu reply's "10:00 am లేదా 10:30 am" was read "పది am", "పది ముప్పై am".

The rewrite on its own, then one whole turn of a call with call_fakes (no network, no API
key): what reaches the voice, with SPOKEN_TIMES on and off.

    python test_spoken_times.py
"""

import asyncio
import os

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from call_fakes import FakeLLM, agent_call, caller_says
from voice_agent.spoken_times import english_times

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {detail!r}" if detail != "" and not ok else ""))


# (what the model wrote, what the voice is given)
CASES = [
    # the 13 Dec Telugu call, and the 10 Dec ones
    ("Free site survey కోసం రేపు 10:00 am లేదా 10:30 am లో ఏది మీకు సరైనది?",
     "Free site survey కోసం రేపు ten AM లేదా ten thirty AM లో ఏది మీకు సరైనది?"),
    ("ఓకే అండి, రేపు 10:00 am కు book చేశాను.", "ఓకే అండి, రేపు ten AM కు book చేశాను."),
    ("ఓకే అండి. Ravikiran గారు, రేపు 6 PM call. కరెక్టేనా?", "ఓకే అండి. Ravikiran గారు, రేపు six PM call. కరెక్టేనా?"),
    ("நாளைக்கு 6 PM-க்கு எங்க team call பண்ணுவாங்க.", "நாளைக்கு six PM-க்கு எங்க team call பண்ணுவாங்க."),
    ("Our team will call you back at 6 p. m. to schedule the survey.",
     "Our team will call you back at six PM to schedule the survey."),
    # forms and minutes
    ("at 6 p.m.", "at six PM."),
    # 18 Dec: the full stop after "PM." stays, or the read-back and its check are one sentence
    ("Ravi, Nellore, a call at 6 PM. Did I get that right?", "Ravi, Nellore, a call at six PM. Did I get that right?"),
    ("రేపు 6 PM. మీ bill ఎంత?", "రేపు six PM. మీ bill ఎంత?"),
    ("at 6 p.m. tomorrow", "at six PM tomorrow"),
    ("at 6:00pm", "at six PM"),
    ("12:45 pm", "twelve forty-five PM"),
    ("9.15am", "nine fifteen AM"),
    ("11:05 AM", "eleven oh five AM"),
    ("07:30 am", "seven thirty AM"),
    ("10-11 am", "ten to eleven AM"),
    ("10:30 to 11:30 am", "ten thirty to eleven thirty AM"),
    ("Mon–Sat, 10:00 am–6:00 pm, 30-minute slots", "Mon–Sat, ten AM–six PM, 30-minute slots"),
    # left alone
    ("PM Surya Ghar subsidy", "PM Surya Ghar subsidy"),
    ("ఒక 3 PM Surya Ghar application", "ఒక 3 PM Surya Ghar application"),
    ("up to ₹78,000 for systems of 3 kW or more.", "up to ₹78,000 for systems of 3 kW or more."),
    ("రేపు 10:00 కి", "రేపు 10:00 కి"),
    ("I am here, and I am an AI assistant.", "I am here, and I am an AI assistant."),
    ("on 12/10 am", "on 12/10 am"),
    ("13 pm", "13 pm"),
    ("Call 98480 12345 am", "Call 98480 12345 am"),
]


def rewrites() -> None:
    print("am and pm times, in English words")
    for written, said in CASES:
        check(f"{written!r}", english_times(written) == said, english_times(written))


async def a_call(setting: str | None) -> str:
    if setting is None:
        os.environ.pop("SPOKEN_TIMES", None)
    else:
        os.environ["SPOKEN_TIMES"] = setting
    llm = FakeLLM("Free site survey కోసం రేపు 10:00 am లేదా 10:30 am లో ఏది మీకు సరైనది?")
    call = agent_call(llm)
    await caller_says(call, "నాకు survey కావాలి", "te-IN")
    return call.tts.texts()[-1]


def on_a_call() -> None:
    print("\non a call")
    said = asyncio.run(a_call(None))
    check("on by default: the voice is given the times in English words",
          said == "Free site survey కోసం రేపు ten AM లేదా ten thirty AM లో ఏది మీకు సరైనది?", said)
    said = asyncio.run(a_call("off"))
    check("SPOKEN_TIMES=off: as the model wrote it", said == "Free site survey కోసం రేపు 10:00 am లేదా 10:30 am లో ఏది "
          "మీకు సరైనది?", said)
    os.environ.pop("SPOKEN_TIMES", None)


if __name__ == "__main__":
    rewrites()
    on_a_call()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)
