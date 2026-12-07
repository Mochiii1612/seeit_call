"""How well an employee's fact store finds the right passage for its test questions. Offline:
no model is called, nothing is paid for.

    python eval_employee.py example             # EMPLOYEES_DIR/example/questions.json
    python eval_employee.py example --baseline  # the same store as the agent searched it before
                                                # (no glossary, no weighting, nothing pinned)

Each question with a "find" list passes if a passage the model is given for it contains one
of those strings. "strict" counts only the passages retrieval picked (TOP_K of them), which is
the score that measures retrieval; "with pinned" also counts the facts given on every turn.
Questions the documents cannot answer ("find": []) have no right passage: whether the agent
then says it doesn't know is a live test, and the passages they would get are listed.
"""

from __future__ import annotations

import argparse
import json
import sys

from voice_agent.conversation import estimate_tokens
from voice_agent.employee import employee_store, employees_dir, load_employee
from voice_agent.config import Settings
from voice_agent.facts import TOP_K
from voice_agent.templates import load as load_template

TARGET = 0.9


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("employee")
    parser.add_argument("--baseline", action="store_true", help="search as before: no glossary, weighting or pins")
    parser.add_argument("--quiet", action="store_true", help="only the scores")
    args = parser.parse_args()

    store = employee_store(args.employee)
    if args.baseline:
        store.glossary = None
        store.weights = lambda: {}
        for fact in store.facts:
            fact.pinned = False
    questions = json.loads((employees_dir() / args.employee / "questions.json").read_text(encoding="utf-8"))["questions"]

    scored = strict = loose = 0
    by_kind: dict[str, list[int]] = {}
    for q in questions:
        given = store.given(q["q"])
        picked = [h for h in given if not h.fact.pinned]
        want = [w.lower() for w in q.get("find", [])]
        found_at = next((n for n, h in enumerate(picked, 1) if any(w in h.fact.text.lower() for w in want)), None)
        in_pinned = any(any(w in h.fact.text.lower() for w in want) for h in given if h.fact.pinned)
        if want:
            scored += 1
            strict += found_at is not None
            loose += found_at is not None or in_pinned
            tally = by_kind.setdefault(q["kind"], [0, 0])
            tally[0] += found_at is not None
            tally[1] += 1
            verdict = f"ok   #{found_at}" if found_at else ("pin  " if in_pinned else "MISS ")
        else:
            verdict = "n/a  "
        if not args.quiet:
            top = "; ".join(f"{h.fact.topic[:34]} ({h.score:.1f})" for h in picked[:3]) or "nothing matched"
            print(f"{verdict} {q['id']:4} {q['lang']}  {q['q'][:58]:58}  -> {top}")
    print(f"\nretrieval, strict (the right passage among the {TOP_K} picked): {strict}/{scored} = {strict / scored:.0%}")
    print(f"with the pinned facts counted too: {loose}/{scored} = {loose / scored:.0%}")
    print("by kind: " + ", ".join(f"{k} {a}/{b}" for k, (a, b) in by_kind.items()))
    print(f"{sum(1 for q in questions if not q.get('find'))} question(s) have no answer in the documents (live test only)")
    if not args.baseline:
        employee = load_employee(Settings(sarvam_api_key="-", groq_api_key="-", cartesia_api_key="-",
                                          tts_backend="sarvam"), args.employee)
        sizes = [estimate_tokens(store.prompt(store.given(q["q"]))) for q in questions]
        print(f"request size (estimate): system prompt ~{estimate_tokens(employee.system_prompt)} tokens, "
              f"facts per turn ~{min(sizes)}-{max(sizes)} (median {sorted(sizes)[len(sizes) // 2]})")
    return 0 if strict / scored >= TARGET else 1


if __name__ == "__main__":
    sys.exit(main())
