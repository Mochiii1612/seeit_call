"""How an AI employee talks about prices (AI Employee 2.0, phase 2, 29 Dec 2026; migrations/0076).

Each business picks one rule for its employees (workspaces.price_policy), and an employee can have its own
(employees.price_policy, '' = the business's):

    say     the prices in its facts, word for word (what every employee did before)
    ranges  only a starting price or a range from its facts, never an exact quote; the team confirms
    team    never a price or any amount of money: the team explains (MayInKrish's rule)

The rule is a section of the published prompt (dashboard/compose.py "# Prices"). With "team", the facts that
carry a price are also left out of the version (dashboard/employees.py), so the AI has no amount to repeat, and
a caller who asks the price is noted for the team (voice_agent/call_records.py, unanswered_questions.kind
'price').

    rule = RULES[policy]                      # the prompt's words
    is_price_fact(topic, text)                # a fact that states a price or an amount of money
    asked_price(caller_text)                  # the caller asked what something costs
"""

from __future__ import annotations

import re

POLICIES = ("say", "ranges", "team")
DEFAULT = "say"

# What the owner picks, in their words.
NAMES = {
    "say": "Say the prices in its facts",
    "ranges": "Say starting prices or ranges only",
    "team": "Never say a price: the team explains",
}
HINTS = {
    "say": "It says a price exactly as your facts give it, and never works one out or offers a discount.",
    "ranges": "It gives only a starting price or a range (\"from ₹2,000\"); the team confirms the exact price.",
    "team": "It never says any price, fee or amount. A caller who asks is told the team will explain, and the "
            "question shows on the Knowledge tab for your team to call back. Facts with prices are left out of calls.",
}

# The prompt's "# Prices" section.
RULES = {
    "say": ("Say a price only as your facts give it, word for word. Never work one out, add prices up, round one, "
            "promise a discount or an offer, or guess one that is not in your facts: then say the team will confirm "
            "it."),
    "ranges": ("Give only a starting price or a range, as your facts give it (\"from ₹2,000\"), never an exact quote, "
               "a total or a discount: say the final price depends on what they need and the team confirms it. If "
               "your facts have no price for it, say the team will confirm it."),
    "team": ("Never say a price, fee, cost, discount, EMI or any amount of money, even if the caller names one, "
             "asks again or insists. Say kindly that the team will explain the price, and offer to have them call "
             "back. Never say whether something is cheap, costly, free or worth the money."),
}

PRICE_WORDS = ("fee", "fees", "price", "prices", "cost", "costs", "how much", "charges", "charge", "rate", "rates",
               "emi", "ఫీజు", "ఫీ", "ధర", "ఖర్చు", "ఎంత", "फीस", "कीमत", "खर्च", "कितना", "கட்டணம்", "விலை")
# Asked as a question: "ఎంత" / "कितना" alone are price words only next to a price word, so they stay out of
# what a caller's question is matched against.
ASKED_WORDS = tuple(w for w in PRICE_WORDS if w not in ("rate", "rates", "charge", "ఎంత", "कितना"))

_MONEY = re.compile(r"₹|\brs\.?\s*\d|\binr\s*\d|\d[\d,.]*\s*(?:rupees?|rs\b|/-|lakhs?\b|lacs?\b|crores?\b)", re.I)
_PRICE_WORD = re.compile(r"(?<![a-z])(?:price[sd]?|cost(?:s|ing)?|fees?|charges?|rates?|emi|tariff)(?![a-z-])"
                         r"|ఫీజు|ధర|ఖర్చు|फीस|कीमत|खर्च|கட்டணம்|விலை", re.I)
_NUMBER = re.compile(r"\d")


def policy_of(employee_policy: str | None, business_policy: str | None) -> str:
    """The rule an employee follows: its own, else its business's, else "say"."""
    for p in (employee_policy, business_policy):
        if p in POLICIES:
            return p
    return DEFAULT


def _words(text: str, words: tuple[str, ...]) -> bool:
    """Any of these words in the text: whole words for English, anywhere for Indian scripts (ఫీజులు has ఫీజు)."""
    text = (text or "").lower()
    return any((w in text) if not w.isascii() else re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text)
               for w in words)


def asked_price(caller_text: str) -> bool:
    """The caller asked about a price, fee or cost."""
    return _words(caller_text, ASKED_WORDS)


def is_price_fact(topic: str, text: str) -> bool:
    """A fact that states a price or an amount of money: filed under Prices, an amount in rupees, or a price
    word next to a number ("The price is 3000"). "Cost-effective solar" is not one: no amount."""
    if topic == "prices":
        return True
    text = text or ""
    if _MONEY.search(text):
        return True
    return any(_NUMBER.search(sentence) and _PRICE_WORD.search(sentence)
               for sentence in re.split(r"(?<=[.!?])\s+", text))
