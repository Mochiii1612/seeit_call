"""The AI employees' pictures: smiling cartoon front-desk employees wearing a headset and a blazer
(templates/_avatar.html draws them), one look for each voice (18 Dec 2026 designs), so an employee
looks the same everywhere and changes look only when its voice changes. Illustrated, never photos:
a photo of a real person would suggest a real person answers, and the headset says "your front
desk". Drawn here, so nothing is licensed or loaded from another site.

    key = gender_of(name, voice_key)     # "divya", ... or "female"/"male" when the voice is unknown
    look(seed, key)                      # the colours and hair the template draws
"""

from __future__ import annotations

from dashboard import catalogue

# One look per voice (catalogue.VOICES): skin and its shade, hair, the blazer and its dark side, and the
# circle behind. Four Indian skin tones; blazer colours that tell the six apart.
VOICE_LOOKS = {
    "divya": {"gender": "female", "hair": "long", "skin": "#F0C4A0", "shade": "#E2A982", "hair_color": "#2B1D17",
              "top": "#4466EC", "top_dark": "#2F4FD6", "back": "#DCE3FC"},
    "akshara": {"gender": "female", "hair": "bun", "skin": "#D9A27C", "shade": "#C68C66", "hair_color": "#1E1512",
                "top": "#14937F", "top_dark": "#0F7464", "back": "#D7F0EB", "bindi": True},
    "kavita": {"gender": "female", "hair": "bob", "skin": "#E8B793", "shade": "#D49F79", "hair_color": "#3A2A22",
               "top": "#7556E0", "top_dark": "#5B3EC6", "back": "#E8E2FB"},
    "pavan": {"gender": "male", "hair": "short", "skin": "#E8B48C", "shade": "#D39C74", "hair_color": "#1F1612",
              "top": "#3557D8", "top_dark": "#2643B5", "back": "#DCE3FC"},
    "karthik": {"gender": "male", "hair": "side", "skin": "#C68D62", "shade": "#AF774F", "hair_color": "#16110E",
                "top": "#0E7490", "top_dark": "#0A5A70", "back": "#D5EEF4", "mustache": True},
    "amrit": {"gender": "male", "hair": "short", "skin": "#DCA47D", "shade": "#C78D66", "hair_color": "#2A1E18",
              "top": "#C2581C", "top_dark": "#9C4413", "back": "#FBE5D6", "beard": True},
}
DEFAULT_LOOK = {"female": "divya", "male": "pavan"}


def gender_of(name: str | None = None, voice_key: object = None) -> str:
    """The look to draw: the voice's key when it is one of ours (a retired voice's replacement), else
    "female" or "male" from the name if it is one of the suggested names, else "female". `voice_key`
    may be the key, or an employee's whole voice setting ({"speaker": key, ...}) as lists give it."""
    if isinstance(voice_key, dict):
        voice_key = voice_key.get("speaker")
    voice_key = voice_key if isinstance(voice_key, str) else ""
    key = catalogue.RETIRED_VOICES.get(voice_key, voice_key)
    if key in VOICE_LOOKS:
        return key
    return catalogue.suggested_name(name or "") or "female"


def look(seed: object, key: str = "female") -> dict:
    """The colours and hair for `key` (gender_of's answer). `seed` (an employee's id) is no longer
    used: the look follows the voice."""
    return VOICE_LOOKS.get(key) or VOICE_LOOKS[DEFAULT_LOOK.get(key, "divya")]
