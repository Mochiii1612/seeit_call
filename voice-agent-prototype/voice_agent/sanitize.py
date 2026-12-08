"""Cleans the LLM reply on its way to TTS.

Five guarantees, all enforced in code rather than asked for in the prompt:

1. No markdown reaches the TTS. The prompt already forbids it and the model emits
   it anyway -- bullet dashes, bold asterisks, headers -- and TTS reads those aloud
   as literal characters.
2. Nothing half-formed is ever spoken. When generation stops because it hit the
   token cap, the trailing partial sentence is dropped instead of voiced.
3. The model's internal reasoning is never spoken. gpt-oss sometimes writes a note to
   itself into the reply (see _REASONING below); it is cut out before release. Nor is a
   sentence the reply has already said: gpt-oss sometimes says its answer twice, glued
   ("I'm not able to do that yet.I'm not able to do that yet."), and the caller heard both.
   Two sentences written with no space between ("yet.I don't") get one, and the caller's
   language wins for the fixed lines: given `replacements`, a sentence that is exactly one of
   them ("I don't have that information." on a Telugu call) is swapped.
4. Optionally, the reply stops at the end of a sentence once it has `max_sentences`
   sentences or `soft_max_chars` characters. On the phone the model ignored "one or two
   short sentences" (replies of 12-20 s on a real call on 20 Sep), and those replies were
   mostly two very long sentences, so a sentence count alone barely helped. A sentence
   is never cut in half. One short closing sentence after the limit is still spoken (up to
   `tail_chars`), but not a second question: the 7 Dec solar replay lost the closing
   question in 8 of 36 replies ("Would you like a free site survey?", "Is that correct?"),
   and with it the caller's cue to answer, and the rerun lost the closing clause the prompt
   requires ("our team confirms it at the survey") and the goodbye. With `end_at_question`
   the reply also ends after its first question, and the closing sentence is allowed only
   if no question came before it: in the 7 Dec solar rerun the model asked two or three
   questions in one turn ("…ఏ area లో ఉంటారు? మీకు కాల్ చేయడానికి ఏ సమయం బెటర్ ఉంటుంది?"),
   though the prompt says one. An employee's exact lines (`exact_lines`, the words its prompt
   says to use word for word, in any of its languages) always pass the limit as closing
   sentences: on the 8 Dec Qwen rerun a Telugu subsidy reply gave the figures, then the
   condition as a sentence of its own, and the limit cut the survey line the prompt requires.
5. Asides in brackets are not spoken. The model writes them for a reader ("(ఉదాహరణ: 3 pm
   tomorrow)", "(tiles, concrete, metal etc)" on the 7 Dec solar rerun, and "(Waiting for
   your reply)" between sentences) and TTS reads them out. Text after an open "(" is held
   until it closes, then the aside is cut, before anything else looks at the reply: a
   sentence glued to an aside ("అనుకుంటున్నారు?(Waiting for your reply)") is then still
   recognised as a repeat.

All five have to work on a *stream*: the pipeline forwards text to the TTS word by word
so audio can start before the reply is finished. Waiting for the whole reply would
cost roughly a second of the latency the streaming design exists to save.
"""

import re
import unicodedata

# Sentence ends. Includes the Devanagari danda; Telugu and Hindi both also use ".".
SENTENCE_END = ".!?…।॥"

# Markdown that must never reach the speaker.
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_FENCE = re.compile(r"```[^\n]*")
_RULE = re.compile(r"^[ \t]*(?:[-*_][ \t]*){3,}$", re.M)
_LINE_PREFIX = re.compile(
    r"^[ \t]*(?:[-*+•‣▪](?:\s+|$)|#{1,6}(?:\s+|$)|>(?:\s+|$)|\d{1,3}[.)](?:\s+|$))", re.M
)
_EMPHASIS = re.compile(r"[*_`~]+")
_SPACES = re.compile(r"[ \t]{2,}")


def strip_markdown(text: str, line_start: bool = True) -> str:
    """Remove markdown syntax, turning list items into ordinary spoken sentences.

    `line_start` says whether `text` begins a line of the reply. A streamed piece that
    continues a line ("9. It is near…" after "The clinic opens at ") has no list marker.
    """
    if not line_start:
        return strip_markdown("x" + text)[1:].strip()
    ends_line = text.rstrip(" \t").endswith("\n")
    text = _IMAGE.sub(r"\1", text)
    text = _LINK.sub(r"\1", text)
    text = _FENCE.sub(" ", text)
    text = _RULE.sub(" ", text)
    text = _LINE_PREFIX.sub("", text)
    text = _EMPHASIS.sub("", text)

    # A list read aloud needs sentence breaks, or the items run together.
    out = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if out and out[-1][-1] not in SENTENCE_END + ",;:":
            out[-1] += "."
        out.append(line)
    if ends_line and out and out[-1][-1] not in SENTENCE_END + ",;:":
        out[-1] += "."  # the next list item arrives in a later chunk
    text = " ".join(out)
    return _SPACES.sub(" ", text).strip()


def _is_enumerator(text: str, dot: int, line_start: bool = True) -> bool:
    """True if the "." at `dot` closes a list number ("1.", "12.") at a line start."""
    i = dot - 1
    while i >= 0 and text[i].isdigit():
        i -= 1
    if i == dot - 1:  # no digits before the dot
        return False
    while i >= 0 and text[i] in " \t":
        i -= 1
    return line_start if i < 0 else text[i] == "\n"


def last_sentence_end(text: str, line_start: bool = True) -> int:
    """Index just past the final sentence terminator, or 0 if there isn't one.

    A line break counts as a boundary, since list items often have no full stop.
    A "." only ends a sentence when whitespace or the end of the text follows it,
    which rules out decimals like "6.30". List numbering ("1.", "2.") is excluded
    too, or a numbered list would be released to TTS one bare marker at a time.
    `line_start` is as for strip_markdown.
    """
    for i in range(len(text) - 1, -1, -1):
        if text[i] == "\n":
            return i + 1
        if text[i] not in SENTENCE_END:
            continue
        if i + 1 < len(text) and not text[i + 1].isspace():
            continue
        if text[i] == "." and _is_enumerator(text, i, line_start):
            continue
        return i + 1
    return 0


# A finished sentence: a terminator, any closing quotes or brackets, then a space or the end.
_FINISHED = re.compile(r"[.!?…।॥][\"'”’)\]»]*(?=\s|$)|\n")


def whole_sentences(text: str, line_start: bool = True) -> str:
    """`text` up to the end of its last finished sentence; the unfinished words after it are
    dropped, and '' is left if no sentence finished. A closing quote after the terminator
    ('…చదవడు!”') still ends a sentence. Line breaks count as ends, list numbers ("1.") and
    decimals ("6.30") do not, as in last_sentence_end. `line_start` is as for strip_markdown.

    On a real call on 8 Dec 2026, Qwen stopped mid-sentence with finish_reason "stop", not
    "length" ("…our team will call you back to schedule it. May I have", then "Could"), and
    the caller heard both fragments."""
    body = text.rstrip()
    for end in reversed(list(_FINISHED.finditer(body))):
        if body[end.start()] == "." and _is_enumerator(body, end.start(), line_start):
            continue
        return body[:end.end()].rstrip()
    return ""


# Internal reasoning that gpt-oss sometimes writes into the reply itself. Seen on real
# calls (2 of 49 replies on 19 Sep 2026): a proper answer, then -- glued on with no space
# after the punctuation -- a note to itself, then the answer again, duplicated or rewritten:
#   "…చెప్పగలరా?User wants maybe info about "వెంకట aunty". Ask clarification.I'm not sure…"
#   "…என்னை எப்படி உதவ வேண்டும்?User wants Tamil conversation.நிச்சயமாக, தமிழில் பேசலாம்!…"
# Each pattern must start a sentence and is something the agent never says *to* a caller:
# it talks about "the user" in the third person, or gives itself instructions. That keeps
# ordinary replies ("Users can log in…", "Should I book it?", "I can answer that") clear.
# The wording keeps changing ("Need comply 15 words.", "Need better joke." on 20 Sep), so
# the glued seam itself is also a signal: see _suspicious_seam.
_REASONING = re.compile(r"""(?ix)
    (?:the\s+)?user(?:'s)?\s+(?:wants|wanted|asks|asked|is|was|says|said|seems|might|may|
        probably|likely|needs|wrote|writes|mentioned|mentions|requests|requested|speaks|spoke|
        greets|greeted|question|request|message|query|language)\b
  | the\s+assistant\b
  | ask\s+(?:for\s+)?clarification\b
  | (?:need\s+to\s+|should\s+|must\s+)?(?:respond|reply|answer)\s+in\s+(?:english|hindi|telugu|
        tamil|kannada|malayalam|bengali|marathi|gujarati|punjabi|odia|the\s+(?:user'?s|same)\s+language)\b
  | (?:so\s+)?we\s+(?:need\s+to|should|must)\s+(?:respond|reply|answer|clarify)\b
  | let'?s\s+(?:respond|reply|answer|craft|produce|output)\b
  | need\s+to\s+(?:respond|reply|answer|clarify)\b
  | (?:need|must)\s+(?:to\s+)?(?:comply|shorten|keep\s+it\s+(?:short|brief)|
        be\s+(?:short|brief|concise))\b
  | need\s+(?:a\s+)?(?:better|shorter)\s+(?:joke|answer|reply|response)\s*[.!]
  | (?:under|at\s+most|max(?:imum)?|within)\s+\d+\s+words\b
""")
# How each pattern can begin. A sentence start that is not (a prefix of) one of these is
# released at once; only these wait for enough text to decide.
_REASONING_LEADS = (
    "the user", "user", "the assistant", "ask clarification", "ask for clarification",
    "respond in", "reply in", "answer in", "need", "should", "must", "so we", "we need",
    "we should", "we must", "let's", "lets", "under", "at most", "max", "within",
)
_DECIDE_CHARS = 64  # longer than any pattern needs; past this a sentence start is ordinary
# A sentence ends at a terminator (plus any closing quotes) followed by whitespace, or by a
# letter with no space in between: the glued seam where the model's note is stitched on.
# Not before a digit ("6.30").
_CLOSERS = "\"'”’)]"
_TERMINATORS = ".!?…।॥"
_BOUNDARY = re.compile(r"(?:[.!?…।॥]+[\"'”’)\]]*(?=\s|[^\W\d_])|\n)\s*")
_GLUED_BOUNDARY = re.compile(r"[.!?…।॥]+[\"'”’)\]]*(?=[^\W\d_])")
_DECORATION = " \t\n*_#>`\"'“”‘’-"
# An English word starting right after a glued seam: how every leaked note so far began.
_NOTE_START = re.compile(r"[A-Z][a-z]")
# What a new sentence looks like when it is glued to the last one: a capitalised English word
# ("I ", "I'm", "Anything") or an Indian letter. Not ".tech" or "B.Tech".
_SENTENCE_START = re.compile(r"[A-Z](?:[a-z]|['’\s])|(?![A-Za-z])[^\W\d_]")


def _suspicious_seam(before: str) -> bool:
    """True if a glued seam after `before` looks like a note being stitched on.

    Real text glues a full stop to a letter only in abbreviations ("B.Tech", "Ph.D",
    "Dr.Reddy"), which follow a short Latin word. After Indic script, or after an
    ordinary English word ("…సమయం.Need", "…help.Need"), it is the model's note.
    """
    before = before.rstrip(_CLOSERS)
    if not before:
        return False
    if not before[-1].isascii():
        return True  # Indic letters and vowel signs
    word = re.search(r"[A-Za-z]*$", before).group()
    if not word:
        return before[-1].isdigit()
    return len(word) >= 3 and not word.isupper() and word.lower() not in _ABBREVIATIONS


def _could_be_reasoning(sentence: str) -> bool:
    words = " ".join(sentence.lstrip(_DECORATION).lower().split())
    return any(words.startswith(lead) or lead.startswith(words) for lead in _REASONING_LEADS)


class _ReasoningScreen:
    """First stage of ReplyFilter: passes the reply through, minus leaked reasoning.

    Holds each sentence start just long enough to classify it. On a leak after some of
    the answer has already passed, everything from the leak on is dropped: what follows
    is the note and then the answer restarted, and the caller has heard it once. On a
    leak at the very start, the note is skipped up to the next glued seam and the answer
    after it goes through.

    A sentence that repeats one already passed is dropped with everything after it, for the
    same reason: the model has restarted its answer. Seen on a real Vobiz call on 3 Dec, and
    in 5 of 10 replays of that turn. A sentence that so far matches the start of an earlier
    one is held until it ends; after the first sentence ReplyFilter holds whole sentences
    anyway, so this costs no audio time.
    """

    def __init__(self, replacements: dict[str, str] | None = None) -> None:
        self._replacements = {_sentence_key(k): v for k, v in (replacements or {}).items()}
        self._fixed = {*self._replacements, *map(_sentence_key, self._replacements.values())}
        self.replaced: list[str] = []  # sentences swapped for the caller's language, for the log
        self._seam = False  # the last sentence passed had no space after it
        self._raw = ""
        self._passed_any = False
        self._in_sentence = False  # the head of _raw continues a sentence already cleared
        self._mode = "normal"  # "normal", "skip" (inside a leading note) or "stopped"
        self._after_seam = False  # the head of _raw follows a suspicious glued seam
        self._recent = ""  # the last few characters passed, to judge a seam
        self._sentence = ""  # the part of the current sentence already passed
        self._said: set[str] = set()  # sentences passed so far, as _sentence_key
        self.dropped: list[str] = []
        self.repeated: list[str] = []  # a repeated sentence and what followed it, for the log

    def feed(self, text: str, final: bool = False) -> str:
        """Take more reply text; return the part that is cleared to be spoken."""
        self._raw += text
        out = []
        while self._raw:
            if self._mode in ("stopped", "repeated"):
                (self.repeated if self._mode == "repeated" else self.dropped).append(self._raw)
                self._raw = ""
            elif self._mode == "skip":
                seam = _GLUED_BOUNDARY.search(self._raw)
                if seam is None:
                    if final:
                        self.dropped.append(self._raw)
                        self._raw = ""
                    break
                self.dropped.append(self._raw[: seam.end()])
                self._raw, self._mode = self._raw[seam.end():], "normal"
            else:
                verdict = "ordinary" if self._in_sentence else self._classify(final)
                if verdict == "wait":
                    break
                if verdict == "reasoning":
                    self._mode = "stopped" if self._passed_any else "skip"
                    continue
                if verdict == "repeat":
                    self._mode = "repeated"
                    continue
                if not self._in_sentence and self._seam:
                    if _SENTENCE_START.match(self._raw):
                        self._pass(out, " ")
                    self._seam = False
                if verdict == "replace":
                    self._replace(out)
                    continue
                end = _BOUNDARY.search(self._raw)
                if end is None:
                    # The sentence is still arriving and the rest of it is cleared. A trailing
                    # "?" or "." (or '!”') is held back: only the next character shows whether
                    # a new sentence (possibly a glued-on note, "?User wants") starts after it.
                    cut = len(self._raw) if final else len(self._raw.rstrip(_TERMINATORS + _CLOSERS))
                    self._pass(out, self._raw[:cut])
                    self._sentence += self._raw[:cut]
                    self._raw, self._in_sentence = self._raw[cut:], True
                    break
                glued = not end.group().strip(_TERMINATORS + _CLOSERS)
                before = self._recent + self._raw[: end.start()]
                if key := _sentence_key(self._sentence + self._raw[: end.start()]):
                    self._said.add(key)
                self._sentence = ""
                self._pass(out, self._raw[: end.end()])
                self._raw, self._in_sentence = self._raw[end.end():], False
                self._saw_boundary(end, before, glued, key)
        return "".join(out)

    def _saw_boundary(self, end: re.Match, before: str, glued: bool, sentence: str) -> None:
        self._after_seam = glued and _suspicious_seam(before)
        # Whether a glued letter next is a new sentence that needs a space. After "?", "!" or a
        # danda it is. After "." it is when the sentence is one of the fixed lines, or the word
        # before is no abbreviation or Indic initial ("ఎన్.టి.ఆర్"); a short Indic word cannot be
        # told from an initial, so it stays as written.
        word = re.split(r"[\s.]+", before)[-1]  # the piece right before this full stop
        self._seam = glued and (end.group()[0] != "." or sentence in self._fixed or (
            self._after_seam and not _ends_abbreviation(word + ".", len(word))))

    def _replace(self, out: list[str]) -> None:
        """Pass the caller's-language line in place of the whole sentence at the head of _raw."""
        end = _BOUNDARY.search(self._raw)
        sentence = self._raw[: end.start()] if end else self._raw
        key = _sentence_key(sentence)
        self.replaced.append(sentence.strip() + (end.group().strip() if end else ""))
        line = self._replacements[key]
        self._said |= {key, _sentence_key(line)}
        if end is None:
            self._pass(out, line)
            self._raw = ""
            return
        glued = not end.group().strip(_TERMINATORS + _CLOSERS)
        before = self._recent + self._raw[: end.start()]
        self._pass(out, line + ("" if glued else " "))
        self._raw = self._raw[end.end():]
        self._saw_boundary(end, before, glued, key)
        self._seam = glued  # the line ends in its own full stop, so a glued sentence needs a space

    def _pass(self, out: list[str], text: str) -> None:
        out.append(text)
        self._passed_any |= bool(text.strip())
        self._recent = (self._recent + text)[-16:]

    def _classify(self, final: bool) -> str:
        if self._after_seam:
            if _NOTE_START.match(self._raw):
                return "reasoning"
            if len(self._raw) < 2 and not final:
                return "wait"
            self._after_seam = False
        if self._seam and len(self._raw) < 2 and not final:
            return "wait"  # one letter does not show yet whether to add a space
        sentence = self._raw.lstrip(_DECORATION)
        if _REASONING.match(sentence):
            return "reasoning"
        if not sentence or _could_be_reasoning(sentence):
            if not final and len(sentence) < _DECIDE_CHARS and _BOUNDARY.search(self._raw) is None:
                return "wait"
        verdict = self._repeat_verdict(final)
        return self._replace_verdict(final) if verdict == "ordinary" else verdict

    def _replace_verdict(self, final: bool) -> str:
        """"replace" if the sentence starting here is one to swap, "wait" while it may be."""
        if not self._replacements:
            return "ordinary"
        end = _BOUNDARY.search(self._raw)
        head = _sentence_key(self._raw[: end.start()] if end else self._raw)
        if end or final:
            if head not in self._replacements:
                return "ordinary"
            return "repeat" if _sentence_key(self._replacements[head]) in self._said else "replace"
        return "wait" if any(key.startswith(head) for key in self._replacements) else "ordinary"

    def _repeat_verdict(self, final: bool) -> str:
        """"repeat" if the sentence starting here was already said, "wait" while it may be."""
        said = [s for s in self._said if len(s.split()) >= MIN_SENTENCE_WORDS]
        if not said:
            return "ordinary"
        end = _BOUNDARY.search(self._raw)
        head = _sentence_key(self._raw[: end.start()] if end else self._raw)
        if end or final:
            return "repeat" if head in said else "ordinary"
        return "wait" if any(s.startswith(head) for s in said) else "ordinary"


def _sentence_key(text: str) -> str:
    """A sentence as compared for repeats: case, spacing, apostrophe and hyphen styles ignored."""
    text = text.translate(str.maketrans({"’": "'", "‘": "'", "‑": "-", "“": '"', "”": '"'}))
    return " ".join(text.strip(_DECORATION + _TERMINATORS + _CLOSERS).lower().split())


# A "." after one of these does not end a sentence ("N. T. Rama Rao", "Dr. Reddy", "Rs. 30").
_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "st", "vs", "etc", "no", "rs", "sr", "jr", "prof", "e.g", "i.e"}
_OUT_SENTENCE_END = re.compile(r"[.!?…।॥]+(?=\s)")
_OUT_SENTENCE_END_FINAL = re.compile(r"[.!?…।॥]+(?=\s|$)")
# A sentence shorter than this ("Sure!", "Haha.") does not count toward max_sentences.
MIN_SENTENCE_WORDS = 3
_QUESTION_END = ("?", "？")
# An aside in brackets, with the space before it: "Tell me a time (for example 3 pm)." loses it.
# Not the "(url)" of a markdown link, which strip_markdown handles: _AsideCut marks those.
_ASIDE = re.compile(r"[ \t]*\([^()]*\)")
_LINK_OPEN = "\x00"  # stands in for a link's "(" while asides are cut


def _open_aside(text: str) -> int:
    """Index of the first "(" in `text` that is not closed yet, or len(text) if there is none."""
    depth, start = 0, len(text)
    for i, c in enumerate(text):
        if c == "(":
            start = i if depth == 0 else start
            depth += 1
        elif c == ")" and depth:
            depth -= 1
    return start if depth else len(text)


def _ends_abbreviation(text: str, dot: int) -> bool:
    """True if the "." at `dot` closes an initial or a known abbreviation, not a sentence.

    Initials in Indic scripts are one syllable, written as up to two letters plus marks:
    Tamil "எம்." (M.), Telugu "ఎన్." (N.), Hindi "एम." (M.). A real call on 20 Sep was
    nearly cut at "நடிகை எம்." ("actress M."). Treating a very short word as an initial
    errs toward a longer reply, never toward stopping mid-name.
    """
    if text[dot] != ".":
        return False
    word = text[:dot].split()[-1] if text[:dot].split() else ""
    word = word.lstrip("(\"'“‘").lower()
    letters = [c for c in word if unicodedata.category(c).startswith("L")]
    if word.isascii():
        return (len(word) == 1 and word.isalpha()) or word in _ABBREVIATIONS
    return 0 < len(letters) <= 2


class _AsideCut:
    """First stage of ReplyFilter: passes the reply through, minus asides in brackets.

    Holds text from an open "(" until it closes. An aside between two words or sentences is
    replaced by a space ("survey?(Waiting for user)What" -> "survey? What"), so it neither
    glues them nor makes a seam that looks like leaked reasoning; elsewhere it just goes,
    with the space before it ("roof type (tiles, concrete) ?" -> "roof type ?"). A closed
    aside at the end of what has arrived waits for one more character to decide which.
    """

    def __init__(self) -> None:
        self._held = ""
        self._last = ""  # the last character passed on
        self.cut: list[str] = []  # the asides cut out, for the log

    def feed(self, text: str, final: bool = False) -> str:
        self._held += text
        if final:
            while (i := _open_aside(self._held)) < len(self._held):  # never closed: drop the
                self.cut.append(self._held[i:])                         # bracket, keep the words
                self._held = self._held[:i] + self._held[i + 1:]
        upto = _open_aside(self._held)
        ready, self._held = self._held[:upto], self._held[upto:]
        if not final and not self._held:
            last = None
            for last in _ASIDE.finditer(ready):
                pass
            if last and last.end() == len(ready):
                ready, self._held = ready[:last.start()], ready[last.start():]
        ready = self._drop(ready)
        self._last = (self._last + ready)[-1:]
        return ready

    def _drop(self, text: str) -> str:
        if self._last == "]" and text.startswith("("):  # the link's "]" went out already
            text = _LINK_OPEN + text[1:]
        text = text.replace("](", "]" + _LINK_OPEN)
        at_start = False

        def gone(m: re.Match) -> str:
            nonlocal at_start
            self.cut.append(m.group().strip())
            at_start |= m.start() == 0
            after = m.string[m.end():m.end() + 1]
            return " " if after.isalnum() and (m.start() > 0 or not self._last.isspace()) else ""
        while _ASIDE.search(text):  # innermost first
            text = _ASIDE.sub(gone, text)
        if at_start and self._last.isspace():
            text = text.lstrip(" \t")  # the space before the aside has already gone out
        return text.replace(_LINK_OPEN, "(")


def _normal_line(text: str) -> str:
    """`text` as exact lines are compared: no edge quotes or end punctuation, one space, no
    case, straight apostrophes."""
    text = re.sub(r"\s+", " ", text.replace("’", "'").replace("‘", "'")).casefold()
    return text.strip(" \"“”'").rstrip(".!।,;:… ").strip(" \"“”'")


def _exact_line_pattern(lines: tuple[str, ...]) -> re.Pattern | None:
    """One pattern matching any of `lines`, compared as _normal_line does; "<place>" stands
    for one to four words."""
    alternatives = [re.escape(_normal_line(line)).replace(re.escape("<place>"), r"\S+(?: \S+){0,3}")
                    for line in lines if line.strip()]
    return re.compile("|".join(f"(?:{a})" for a in alternatives)) if alternatives else None


class ReplyFilter:
    """Filters an LLM reply stream on its way to TTS.

    The first sentence is passed through word by word, so audio starts as early as it
    did without the filter. From the first completed sentence on, only whole sentences
    (or whole lines) are released. If the reply is then cut off by the token cap, the
    unfinished remainder is still held here and can be discarded instead of spoken.
    Releasing whole sentences costs nothing audible: the LLM produces a sentence in
    tens of milliseconds, while the previous one takes seconds to speak.

    This deliberately does not count tokens to decide when truncation is near. An
    earlier version did, treating one streamed delta as one token, but reasoning
    models spend part of max_tokens on reasoning that is never streamed, so deltas
    undercounted real usage by 18-60 tokens per reply and the margin was unreliable.
    The delta count remains only as a backstop for a first sentence so long that it
    alone approaches the cap.

    With `whole_sentences` (the phone), the first sentence is held until it ends too, and an
    unfinished ending is dropped whatever the reason the reply stopped (dropped_unfinished),
    not only at the token cap: on 8 Dec 2026 Qwen ended replies mid-sentence with
    finish_reason "stop" ("Could", "… May I have"). Holding the first sentence costs nothing
    on the phone: Bulbul is sent whole sentences only (tts_sarvam.FIRST_SEND_CHARS). A reply
    with no finished sentence comes out empty, for the caller to retry or replace.
    `never_say` are texts of ours the model must not repeat aloud, such as the marker the
    call's memory puts on a reply the caller cut off; they are removed wherever they appear.
    """

    def __init__(self, max_tokens: int, guard_tokens: int = 100, max_sentences: int | None = None,
                 soft_max_chars: int | None = None, replacements: dict[str, str] | None = None,
                 tail_chars: int = 0, end_at_question: bool = False, exact_lines: tuple[str, ...] = (),
                 whole_sentences: bool = False, never_say: tuple[str, ...] = ()) -> None:
        self._guard_at = max(1, max_tokens - guard_tokens)
        self._whole = whole_sentences
        self._never_say = tuple(t for t in never_say if t)
        self.dropped_unfinished = ""  # the unfinished ending dropped at the end, for the log
        self.removed_never_say = False  # the model repeated one of `never_say`, and it was cut
        self._aside_cut = _AsideCut()
        self._screen = _ReasoningScreen(replacements)
        self._buf = ""
        self._max_sentences = max_sentences
        self._soft_max_chars = soft_max_chars
        self._sentences = 0
        self._spoken_chars = 0
        self._sentence_so_far = ""  # released text since the last counted sentence end
        self._tail_chars = tail_chars
        self._end_at_question = end_at_question
        self.ended_at_question = False  # True if the reply was ended after its first question
        self._asked = False  # a spoken sentence ended in "?"
        self._at_limit = False  # the limit was reached; one short sentence may still follow
        self._tail_used = False  # the one short sentence after the limit was spoken
        self._exact = _exact_line_pattern(exact_lines)  # None: the employee has none
        self._held = ""  # text after the limit, held until its first sentence ends
        self.capped = False  # True once the limit cut something off; nothing more will be spoken
        self.stripped_markdown = False  # True if any released text had markdown removed
        self.cut_text = ""  # what arrived after the cap, for the log
        self._deltas = 0
        self._first_sentence_done = False
        # Whether _buf begins a line. Without this, a first sentence ending in a number
        # lost it when streamed: "opens at " went out, then "9. " looked like a list marker.
        self._line_start = True

    @property
    def asides(self) -> list[str]:
        """Asides in brackets that were cut out, for the log."""
        return self._aside_cut.cut

    @property
    def dropped_reasoning(self) -> str:
        """Leaked reasoning (and anything after it) that was cut out, for the log."""
        return "".join(self._screen.dropped)

    @property
    def dropped_repeat(self) -> str:
        """A sentence the reply had already said, and anything after it, cut out, for the log."""
        return "".join(self._screen.repeated)

    @property
    def replaced(self) -> list[str]:
        """Sentences swapped for the same line in the caller's language, for the log."""
        return self._screen.replaced

    @property
    def in_guard_zone(self) -> bool:
        """True once only complete sentences are being released."""
        return self._first_sentence_done or self._deltas >= self._guard_at

    def feed(self, delta: str) -> str:
        """Take one LLM delta; return text that is safe to send to TTS now."""
        self._deltas += 1
        self._buf += self._screen.feed(self._aside_cut.feed(delta))
        self._remove_never_say()

        cut, sentence_done = self._cut(self._buf)
        self._first_sentence_done |= sentence_done
        if cut == 0:
            return ""
        released, self._buf = self._buf[:cut], self._buf[cut:]
        text = strip_markdown(released, self._line_start)
        self.stripped_markdown |= text.strip() != released.strip()
        if released.rstrip(" \t"):
            self._line_start = released.rstrip(" \t").endswith("\n")
        return self._limit(text + " ")

    def finish(self, truncated: bool) -> str:
        """Flush the tail. If `truncated`, or always with `whole_sentences`, the unfinished
        remainder is dropped."""
        self._buf += self._screen.feed(self._aside_cut.feed("", final=True), final=True)
        self._remove_never_say()
        tail = self._buf
        self._buf = ""
        if truncated or self._whole:
            kept = whole_sentences(tail, self._line_start)
            self.dropped_unfinished = tail[len(kept):].strip()
            tail = kept
        clean = strip_markdown(tail, self._line_start)
        self.stripped_markdown |= clean.strip() != tail.strip()
        return self._limit(clean, final=True)

    def _cut(self, text: str) -> tuple[int, bool]:
        """Where `text` can be released up to, and whether that completes the first sentence."""
        if self.in_guard_zone or self._whole:
            return last_sentence_end(text, self._line_start), False
        # Release whole words; hold the partial one so markdown markers and
        # line prefixes are never split across a sanitize call.
        cut = self._last_space(text)
        sentence = last_sentence_end(text[:cut], self._line_start)
        # First sentence complete: audio is under way, so from here on hold
        # text back until each sentence is whole.
        return (sentence, True) if sentence else (cut, False)

    def _limit(self, text: str, final: bool = False) -> str:
        """Pass `text` on until a sentence ends at or past the limits, or a question ends (with
        end_at_question); after the limits, only one short sentence (not a second question),
        then nothing."""
        if self._max_sentences is None and self._soft_max_chars is None and not self._end_at_question:
            return text
        if self.capped:
            self.cut_text += text
            return ""
        if self._at_limit:
            return self._tail_sentence(text, final)
        start = 0
        ends = _OUT_SENTENCE_END_FINAL if final else _OUT_SENTENCE_END
        for end in ends.finditer(text):
            if _ends_abbreviation(text, end.start()):
                continue
            sentence = self._sentence_so_far + text[start : end.end()]
            self._sentence_so_far, start = "", end.end()
            self._spoken_chars += len(sentence.strip()) + 1
            if len(sentence.split()) >= MIN_SENTENCE_WORDS:
                self._sentences += 1
            self._asked |= sentence.rstrip(_CLOSERS + _DECORATION + " ").endswith(_QUESTION_END)
            if self._asked and self._end_at_question:
                self.capped = self.ended_at_question = True
                self.cut_text += text[end.end():]
                return text[: end.end()]
            if (self._max_sentences is not None and self._sentences >= self._max_sentences) or (
                    self._soft_max_chars is not None and self._spoken_chars >= self._soft_max_chars):
                self._at_limit = True
                return text[: end.end()] + self._tail_sentence(text[end.end():], final)
        self._sentence_so_far += text[start:]
        return text

    def _tail_sentence(self, text: str, final: bool) -> str:
        """After the limit: hold what follows until each sentence is whole. An exact line is
        always spoken; so is one short sentence that is not a second question. The first
        sentence that is neither stops the reply, and so does a question with end_at_question."""
        self._held += text
        out, stop = "", final
        ends = _OUT_SENTENCE_END_FINAL if final else _OUT_SENTENCE_END
        while self._held.strip():
            end = next((e for e in ends.finditer(self._held) if not _ends_abbreviation(self._held, e.start())), None)
            if end is None and not final:
                return out  # the next sentence is not whole yet
            cut = end.end() if end else len(self._held)
            sentence, self._held = self._held[:cut], self._held[cut:]
            closing = sentence.strip()
            question = closing.rstrip(_CLOSERS + _DECORATION).endswith(_QUESTION_END)
            if end and self._is_exact_line(closing):
                out += sentence
                continue
            if end and not self._tail_used and len(closing) <= self._tail_chars and not (question and self._asked):
                self._tail_used = True
                self._asked |= question
                out += sentence
                if question and self._end_at_question:
                    stop = True  # nothing after a question, not even an exact line
                    break
                continue
            self.cut_text += sentence
            stop = True
            break
        if stop:
            self.capped = True
            self.cut_text += self._held
            self._held = ""
        return out

    def _remove_never_say(self) -> None:
        for text in self._never_say:
            if text in self._buf:
                self._buf = self._buf.replace(text, "")
                self.removed_never_say = True

    def _is_exact_line(self, sentence: str) -> bool:
        return self._exact is not None and bool(self._exact.fullmatch(_normal_line(sentence)))

    @staticmethod
    def _last_space(text: str) -> int:
        i = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t"))
        return i + 1 if i >= 0 else 0
