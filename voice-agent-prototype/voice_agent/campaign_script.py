"""Campaign scripts (Phase 10b): what the AI employee says and aims for on a campaign's calls.

    script, error = campaign_script.from_form(fields, kind, languages)   # the owner's edits, checked
    script = campaign_script.playbook(kind, language)                    # the starting point for a kind
    text = campaign_script.opening(script, contact, agent, business)     # said first, live
    text = campaign_script.note(script, kind, contact, business, books)  # on every request of the call

Shared by the dashboard (the script's page, the browser practice call) and the agent (the calls,
Phase 10c), so both say the same thing.

How a call runs, from how good phone sales and service calls are run (the plan of 14 Dec 2026):
the first seconds say who is calling, that it is an AI, and why, and ask if it is a good time; a
few short questions, one at a time; one benefit tied to what they said, from the facts only; a
concern is acknowledged, made clear, answered from the facts, then checked; "no" is taken after one
try; the call ends on a concrete next step (the goal), read back. What a call may not do is fixed
here, not left to the owner: no price, discount or date that isn't in the facts, never pushing, and
someone who doesn't want calls is told they won't get any more.

The opening always starts with who is calling and that it is an AI (DISCLOSURE, in the campaign's
language); the owner writes the rest. {name}, {offer} and {business} in the owner's text are filled
in for each contact; any other brace is said as it is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

END_CALL = "<<END_CALL>>"  # voice_agent/outbound.py's marker, repeated here so the dashboard needs no agent import
TEXT_CHARS = 300
OFFER_CHARS = 400
MAX_QUESTIONS = 5
MAX_OBJECTIONS = 8
MAX_RULES = 6
MINUTES = (2, 3, 4, 5, 8, 10)
LANGUAGES = {"en": "English", "hi": "Hindi", "te": "Telugu"}

# The goal a call works towards: what the AI employee asks for at the end.
CLOSES = {
    "book": "Book a visit, demo or appointment",
    "quote": "Take what's needed for a quote, for your team to send",
    "callback": "Agree a time for your team to call them",
    "confirm": "Confirm, move or cancel their booking",
    "pay_date": "Agree the day they will pay",
    "renew": "Get a yes to renew or order again, for your team to process",
    "score": "Get a score from 0 to 10, and why",
    "interest": "Find out if they're interested, and note it",
}
# How the agent works towards each goal (the end of the note). {diary}: whether it can book itself.
CLOSE_STEPS = {
    "book": ("When they are interested, {diary} Read the day and time back and get a clear yes. If they want to "
             "think first, offer to have the team call them, and agree when."),
    "quote": ("When they are interested, ask what the team needs for a quote (only the questions above), say the "
              "team will send it, and ask if this number is the best one to send it to."),
    "callback": "When they are interested, agree a day and time for the team to call them, and read it back.",
    "confirm": ("Say what the booking is and ask if it still works. If yes, thank them. If they want another time "
                "or to cancel, don't change anything yourself: say the team will call to arrange it."),
    "pay_date": ("Say what is due, politely, and ask when they will pay. Agree a day and read it back. Never "
                 "threaten, never take card or bank details on the call, and never argue: if they dispute it, "
                 "say the team will call them."),
    "renew": ("Ask if they would like to renew or order again. If yes, confirm exactly what, read it back, and say "
              "the team will process it and be in touch."),
    "score": ("Ask: on a scale of 0 to 10, how likely are they to recommend us? Then ask what is the main reason. "
              "If something went wrong, say sorry and say the team will look into it."),
    "interest": "Ask if they are interested. If yes, take what the team needs and say the team will be in touch.",
}

# Who is calling, said first on every campaign call: the owner can't take it out.
DISCLOSURE = {
    "en": "Hello{name_q}? This is {agent} from {business}, an AI assistant.",
    "hi": "नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट।",
    "te": "నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్.",
}
NAME_QUESTION = {"en": ", am I speaking with {name}", "hi": ", क्या मेरी बात {name} जी से हो रही है",
                 "te": ", {name} గారితో మాట్లాడుతున్నానా"}
NO_AGENT_NAME = {"en": "the assistant", "hi": "असिस्टेंट", "te": "అసిస్టెంట్"}


@dataclass(frozen=True)
class Script:
    """A campaign's script, as the owner saved it (campaigns.script) or as its kind starts."""

    close: str
    offer: str = ""  # what the calls are about: the product, the offer, the booking, the payment
    opening: str = ""  # said after DISCLOSURE: why we're calling, and is it a good time
    questions: tuple[str, ...] = ()
    objections: tuple[tuple[str, str], ...] = ()  # (if they say, answer)
    rules: tuple[str, ...] = ()  # the business's own "never" and "always"
    max_minutes: int = 5
    language: str = "en"
    saved: bool = False  # False: the kind's playbook, not yet looked at by the owner

    def as_json(self) -> dict:
        return {"close": self.close, "offer": self.offer, "opening": self.opening, "questions": list(self.questions),
                "objections": [{"if": a, "say": b} for a, b in self.objections], "rules": list(self.rules),
                "max_minutes": self.max_minutes, "language": self.language}


# The starting point for each kind (dashboard/campaigns.py KINDS): goal, opening, questions, the
# common concerns with an answer, and rules. English: the owner may rewrite them in the language
# the calls start in. Nothing in them is a fact about a business: they say "the team", never a
# price or a number.
PLAYBOOKS = {
    "sales": {
        "close": "book",
        "opening": "I'm calling about {offer}. Do you have two minutes?",
        "questions": ("Are you looking at something like this at the moment?",
                      "What matters most to you in it?",
                      "When would you want to decide?",
                      "Is anyone else part of the decision?"),
        "objections": (("Not interested", "That's fine. May I ask what you use today? If it's not a fit, I won't "
                                          "take more of your time."),
                       ("Too expensive", "I understand. The team can give you an exact price for what you need. "
                                         "Shall I book a short visit, with no obligation?"),
                       ("Send me the details", "Of course. The team can send them. Is this number on WhatsApp?"),
                       ("I'm busy", "No problem. When is a better time to call?")),
        "rules": ("Never say a price, discount or offer that isn't in your facts.",),
        "max_minutes": 5,
    },
    "follow_up": {
        "close": "book",
        "opening": "You enquired with us recently about {offer}. Is now a good time to talk?",
        "questions": ("Are you still looking for this?", "What would you like to know before deciding?",
                      "When would suit you?"),
        "objections": (("Already bought elsewhere", "Thanks for telling me. I hope it works out well. May we "
                                                    "call you if anything changes?"),
                       ("Still thinking", "Of course. What would help you decide? I can have the team call you."),
                       ("I'm busy", "No problem. When is a better time to call?")),
        "rules": ("Never say a price, discount or offer that isn't in your facts.",),
        "max_minutes": 5,
    },
    "reminder": {
        "close": "confirm",
        "opening": "I'm calling about your booking with us{offer_for}. Is now a good time?",
        "questions": (),
        "objections": (("Didn't book anything", "Sorry about that. I'll let the team know, and we won't call "
                                                "about it again."),),
        "rules": ("Never change or cancel a booking yourself: the team does that.",),
        "max_minutes": 3,
    },
    "payment": {
        "close": "pay_date",
        "opening": "I'm calling about a payment that is due{offer_for}. Is now a good time?",
        "questions": (),
        "objections": (("Already paid", "Thank you. I'll ask the team to check and update it. Sorry for the call."),
                       ("Can't pay now", "I understand. When do you think you could pay? I'll note it for the team."),
                       ("Amount is wrong", "Thanks for telling me. The team will call you to go through it.")),
        "rules": ("Never threaten, and never ask for card, bank or UPI details on the call.",
                  "Never say an amount that isn't in the list or your facts."),
        "max_minutes": 3,
    },
    "renewal": {
        "close": "renew",
        "opening": "I'm calling because {offer} is due for renewal. Is now a good time?",
        "questions": ("How has it been working for you?",),
        "objections": (("Too expensive", "I understand. The team can look at the options for you. Shall I ask them "
                                         "to call?"),
                       ("Not sure yet", "Of course. When should we check with you again?")),
        "rules": ("Never say a price or discount that isn't in your facts.",),
        "max_minutes": 4,
    },
    "win_back": {
        "close": "callback",
        "opening": "It's been a while since we last served you, and I wanted to tell you about {offer}. Do you have "
                   "a minute?",
        "questions": ("May I ask what made you stop?", "Would you be open to trying us again?"),
        "objections": (("Bad experience", "I'm sorry to hear that. Thank you for telling me. I'll make sure the team "
                                          "hears it. Would you like them to call you about it?"),
                       ("Not interested", "That's fine. Thank you for your time.")),
        "rules": ("Never say a price, discount or offer that isn't in your facts.",),
        "max_minutes": 4,
    },
    "feedback": {
        "close": "score",
        "opening": "I'm calling to ask how your experience with us was. It takes a minute. Is now a good time?",
        "questions": (),
        "objections": (("Something went wrong", "I'm sorry. Thank you for telling me. I'll make sure the team hears "
                                                "it, and they'll call you."),),
        "rules": ("Don't sell anything on this call.",),
        "max_minutes": 3,
    },
    "offer": {
        "close": "interest",
        "opening": "I'm calling to tell you about {offer}. Do you have a minute?",
        "questions": ("Would that interest you?",),
        "objections": (("Not interested", "That's fine. Thank you for your time."),
                       ("Send me the details", "Of course. The team can send them. Is this number on WhatsApp?")),
        "rules": ("Never say a price, discount or date that isn't in your facts.",),
        "max_minutes": 3,
    },
}


def playbook(kind: str, language: str = "en") -> Script:
    """The kind's starting script, not yet saved."""
    p = PLAYBOOKS[kind]
    return Script(close=p["close"], opening=p["opening"], questions=tuple(p["questions"]),
                  objections=tuple(p["objections"]), rules=tuple(p["rules"]), max_minutes=p["max_minutes"],
                  language=language if language in LANGUAGES else "en")


def _line(text: object, limit: int = TEXT_CHARS) -> str:
    """One line of the owner's, tidied; the call-ending marker and angle brackets taken out."""
    text = str(text or "").replace(END_CALL, " ").replace("END_CALL", " ")
    text = " ".join(re.sub(r"[<>]", "", text).split())
    return text[:limit].strip()


def from_json(data: dict | None, kind: str, language: str = "en") -> Script:
    """The saved script (campaigns.script), each part checked again; the kind's playbook if none."""
    if not data:
        return playbook(kind, language)
    objections = tuple((_line(o.get("if"), 120), _line(o.get("say")))
                       for o in (data.get("objections") or [])[:MAX_OBJECTIONS]
                       if isinstance(o, dict) and _line(o.get("if"), 120) and _line(o.get("say")))
    minutes = data.get("max_minutes")
    return Script(close=data.get("close") if data.get("close") in CLOSES else PLAYBOOKS[kind]["close"],
                  offer=_line(data.get("offer"), OFFER_CHARS), opening=_line(data.get("opening")),
                  questions=tuple(q for q in (_line(x, 200) for x in (data.get("questions") or [])[:MAX_QUESTIONS]) if q),
                  objections=objections,
                  rules=tuple(r for r in (_line(x, 200) for x in (data.get("rules") or [])[:MAX_RULES]) if r),
                  max_minutes=minutes if minutes in MINUTES else PLAYBOOKS[kind]["max_minutes"],
                  language=data.get("language") if data.get("language") in LANGUAGES else language, saved=True)


def from_form(fields, kind: str, languages: tuple[str, ...] = ("en",)) -> tuple[Script | None, str]:
    """The script in the page's form, checked; (None, why) if it can't be saved."""
    close = fields.get("close", "")
    if close not in CLOSES:
        return None, "Choose the goal of the calls."
    offer = _line(fields.get("offer"), OFFER_CHARS)
    if not offer:
        return None, "Say what the calls are about: the product, offer, booking or payment."
    opening = _line(fields.get("opening"))
    if not opening:
        return None, "Write what your AI employee says after it says who it is."
    questions = tuple(q for q in (_line(fields.get(f"question_{i}"), 200) for i in range(MAX_QUESTIONS)) if q)
    objections = []
    for i in range(MAX_OBJECTIONS):
        said, answer = _line(fields.get(f"if_{i}"), 120), _line(fields.get(f"say_{i}"))
        if said and not answer or answer and not said:
            return None, "Give each concern an answer, or leave both empty."
        if said:
            objections.append((said, answer))
    rules = tuple(r for r in (_line(fields.get(f"rule_{i}"), 200) for i in range(MAX_RULES)) if r)
    try:
        minutes = int(fields.get("max_minutes") or 0)
    except ValueError:
        minutes = 0
    if minutes not in MINUTES:
        return None, "Choose how long a call may last."
    language = fields.get("language") or "en"
    if language not in LANGUAGES or language not in (languages or ("en",)):
        return None, "Choose a language your AI employee speaks."
    return Script(close, offer, opening, questions, tuple(objections), rules, minutes, language, saved=True), ""


def spoken_name(name: object) -> str:
    """A list's name, if it looks like one to say aloud (letters, spaces, dots; at most 30): else ""."""
    name = " ".join(str(name or "").split())[:30]
    return name if re.fullmatch(r"[^\W\d_][\w .'-]*", name) and not re.search(r"\d", name) else ""


@dataclass(frozen=True)
class Contact:
    """Who a call is to, as the campaign's list has them."""

    name: str = ""
    related_on: str = ""  # "10 December 2026", as said in the note
    fields: dict = field(default_factory=dict)


def _fill(text: str, contact: Contact, script: Script, business: str) -> str:
    """{name}, {offer}, {offer_for} and {business} filled in; other braces left as they are."""
    values = {"name": contact.name or "you", "offer": script.offer or "our services", "business": business,
              "offer_for": f" for {script.offer}" if script.offer else ""}
    return re.sub(r"\{(name|offer|offer_for|business)\}", lambda m: values[m.group(1)], text)


# The kinds' starting lines in Hindi and Telugu, for a script whose language is one of them but whose
# line is still the English one: the whole opening is then in one language. Verbs kept free of the
# speaker's gender, as in DISCLOSURE. Not yet checked by a native speaker of either.
OPENINGS = {
    "hi": {
        "sales": "{offer} के बारे में बात करनी थी। क्या आपके पास दो मिनट हैं?",
        "follow_up": "आपने हाल ही में हमसे {offer} के बारे में पूछा था। क्या अभी बात करने का सही समय है?",
        "reminder": "आपकी हमारे साथ बुकिंग के बारे में बात करनी थी। क्या अभी बात करने का सही समय है?",
        "payment": "एक बकाया पेमेंट के बारे में बात करनी थी। क्या अभी बात करने का सही समय है?",
        "renewal": "आपके {offer} के रिन्यूअल का समय आ गया है, उसी के बारे में बात करनी थी। क्या अभी बात करने का सही समय है?",
        "win_back": "काफ़ी समय से हमने आपकी सेवा नहीं की, आपको {offer} के बारे में बताना था। क्या आपके पास एक मिनट है?",
        "feedback": "हमारे साथ आपका अनुभव कैसा रहा, यह जानना था। बस एक मिनट लगेगा। क्या अभी बात करने का सही समय है?",
        "offer": "आपको {offer} के बारे में बताना था। क्या आपके पास एक मिनट है?",
    },
    "te": {
        "sales": "{offer} గురించి కాల్ చేస్తున్నాను. రెండు నిమిషాలు మాట్లాడవచ్చా?",
        "follow_up": "మీరు ఇటీవల మమ్మల్ని {offer} గురించి అడిగారు. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?",
        "reminder": "మీరు మాతో చేసుకున్న బుకింగ్ గురించి కాల్ చేస్తున్నాను. ఇప్పుడు మాట్లాడవచ్చా?",
        "payment": "చెల్లించాల్సిన ఒక పేమెంట్ గురించి కాల్ చేస్తున్నాను. ఇప్పుడు మాట్లాడవచ్చా?",
        "renewal": "మీ {offer} రెన్యూవల్ సమయం వచ్చింది, దాని గురించి కాల్ చేస్తున్నాను. ఇప్పుడు మాట్లాడవచ్చా?",
        "win_back": "మీకు మా సేవ అందించి చాలా రోజులైంది. {offer} గురించి చెప్పాలనుకున్నాను. ఒక నిమిషం మాట్లాడవచ్చా?",
        "feedback": "మాతో మీ అనుభవం ఎలా ఉందో అడగడానికి కాల్ చేస్తున్నాను. ఒక్క నిమిషం పడుతుంది. ఇప్పుడు మాట్లాడవచ్చా?",
        "offer": "{offer} గురించి చెప్పడానికి కాల్ చేస్తున్నాను. ఒక నిమిషం మాట్లాడవచ్చా?",
    },
}
# When the owner wrote their own line in English for a Hindi or Telugu call: a short line in the call's
# language, and the employee says why it called once they say it is a good time (note() tells it so).
GENERIC_OPENING = {"hi": "आपसे एक छोटी सी बात करनी थी। क्या अभी बात करने का सही समय है?",
                   "te": "మీతో ఒక చిన్న విషయం మాట్లాడాలి. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"}
_LETTERS = {"hi": re.compile(r"[\u0900-\u097F]"), "te": re.compile(r"[\u0C00-\u0C7F]")}


def _spoken_line(script: Script) -> tuple[str, bool]:
    """(the line said after the disclosure, unfilled; whether it says why the call is made). The owner's
    line as written when it is in the script's language (or the language is English); else its kind's
    line in that language, if it is still the kind's English line; else GENERIC_OPENING."""
    lang = script.language
    if lang not in _LETTERS or _LETTERS[lang].search(script.opening) or not script.opening.strip():
        return script.opening, True
    for kind, p in PLAYBOOKS.items():
        if p["opening"] == script.opening and kind in OPENINGS[lang]:
            return OPENINGS[lang][kind], True
    return GENERIC_OPENING[lang], False


def opening(script: Script, contact: Contact, agent: str, business: str) -> str:
    """What the AI employee says first, live: who it is and that it is an AI, then the owner's line,
    all in the script's language (_spoken_line)."""
    lang = script.language if script.language in DISCLOSURE else "en"
    name_q = NAME_QUESTION[lang].format(name=contact.name) if contact.name else ""
    first = DISCLOSURE[lang].format(name_q=name_q, agent=(agent or "").strip() or NO_AGENT_NAME[lang], business=business)
    return f"{first} {_fill(_spoken_line(script)[0], contact, script, business)}".strip()


NOTE = "\n".join((
    'This is a call you are making for a campaign of {business}, not a call you received. You are calling {who}.{known} {said}',
    'What the call is about: {offer}',
    'Your goal: {goal}.',
    'How to run the call:',
    '- If it is not a good time: ask when to call back, thank them and end the call.',
    "- If they say it's a wrong number, or they are not the person you meant to call: say sorry for the trouble, tell them about nothing, and end the call.",
    '- If they did not expect this call or do not want calls: say sorry, say they will not be called again, and end the call.',
    '- Keep each reply short: one or two sentences, then at most one question. Listen more than you talk.{questions}',
    '- Tie what you say to what they told you, using only the facts you have. Never make up a price, discount, offer, amount or date.',
    '- If they raise a concern: say you understand, ask what they mean if it is not clear, answer from the facts, then check that it helps.{objections}',
    '- If they say no, accept it, at most after one try. Never push, never argue.',
    '- {close}{rules}',
    '- Keep the call under {minutes} minutes.',
    '- To end the call, say goodbye and put {marker} at the very end of that reply. Never write {marker} anywhere else, and never say it.',
))


def note(script: Script, contact: Contact, business: str, *, books: bool) -> str:
    """The note on every request of a campaign call. `books`: the employee's diary is on this call
    (it can offer free times and book one)."""
    known = [f"{k}: {v}" for k, v in list(contact.fields.items())[:15] if v]
    if contact.related_on:
        known.insert(0, f"last dealt with {business} on {contact.related_on}")
    questions = "".join(f"\n  {n}. {q}" for n, q in enumerate(script.questions, 1))
    objections = "".join(f'\n  - "{said}": {answer}' for said, answer in script.objections)
    diary = ("offer two free times from the diary and book the one they say yes to."
             if books else "agree a day and time for the team to come or call, and note it.")
    said = ("You have already said who you are, that you are an AI, and why you are calling, and asked if it is a "
            "good time." if _spoken_line(script)[1] else
            "You have already said who you are and that you are an AI, and asked if it is a good time, but not yet why "
            f"you are calling: once they say it is, say it in their language, in a sentence. In English it is: "
            f"\"{_fill(script.opening, contact, script, business)}\"")
    return NOTE.format(
        said=said, business=business, who=contact.name or "this person",
        known=f" What the list says about them: {'; '.join(known)}." if known else "",
        offer=_fill(script.offer, contact, script, business) or "the business's services",
        goal=CLOSES[script.close].lower().replace("your team", "the team"),
        questions=("\n- Ask these, one at a time, in your own words, only the ones not yet answered:" + questions)
        if questions else "",
        objections=("\n  What the business says to common concerns:" + objections) if objections else "",
        close=CLOSE_STEPS[script.close].format(diary=diary),
        rules="".join(f"\n- {r}" for r in script.rules),
        minutes=script.max_minutes, marker=END_CALL)


def books(script: Script) -> bool:
    """Whether the campaign's calls may book in the diary (its goal is a booking)."""
    return script.close == "book"
