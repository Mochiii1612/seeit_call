"""Checks for the ops history: saving, searching, export and surviving a restart. No network.

    python test_ops_store.py
"""

import json
import sys
import tempfile
import time
from pathlib import Path

from voice_agent.facts import unsourced_claim
from voice_agent.ops import OpsBus
from voice_agent.ops_store import OpsStore

failures = 0
DAY = 86400


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def call(call_id: str, *, started: float, language: str, transcript: str, reply: str,
         guards: list[str], used: list[str] = ()) -> dict:
    return {"id": call_id, "source": "phone (agent)", "caller": "+919000000000", "callee": "+919000000001",
            "started": started, "ended": started + 40, "summary": "call ended",
            "turns": [{"n": 1, "at": started + 5, "transcript": transcript, "stt_language": f"{language}-IN",
                       "language": language, "reply": reply, "raw": reply,
                       "facts": [{"id": "f1", "topic": "opening hours", "text": "Ten to seven.",
                                  "score": 2, "matched": ["hours"]}],
                       "used": list(used), "guards": guards,
                       "timings": {"stt_ms": 200, "llm_first_ms": 500, "tts_first_ms": 210},
                       "no_llm": False}]}


def main() -> None:
    now = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "calls.db"
        store = OpsStore(path)

        print("saving and reading back")
        store.save_call(call("c1", started=now - 2 * DAY, language="te", transcript="ధర ఎంత?",
                             reply="అరవై రెండు లక్షలు.", guards=[], used=["f1"]))
        store.save_call(call("c2", started=now - 10, language="en", transcript="How far is Jaipur?",
                             reply="About five hundred kilometres.", guards=["unsourced claim"]))
        store.save_call(call("c3", started=now - 40 * DAY, language="ta", transcript="நேரம் என்ன?",
                             reply="பத்து முதல் ஏழு வரை.", guards=[], used=["f1"]))
        got = store.get("c1")
        check("the whole record comes back", got and got["turns"][0]["transcript"] == "ధర ఎంత?", got)
        check("facts and timings keep their shape",
              got["turns"][0]["facts"][0]["topic"] == "opening hours"
              and got["turns"][0]["timings"]["llm_first_ms"] == 500)
        check("an update replaces, it does not duplicate",
              (store.save_call(call("c1", started=now - 2 * DAY, language="te", transcript="ధర ఎంత?",
                                    reply="అరవై రెండు లక్షలు, పార్కింగ్‌తో.", guards=[], used=["f1"])) or True)
              and len(store.get("c1")["turns"]) == 1
              and "పార్కింగ్" in store.get("c1")["turns"][0]["reply"])

        print("\nsearching")
        check("newest first", [c["id"] for c in store.search()] == ["c2", "c1", "c3"])
        check("by language", [c["id"] for c in store.search(language="te")] == ["c1"])
        check("by the unsourced-claim flag", [c["id"] for c in store.search(risk=True)] == ["c2"])
        store.save_call(call("c5", started=now - 5, language="te", transcript="ధర ఎంత?",
                             reply="The price is sixty two lakh.",
                             guards=["language drift: answered in en, not te"]))
        check("by any guard, e.g. language drift",
              [c["id"] for c in store.search(guard="language drift")] == ["c5"])
        check("a guard that fired nowhere finds nothing", store.search(guard="sanitizer") == [])
        check("by date range", [c["id"] for c in store.search(since=now - 3 * DAY)] == ["c5", "c2", "c1"])
        check("by what was said, in any script",
              [c["id"] for c in store.search(text="நேரம்")] == ["c3"])
        check("by what the agent replied", [c["id"] for c in store.search(text="kilometres")] == ["c2"])
        check("filters combine", [c["id"] for c in store.search(language="en", risk=True)] == ["c2"])
        check("a summary carries the counts", store.search(language="en")[0]["turns"] == 1)
        check("languages seen, for the filter", store.languages() == ["en", "ta", "te"])

        print("\nexport")
        record = store.get("c2")
        text = json.dumps(record, ensure_ascii=False)
        check("the export holds transcript, facts, guards and timings",
              all(k in text for k in ("How far is Jaipur", "opening hours", "unsourced claim", "llm_first_ms")))

        print("\nsurviving a restart")
        reopened = OpsStore(path)
        check("the calls are still there", len(reopened.search()) == 4, reopened.search())
        bus = OpsBus(max_calls=20)
        bus.persist_to(reopened)
        check("and the dashboard shows them again",
              {c["id"] for c in bus.snapshot()} == {"c1", "c2", "c3", "c5"})
        check("a live call is written through the bus",
              (bus.call_started("c4", source="mic") or True)
              and (bus.turn_started("c4", 1, transcript="hello") or True)
              and reopened.get("c4")["turns"][0]["transcript"] == "hello")

        print("\nkeeping records only as long as the policy says")
        check("older calls are pruned", reopened.prune(days=30) == 1 and reopened.get("c3") is None)
        check("recent ones stay", reopened.get("c2") is not None)

    print("\nthe flag the history is searched by")
    check("a reply in another script is not accused of inventing things",
          unsourced_claim("డిల్లీ నుంచి జైపూర్ 280 కిలోమీటర్లు.", [], undecidable=True) is False)
    for reply, used, want in [("About five hundred kilometres.", [], True),
                              ("About five hundred kilometres.", ["f6"], False),
                              ("I don't have that information.", [], False),
                              ("నా దగ్గర ఆ సమాచారం లేదు.", [], False),
                              ("Sure, happy to help.", [], False),
                              ("The office is open ten to seven.", [], True)]:
        got = unsourced_claim(reply, used)
        check(f"{reply[:44]!r} with {'a fact' if used else 'no fact'} -> {got}", got == want)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
