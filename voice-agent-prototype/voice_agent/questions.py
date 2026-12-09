"""The questions the agent asks in a call: not the same one again and again, and not one lost.

On a test call on 9 Dec 2026 the agent asked "Is this for a home, a shop, or a factory?" five
times in a row: the caller said "Hmm", "Hmm", "Okay", and the model took each acknowledgement
as no answer and asked again, word for word. The same call never got the caller's name: "What
is your name?" was cut off by the caller twice, and the model was told only to "say the rest
if it still matters", so it moved on. The rules, decided on 9 Dec:

  * After a caller's turn that is only an acknowledgement ("hmm", "okay", "haan"), the agent
    does not ask its last question again word for word: it rewords it, or moves on.
  * The agent never asks the same thing more than MAX_ASKS times (counting only the times the
    caller heard the whole question).
  * A question the caller cut off before hearing all of it is asked again, in full, on the
    next turn, unless that would be a (MAX_ASKS + 1)th time.

The model is told all of this on the request (notes()), and a reply that breaks the first two
rules anyway is caught before it is spoken (Guard): it is asked for once more with the reason,
and if it still breaks them, the offending question is dropped from it.

"The same thing" is judged on content words (same_question): two questions are the same when
most of their words, apart from the ones every question has ("what", "is", "your", "could you
tell me"), are shared. "What is your name?" and "May I know your name?" are the same; "Did I get
your name right, Ravi?" (the read-back) is not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from voice_agent.barge_in import words

MAX_ASKS = 2  # the most times the caller hears the same question in one call
SAME_SHARE = 0.6  # of the two questions' content words together (Jaccard), shared: the same question

# Words that every question has, in English: left out when comparing two questions. Indian-
# language questions are compared on all their words (their question words are few and short,
# and the content words dominate).
_FILLER = frozenset("""
    a an the is are am was were be do does did can could would will shall should may might must
    i me my we our you your yours it its this that these those there here what which who whom
    whose when where why how please kindly tell know let share give say just also now okay ok
    so and or of for to in on at by with from about any some sir madam ji
""".split())

_SENTENCE = re.compile(r"[^.!?।…]*[.!?।…]+|[^.!?।…]+$")


def sentences(text: str) -> list[str]:
    """`text` split after each sentence end, each piece stripped; empty pieces dropped."""
    return [s.strip() for s in _SENTENCE.findall(text or "") if s.strip()]


def questions_in(text: str) -> list[str]:
    """The sentences of `text` that are questions (end with "?")."""
    return [s for s in sentences(text) if s.rstrip().endswith("?")]


def last_question(text: str) -> str:
    """The last question in `text`, or ''."""
    found = questions_in(text)
    return found[-1] if found else ""


def content_words(text: str) -> set[str]:
    return {w for w in words(text) if w not in _FILLER}


def same_question(a: str, b: str) -> bool:
    """`a` and `b` ask the same thing (see the module's note)."""
    x, y = content_words(a), content_words(b)
    if not x or not y:
        return words(a) == words(b) and bool(words(a))
    return len(x & y) / len(x | y) >= SAME_SHARE


def word_for_word(a: str, b: str) -> bool:
    """`a` and `b` are the same words, punctuation and case aside."""
    return bool(words(a)) and words(a) == words(b)


@dataclass
class Guard:
    """What a reply to this turn must not ask: `repeat` is the last question, which must not
    come back word for word (the caller only acknowledged it); `exhausted` are questions the
    caller has already heard MAX_ASKS times."""
    repeat: str = ""
    exhausted: list[str] = field(default_factory=list)

    def broken(self, text: str) -> list[str]:
        """The questions in `text` this guard forbids, each with why."""
        found = []
        for q in questions_in(text):
            if self.repeat and word_for_word(q, self.repeat):
                found.append((q, "the same words as the last question, after only an acknowledgement"))
            elif any(same_question(q, old) for old in self.exhausted):
                found.append((q, f"asked {MAX_ASKS} times already"))
        return found

    def strip(self, text: str) -> str:
        """`text` without the questions this guard forbids."""
        bad = {q for q, _ in self.broken(text)}
        return " ".join(s for s in sentences(text) if s not in bad)

    def retry_note(self, text: str) -> str:
        bad = self.broken(text)
        listed = "; ".join(f'"{q}" ({why})' for q, why in bad)
        return (f"Your reply asked {listed}. Do not ask that. Say your reply again without that question: "
                "ask it in clearly different, simpler words, or move on to the next thing you need to know, "
                "or ask if they have any other question.")

    def __bool__(self) -> bool:
        return bool(self.repeat or self.exhausted)


class AskedQuestions:
    """The questions the caller heard in one call, and the one they cut off."""

    def __init__(self) -> None:
        self.heard: list[str] = []  # each question the caller heard in full, in order
        self.cut: str = ""  # the question of a reply the caller cut off before hearing it all

    def times(self, question: str) -> int:
        return sum(same_question(question, q) for q in self.heard)

    def exhausted(self) -> list[str]:
        """One wording of each question the caller has heard MAX_ASKS times or more."""
        out: list[str] = []
        for q in self.heard:
            if self.times(q) >= MAX_ASKS and not any(same_question(q, o) for o in out):
                out.append(q)
        return out

    def finished(self, said: str, heard: str | None) -> None:
        """A reply is over. `said`: all of it; `heard`: the part the caller heard, or None if
        they heard all of it. Its question counts as asked only if they heard all of it."""
        question = last_question(said)
        self.cut = ""
        if not question:
            return
        if heard is None or question in heard:
            self.heard.append(question)
        elif self.times(question) < MAX_ASKS:
            self.cut = question

    def notes(self, acknowledged: bool) -> list[str]:
        """What the model is told on the next request. `acknowledged`: the caller's words are
        only an acknowledgement. Takes the cut-off question: it is asked for once."""
        out = []
        cut, self.cut = self.cut, ""
        if cut:
            out.append(f'The caller cut you off before they heard your question: "{cut}". Answer what they '
                       "say now, then ask that question again in full, unless what they say now answers it.")
        last = self.heard[-1] if self.heard else ""
        if acknowledged and last and not cut:
            out.append(f'The caller only acknowledged (like "hmm" or "okay"); that does not answer your question '
                       f'"{last}". Do not ask it again in the same words: ask it in different, simpler words, '
                       "or move on to the next thing you need to know.")
        for q in self.exhausted():
            out.append(f'You have asked "{q}" {MAX_ASKS} times already. Do not ask it again, in any words: '
                       "move on to something else.")
        return out

    def guard(self, acknowledged: bool) -> Guard:
        """What the reply to this turn must not ask."""
        last = self.heard[-1] if self.heard else ""
        return Guard(repeat=last if acknowledged else "", exhausted=self.exhausted())
