"""The AI employees' faces: flat illustrated characters wearing a headset (templates/_avatar.html draws
them), as in the approved design system (16 Dec 2026). Illustrated, never photos: a photo of a real
person would suggest a real person answers, and the headset says "your front desk". Drawn here, so
nothing is licensed or loaded from another site.

An employee's look is picked from its id (or any seed), so it stays the same everywhere and from day to
day; whether it is a woman or a man follows its voice (catalogue.Voice.gender), else its name.
"""

from __future__ import annotations

import hashlib

from dashboard import catalogue

# (face, the shade for the neck and ears): four Indian skin tones, light to deep.
SKINS = (("#F1CBA6", "#E2B089"), ("#E2B18A", "#CE9870"), ("#C98F63", "#B47A51"), ("#A6704A", "#8F5E3C"))
HAIRS = ("#1E1915", "#2A1D16", "#3B271B")
TOPS = ("#23664B", "#2F4B6E", "#7A3B4B", "#C27A2C", "#3D7D8C", "#5B4B9A")
BACKS = ("#E5F0E8", "#E8EFF8", "#F6EADF", "#EEEBF8", "#E1F0F0")
STYLES = {"female": ("long", "bun", "bob"), "male": ("short", "side", "beard")}


def gender_of(name: str | None = None, voice_key: str | None = None) -> str:
    """"female" or "male": the voice's, else the name's if it is one of the suggested names, else female."""
    if voice_key and any(v.key == voice_key for v in catalogue.VOICES):
        return catalogue.voice(voice_key).gender
    return catalogue.suggested_name(name or "") or "female"


def look(seed: object, gender: str = "female") -> dict:
    """The colours and hair style for `seed` (an employee's id, or its name before it has one)."""
    digest = hashlib.sha256(str(seed).encode()).digest()
    gender = gender if gender in STYLES else "female"
    skin, shade = SKINS[digest[0] % len(SKINS)]
    return {"gender": gender, "skin": skin, "shade": shade, "hair_color": HAIRS[digest[1] % len(HAIRS)],
            "top": TOPS[digest[2] % len(TOPS)], "back": BACKS[digest[3] % len(BACKS)],
            "hair": STYLES[gender][digest[4] % len(STYLES[gender])]}
