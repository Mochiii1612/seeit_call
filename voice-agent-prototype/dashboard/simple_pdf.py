"""A plain PDF of headings and paragraphs, with no library: the Pipeline's sample brochure (dashboard/pipeline_whatsapp.py)
until the business uploads its own. A4 pages, Helvetica, words wrapped; text outside Latin-1 (Telugu) becomes "?",
so the sample is written in English.

    data = simple_pdf.document("MayInKrish", [("h", "Courses"), ("p", "Full Stack Java ..."), ("li", "...")])
"""

from __future__ import annotations

WIDTH, HEIGHT = 595, 842  # A4 in points
MARGIN = 56
SIZES = {"title": 22, "h": 14, "p": 11, "li": 11, "small": 9}
LEADING = 1.35
# Helvetica's widths (per 1000 units) for the printable ASCII characters, from the standard AFM.
_W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556, 556,
      556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667,
      556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556,
      556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722,
      500, 500, 500, 334, 260, 334, 584]


def _latin(text: str) -> str:
    text = (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u20b9", "Rs ").replace("\u2022", "-")
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)


def _width(text: str, size: float) -> float:
    return sum(_W[ord(c) - 32] for c in text) * size / 1000


def _wrap(text: str, size: float, width: float) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if _width(trial, size) <= width or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines or [""]


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def document(title: str, blocks: list[tuple[str, str]], footer: str = "") -> bytes:
    """A PDF: the title, then each (kind, text) block: "h" a heading, "p" a paragraph, "li" a bullet, "small"."""
    pages: list[list[str]] = [[]]
    y = HEIGHT - MARGIN

    def put(text: str, size: float, bold: bool, x: float) -> None:
        nonlocal y
        step = size * LEADING
        if y - step < MARGIN + 20:
            pages.append([])
            y = HEIGHT - MARGIN
        y -= step
        font = "F2" if bold else "F1"
        pages[-1].append(f"BT /{font} {size} Tf {x:.1f} {y:.1f} Td ({_escape(text)}) Tj ET")

    for line in _wrap(_latin(title), SIZES["title"], WIDTH - 2 * MARGIN):
        put(line, SIZES["title"], True, MARGIN)
    y -= 8
    for kind, text in blocks:
        size = SIZES.get(kind, 11)
        if kind == "h":
            y -= 10
        indent = 14 if kind == "li" else 0
        lines = _wrap(_latin(text), size, WIDTH - 2 * MARGIN - indent)
        for n, line in enumerate(lines):
            if kind == "li" and n == 0:
                put("-  " + line, size, False, MARGIN)
            else:
                put(line, size, kind == "h", MARGIN + indent + (9 if kind == "li" else 0))
        y -= 4
    footer = _latin(footer)

    objects: list[bytes] = []

    def add(body: str | bytes) -> int:
        objects.append(body.encode("latin-1") if isinstance(body, str) else body)
        return len(objects)

    catalog = add("")  # filled in below
    tree = add("")
    regular = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    bold = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    kids = []
    for n, ops in enumerate(pages, start=1):
        if footer:
            ops = ops + [f"BT /F1 8 Tf {MARGIN} 30 Td ({_escape(footer)}  -  page {n} of {len(pages)}) Tj ET"]
        stream = "\n".join(ops).encode("latin-1")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(f"<< /Type /Page /Parent {tree} 0 R /MediaBox [0 0 {WIDTH} {HEIGHT}] /Contents {content} 0 R"
                        f" /Resources << /Font << /F1 {regular} 0 R /F2 {bold} 0 R >> >> >>"))
    objects[catalog - 1] = f"<< /Type /Catalog /Pages {tree} 0 R >>".encode()
    objects[tree - 1] = (f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>").encode()

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref)
    return bytes(out)
