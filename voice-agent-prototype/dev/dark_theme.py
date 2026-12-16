"""Write dashboard/static/dark.css, the dark theme's colours, from dashboard/static/app.css.

app.css is one light stylesheet in many layers, with colours written out in thousands of places.
Rather than restate each one by hand, this reads every rule and, for the dark theme only
(html[data-theme="dark"]), gives each colour a dark twin of the same hue:
  backgrounds, fills and light rings   light -> near black (a white card becomes #141716)
  borders and outlines                 light -> a dark line
  text                                 dark -> light (ink becomes near white, green stays green)
Colours already dark as a background (the green buttons, the today tile) and light text (white
on green) are kept as they are, and copied too, so the cascade stays app.css's own. Rules written for the dark theme itself ([data-theme] in the
selector) are skipped: app.css's own dark section comes after dark.css, so it has the last word.

Run it after changing app.css:  venv/bin/python dev/dark_theme.py   (test_deploy_files checks
that dark.css is up to date).
"""
from __future__ import annotations

import colorsys
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SRC = HERE / "dashboard" / "static" / "app.css"
OUT = HERE / "dashboard" / "static" / "dark.css"
SCOPE = 'html[data-theme="dark"]'

COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|\bwhite\b")
BG_PROPS = ("background", "background-color", "background-image", "fill", "box-shadow", "caret-color")
LINE_PROPS = ("border", "border-color", "border-top", "border-right", "border-bottom", "border-left",
              "border-top-color", "border-right-color", "border-bottom-color", "border-left-color",
              "outline", "outline-color", "stroke", "text-decoration-color", "column-rule")
TEXT_PROPS = ("color", "-webkit-text-fill-color")


def parse_color(text: str) -> tuple[float, float, float, float] | None:
    text = text.strip().lower()
    if text == "white":
        return 1.0, 1.0, 1.0, 1.0
    if text.startswith("#"):
        h = text[1:]
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h)
        if len(h) not in (6, 8):
            return None
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
        a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
        return r, g, b, a
    parts = re.findall(r"[\d.]+%?", text)
    if len(parts) < 3:
        return None
    try:
        r, g, b = (float(p[:-1]) * 2.55 if p.endswith("%") else float(p) for p in parts[:3])
        a = float(parts[3][:-1]) / 100 if len(parts) > 3 and parts[3].endswith("%") else float(parts[3]) if len(parts) > 3 else 1.0
    except ValueError:
        return None
    return r / 255, g / 255, b / 255, a


def show(r: float, g: float, b: float, a: float) -> str:
    rgb = tuple(max(0, min(255, round(v * 255))) for v in (r, g, b))
    if a >= 0.999:
        return "#%02X%02X%02X" % rgb
    return f"rgba({rgb[0]}, {rgb[1]}, {rgb[2]}, {round(a, 3)})"


def remap(color: str, role: str) -> str:
    """The dark twin of one colour for its role (bg, line, text), or the colour itself."""
    parsed = parse_color(color)
    if parsed is None:
        return color
    r, g, b, a = parsed
    h, light, s = colorsys.rgb_to_hls(r, g, b)
    if role in ("bg", "line") and max(r, g, b) - min(r, g, b) < 0.06 and 0.05 <= h <= 0.2:
        s = 0.0  # the page's creams: darkened they would turn brown, so they go neutral
    if role == "bg":
        if light < 0.6:
            return color
        light, s = 0.08 + (1 - light) * 0.7, s * 0.55
    elif role == "line":
        if light < 0.6:
            return color
        light, s = 0.15 + (1 - light) * 0.5, s * 0.5
    else:  # text
        if light >= 0.5:
            return color
        light = 0.93 - 0.55 * light
    return show(*colorsys.hls_to_rgb(h, light, s), a)


def recolor(value: str, role: str) -> str:
    out, last = [], 0
    for url in re.finditer(r"url\([^)]*\)", value):  # never inside a url(): data: images keep their colours
        out.append(COLOR.sub(lambda m: remap(m.group(0), role), value[last:url.start()]))
        out.append(url.group(0))
        last = url.end()
    out.append(COLOR.sub(lambda m: remap(m.group(0), role), value[last:]))
    return "".join(out)


def role_of(prop: str) -> str | None:
    if prop.startswith("--"):  # a component's own colour variable, by its name
        name = prop.lower()
        if any(word in name for word in ("dark", "night", "ivory")):
            return None  # made for the dark cards (the try-it card, the hire chat's side): right as they are
        if any(word in name for word in ("text", "ink", "mist", "fg")):
            return "text"
        return "line" if "line" in name or "border" in name else "bg"
    if prop in BG_PROPS:
        return "bg"
    if prop in LINE_PROPS:
        return "line"
    if prop in TEXT_PROPS:
        return "text"
    return None


def split_top(text: str, sep: str) -> list[str]:
    """`text` split at `sep` outside brackets and quotes."""
    parts, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def block_end(css: str, start: int) -> int:
    """The index just after the } that closes the { at `start`."""
    depth = 0
    for i in range(start, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    raise ValueError("unbalanced braces in app.css")


def scoped(selector: str) -> str:
    selector = selector.strip()
    if selector.startswith("html"):
        return SCOPE + selector[4:]
    if selector.startswith(":root"):
        return SCOPE + selector[5:]
    return f"{SCOPE} {selector}"


def rules(css: str) -> list[str]:
    """The dark rules for one stretch of app.css (recursing into @media and @supports)."""
    out, i = [], 0
    while True:
        brace = css.find("{", i)
        if brace < 0:
            return out
        prelude = css[i:brace].strip().split(";")[-1].strip()
        end = block_end(css, brace)
        body = css[brace + 1:end - 1]
        i = end
        if prelude.startswith(("@media", "@supports")):
            inner = rules(body)
            if inner:
                out.append(prelude + " {\n" + "\n".join("  " + r for r in inner) + "\n}")
            continue
        if prelude.startswith("@") or "data-theme" in prelude or not prelude:
            continue
        changed = []
        for decl in split_top(body, ";"):
            prop, colon, value = decl.partition(":")
            prop = prop.strip().lower()
            role = role_of(prop) if colon else None
            if role is None:
                continue
            # Every colour, changed or not, in app.css's order: a later light rule that sets a colour
            # already dark (the green pill) must still win over an earlier rule's dark twin.
            changed.append(f"{prop}: {recolor(value.strip(), role)}")
        if changed:
            selectors = ", ".join(scoped(s) for s in split_top(prelude, ",") if s.strip())
            out.append(f"{selectors} {{ " + "; ".join(changed) + "; }")


def build() -> str:
    css = re.sub(r"/\*.*?\*/", "", SRC.read_text(), flags=re.S)
    head = ("/* The dark theme's colours, written by dev/dark_theme.py from app.css: do not edit by hand.\n"
            "   Loaded before app.css, whose own dark section (after it) has the last word. */\n")
    return head + "\n".join(rules(css)) + "\n"


if __name__ == "__main__":
    text = build()
    if "--check" in sys.argv:
        sys.exit(0 if OUT.exists() and OUT.read_text() == text else 1)
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(HERE)}: {text.count(chr(10))} lines")
