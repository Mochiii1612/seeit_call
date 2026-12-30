"""What the phone agent tells the model, in one place (29 Dec 2026, AI Employee 2.0 phase 1): the notes that go
with every request of a call, and the rules every AI employee follows. The agent (exotel_app.py) builds its
requests with these, and the dashboard's Instructions tab (dashboard/instructions.py) shows them built by the
same functions, so what the owner sees is what the model is sent.

    notes = call_notes(store, hits, "te", employee.language_note)      # before the history
    extra = turn_instructions(store, hits, "te", SUPPORTED, context)   # after the caller's words
    UNIVERSAL_RULES                                                    # the "# Conduct" section (compose.py)
"""

from __future__ import annotations

import re

from voice_agent.facts import honesty
from voice_agent.language import SCRIPTS
from voice_agent.style import LANGUAGE_NAMES, language_note

# The rules every AI employee follows, whatever its business (the owner, 29 Dec 2026: "not only for Karthik, for
# all AI employees"): the general part of MayInKrish's "Karthik 2.0" instructions. compose.py puts them in each
# prompt as its "# Conduct" section, after the template's Situations and before its Guardrails, at the next
# publish; the Instructions tab shows them as Callvilo's, which the business can't change.
UNIVERSAL_RULES = """These rules hold on every call, whatever the business:
- Listen first. Answer what they actually asked before anything else; never jump to a pitch before you know what they need.
- They called us: find out why, help them and agree the next step, with no sales pitch. We called them: say in one line why you are calling; if they are not the person we meant, or they say no, respect it and close.
- Never assume they are the person from an earlier call on this number: use a name you remember only once they confirm it is them.
- Keep what they told you for the whole call and never ask it again; if they change something, use their new answer.
- Say a thing is done only when it is: say "we will send" and "the team will call", never that a message was sent, delivered or read, a call back or booking confirmed, or a document received, unless it really was.
- A yes to one thing (one message, one call back) is a yes to nothing else.
- If they ask not to be called or messaged again, agree at once and close.
- When they are done ("thank you, bye", "let's talk later", "cut the call"), close: thank them once, say the next step once if there is one, and end. No new question, no second goodbye.
- If rules seem to clash: the law, their privacy and their consent come first, then their wishes, then the business's instructions. If something is missing, never guess: say the team will confirm it."""


LENGTH_RULE = ("Answer what the caller asked first, fully, in 1-3 short spoken sentences (about 45 words at "
               "most); explain the benefit to them, not only the feature. Ask a question only when you need "
               "something from them, at most one, at the end: many replies need none. Never ask whether they "
               "want to know anything else while they are still asking. No lists.")


def reply_reminder(language: str, languages: tuple[str, ...] = tuple(LANGUAGE_NAMES), lost: bool = False,
                   follow: bool = False) -> str:
    """The last thing the model reads before it answers, so it lands on both rules.

    Naming the language matters more than it looks. The pipeline already decides which
    language to answer in (voice_agent/language.py) and tells the TTS, but the model was
    only ever shown the transcript, and it drifted: on real calls 11 of 54 Telugu turns
    (20%) were answered in English, and in a probe 5 of 8 English questions came back in
    Hindi, word for word from the Hindi example in the honesty rule. Naming the language
    removes the guess.

    A caller who asks for another language gets it. The rule used to be "never answer in another
    language", and on a real Vobiz call on 3 Dec "Can you speak in Tamil?" got "I'm not able to do
    that yet." (10 of 10 replays refused). The voice already follows the reply's script
    (voice_language), so a Tamil reply is spoken in Tamil. Since 28 Dec 2026 every employee can be
    asked for any of the six (the owner: "let it speak in their language"; this replaced the 18 Dec
    rule that an employee with one language spoke only that one), and its English is mixed in as the
    caller mixes theirs (Tenglish, Tanglish, Hinglish). `lost`: the caller says they don't understand
    the call's language (LanguageTracker.lost): the reply asks which language they are comfortable in.
    Since 28 Dec 2026 (after a test call) only a request changes the language, not speaking another one:
    `follow` (FOLLOW_CALLER=on) brings back "or keeps speaking one".
    """
    name = LANGUAGE_NAMES.get(language, "the caller's language")
    script = f", in the {name} script" if language in {code for code, _, _ in SCRIPTS} else ""
    offered = [LANGUAGE_NAMES[code] for code in languages if code in LANGUAGE_NAMES]
    can_speak = ", ".join(offered[:-1]) + f" and {offered[-1]}" if len(offered) > 1 else "".join(offered)
    # The speech recogniser writes an Indian language in English letters when it takes the turn
    # for English: on 9 Dec 2026 "Telugulo matladagalara?" ("can you speak Telugu?") reached
    # the model as "Delhulo matladagalara?", and it answered "Sorry, I didn't catch that" twice.
    indian = [LANGUAGE_NAMES[code] for code in languages if code in LANGUAGE_NAMES and code != "en"]
    romanised = ((f" The caller's words may be {' or '.join(indian)} written in English letters "
                  f"(\"meeru ekkada unnaru\", \"aapka naam kya hai\"): if they are, the caller is speaking "
                  f"that language, so reply in it, in its own script.") if follow else
                 (f" The caller's words may be {' or '.join(indian)} written in English letters "
                  f"(\"meeru ekkada unnaru\", \"Telugulo matladagalara?\"): read them as that language.")
                 ) if language == "en" and indian else ""
    mix = ("" if language == "en" else
           f" Mix in English words the way the caller does: if they mix a lot of English into their {name}, so do "
           f"you; if they speak plain {name}, keep to the English words everyone uses (call, details, time, course, "
           f"price). Correct, everyday spoken {name}, never bookish.")
    if lost:
        return (f"The caller says they don't understand. In {name}{script}, say sorry in a few words and ask which "
                f"language they are comfortable with, naming a few you speak ({can_speak}). Only that one short "
                f"question; nothing else in this reply.")
    if follow:
        return (f"The caller is speaking {name}. Reply in {name}{script}.{mix} Do not switch language on your "
                f"own: a greeting such as \"good morning\" or a few English words don't mean the caller wants "
                f"English.{romanised} You can speak {can_speak}: if the caller asks for one of them, or keeps "
                f"speaking one, reply in that language, in its own script. {LENGTH_RULE}")
    return (f"This call is in {name}. Reply in {name}{script}, even if the caller speaks another language or "
            f"English.{mix}{romanised} You can speak {can_speak}: change language only if the caller asks you to "
            f"speak one of them; then reply in it, in its own script. {LENGTH_RULE}")


# Where the notes go in the list of messages:
#   * call_notes() right after the system prompt, before the history: the facts and the
#     honesty rule (while the whole store is sent) and the language note, which stay the same
#     all call unless the language changes or a fact is edited;
#   * turn_instructions() after the caller's words: the facts picked for this question and
#     the honesty rule when the store is too big to send whole, this moment (the time, the
#     city, searches left, a cut-off reply), and the reply reminder.
# This order saves nothing. It was meant to let Groq's prompt cache serve the notes, but a
# replay on 7 Dec 2026 showed Groq renders every system message together at the top of the
# prompt, in list order, wherever it sits among the turns: the model is sent the same prompt
# as with every note after the caller's words, and pays the same tokens. Both orders gave the
# same replies (35/37 on task, 37/37 in the right language). Because the time note changes
# every minute and is a system message, the cache can never serve the history either; that
# would need the per-turn notes out of system messages, which needs its own replay.


def facts_and_honesty(store, hits, language: str) -> tuple[str, str]:
    """The facts the model is given and the rule to say nothing about the business beyond them.

    An employee that answers only from its business's facts has that rule in its own prompt,
    with its own answer for a gap ("the team will confirm it on the callback"); Trana's rule
    ("say you don't have that information") would contradict it, so it gets none."""
    if getattr(store, "only_facts", False):
        return store.prompt(hits), ""
    return store.prompt(hits), honesty(language, getattr(store, "employee", "the business"))


def call_notes(store, hits, language: str, style=language_note) -> list[str]:
    """The notes that stay the same from one turn of a call to the next, for the part of the
    request before the history (Conversation.messages): the facts and the honesty rule while
    the whole store is sent, and how to sound in the caller's language (`style`: the
    employee's EmployeeConfig.language_note, with its own example lines)."""
    stable = facts_and_honesty(store, hits, language) if store.gives_all else ()
    return [note for note in (*stable, style(language)) if note]


def turn_instructions(store, hits, language: str, languages: tuple[str, ...], context: str = "",
                      lost: bool = False, follow: bool = False) -> list[dict]:
    """The system messages that go after the caller's words, on this request only: the facts
    picked for this question and the honesty rule (only when the store is too big to be sent
    whole; otherwise they are in call_notes), this moment (the time in India, the caller's
    city, searches left), and the reminder, read last."""
    picked = () if store.gives_all else facts_and_honesty(store, hits, language)
    notes = (*picked, context, reply_reminder(language, languages, lost, follow))
    return [{"role": "system", "content": note} for note in notes if note]


# ------------------------------------------------------------------ the dashboard's view of it

# Each section of a published prompt: who writes it (the Instructions tab's layers) and what it is called there.
#   platform   Callvilo's own: the job template's tested wording, the same for every business with that job
#   universal  UNIVERSAL_RULES: every AI employee, every business
#   business   the business's shared instructions (all its employees)
#   employee   this employee's own: its identity, instructions, steps and details
#   knowledge  what it knows (the Pipeline's batches)
SECTION_LAYERS = {
    "Identity": ("employee", "Who it is"),
    "Company": ("business", "Business instructions (all employees)"),
    "Profile": ("business", "Business profile"),
    "Business": ("employee", "This employee's instructions"),
    "Batches": ("knowledge", "Courses and batches"),
    "Offerings": ("knowledge", "What the business offers"),
    "Prices": ("business", "How it talks about prices"),
    "Style": ("platform", "How it sounds"),
    "Task": ("employee", "Its steps and the details it collects"),
    "Situations": ("platform", "Tricky moments"),
    "Conduct": ("universal", "Rules for every AI employee"),
    "Guardrails": ("platform", "Guardrails"),
}


def prompt_layers(system_prompt: str) -> list[dict]:
    """A frozen prompt as its sections, in order, each with its layer and title (SECTION_LAYERS)."""
    parts = re.split(r"^# (\w+)\s*$", system_prompt, flags=re.M)
    out = []
    if parts[0].strip():  # a prompt imported from files, with no sections
        out.append({"section": "", "layer": "platform", "title": "Prompt", "text": parts[0].strip()})
    for i in range(1, len(parts) - 1, 2):
        layer, title = SECTION_LAYERS.get(parts[i], ("platform", parts[i]))
        out.append({"section": parts[i], "layer": layer, "title": title, "text": parts[i + 1].strip()})
    return out


def call_layers(version: dict, fact_rows: list[dict], language: str, *, call_hours: str = "", now=None) -> list[dict]:
    """What the agent adds to `version`'s prompt on a call in `language`, built by the agent's own code: the facts
    and honesty rule, how to sound in the language, a returning caller's note (an example caller), the call-back
    hours, the time, and the reminder read last. Each {"layer": "call", "title", "text", "when"}."""
    from datetime import datetime, timedelta, timezone

    from voice_agent import caller_memory
    from voice_agent.clock import time_note
    from voice_agent.employee_db import fact_from_row, from_version
    from voice_agent.language import SUPPORTED
    from voice_agent.tts_backend import VoiceConfig

    now = now or datetime.now(timezone.utc)
    config = from_version(None, version, [fact_from_row(f) for f in fact_rows], label="preview",
                          voice=VoiceConfig(backend="sarvam", speaker="anushka"), quiet=True)
    store = config.facts
    out = []
    if store.gives_all:
        facts, rule = facts_and_honesty(store, store.given(""), language)
        out.append({"title": "Its facts", "when": "Every call, all of them", "text": facts})
        if rule:
            out.append({"title": "Saying only what it knows", "when": "Every call", "text": rule})
    elif store.facts:
        out.append({"title": "Its facts", "when": "Every question: the pinned facts and the best matches",
                    "text": store.prompt(store.given(""))})
    out.append({"title": "How to sound in this language", "when": "Every call", "text": config.language_note(language)})
    past = caller_memory.Past(calls=1, last_at=now - timedelta(days=2),
                              last_summary="Asked about the courses and wanted a call back.")
    out.append({"title": "A caller who called before", "when": "When the number has called before (an example)",
                "text": caller_memory.note(past, config.details, config.business, now)})
    if call_hours:
        out.append({"title": "Call-back times", "when": "Every call, from your calling hours", "text": call_hours})
    out.append({"title": "The time in India", "when": "Every reply", "text": time_note(now)})
    out.append({"title": "Read last, before each reply", "when": "Every reply",
                "text": reply_reminder(language, SUPPORTED)})
    for layer in out:
        layer["layer"] = "call"
    return out
