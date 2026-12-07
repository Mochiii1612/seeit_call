"""A business's own documents -> a fact store for one employee (voice_agent/facts.py).

    lines = html_lines(html)                 # or pdf_lines(path)
    facts, report = build_facts({url: lines, ...}, config)

ingest.py runs it from the command line. The steps:
  1. fetch: the pages listed, or the site's sitemap, honouring robots.txt, one page every
     few seconds, under a generic name (fetch_site); or the text of a PDF (pdf_lines).
  2. text: headings kept as "#" lines, scripts, styles and hidden text dropped (html_lines).
  3. the header, menu and footer every page repeats are dropped (strip_shared).
  4. cut at headings and FAQ questions into passages of a few sentences (sections), keeping
     a stat's number with its label ("500+ Solar Projects").
  5. the owner's choices: whole sections to skip (testimonials, a calculator, a form) and
     sentences to drop (a claim not to repeat), as patterns in sources.json.
  6. the owner's pinned facts are added: they reach the model on every turn.
The result is meant to be read by the owner before the agent uses it: the report says what
was kept and what was dropped, and why.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.error
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

USER_AGENT = "Mozilla/5.0 (compatible; doc-ingest/1.0)"  # generic: names no one
FETCH_DELAY_S = 2.0
MAX_PAGES = 20
MIN_WORDS = 6  # shorter is a label or a button, not a fact
MAX_WORDS = 110  # a longer passage is split at sentence ends: six of them go in every request
SHARED_SHARE = 0.7  # a line on this share of the pages (at least 3 pages) is header, menu or footer

# Lines that are page furniture rather than content: icons, widget labels, buttons, form bits.
JUNK = re.compile(r"""^(?:
    [\W\d_]{1,3}                                   # an icon, a bullet, a lone number
  | [A-Z0-9\s:&·•|/\-?!.,'’]{2,40}                  # SHOUTED WIDGET LABELS (capitals only)
  | .* (?:→|↗|›|‹) \s*                             # a button: "Learn More →"
  | (?i: \#content | \#page | ast-container | \.wpforms.* | ---\s*select\s+choice\s*---
       | learn\s+more | read\s+more | accept\s+&\s+load | submit | translate\s+» | \*
       | this\s+content\s+is\s+blocked.* | your\s+browser\s+does\s+not.*
       | (?:benefit|feature|service|step|stat|card)\s*\d+ )
)$""", re.X)
# A stat's number, on its own line(s) before its label: "500+", "25 MW", or "500" then "+".
NUMBERISH = re.compile(r"^(?:\d[\d,.]*\s*(?:[+%]|mw|kw|gw)?|[+%]|mw|kw|gw)$", re.I)
STAT_MARK = re.compile(r"(?:[+%]|mw|kw|gw)$|^[1-9]\d+[\d,.]*$", re.I)  # not a "01" step or a "1" FAQ number
# A button with no arrow: a few words of call to action, no sentence ("Get a Free Consultation").
BUTTON = re.compile(r"^(?:get|explore|plan|discuss|talk|request|enquire|contact|view|book|call|learn|"
                    r"discover|let's|lets|ask|see|find|start|switch)\b[^.!?]*$", re.I)
LEADING_MARK = re.compile(r"^[^\w₹(\"'“‘]+\s*")  # "✓ ", "- ", "• " before a line
SENTENCES = re.compile(r"(?<=[.!?])\s+")


# ------------------------------------------------------------------------- text


class _Lines(HTMLParser):
    """Text lines of an HTML page: one per block, headings as "#"-prefixed lines."""

    SKIP = {"script", "style", "noscript", "svg", "iframe", "template", "head", "canvas", "video", "audio"}
    HIDDEN = re.compile(r"screen-reader-text|elementor-screen-only|visually-hidden|sr-only")
    BLOCK = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
             "figcaption", "figure", "footer", "form", "header", "hr", "li", "main", "nav", "ol", "p",
             "pre", "section", "table", "td", "th", "tr", "ul", "option", "label", "button", "select",
             "textarea", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self._buffer: list[str] = []
        self._skipping: list[tuple[str, int]] = []  # (tag, nesting) of the hidden element we are in
        self._heading = 0

    def handle_starttag(self, tag, attrs):
        if tag == "br" and self._heading and not self._skipping:
            self._buffer.append(" ")  # a line break inside a heading is part of the heading
            return
        if self._skipping:
            name, depth = self._skipping[-1]
            if tag == name:
                self._skipping[-1] = (name, depth + 1)
            return
        classes = dict(attrs).get("class") or ""
        if tag in self.SKIP or self.HIDDEN.search(classes) or dict(attrs).get("aria-hidden") == "true":
            self._flush()
            self._skipping.append((tag, 1))
            return
        if tag in self.BLOCK:
            self._flush()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading = int(tag[1])

    def handle_endtag(self, tag):
        if self._skipping:
            name, depth = self._skipping[-1]
            if tag == name:
                self._skipping[-1] = (name, depth - 1)
                if depth - 1 == 0:
                    self._skipping.pop()
            return
        if tag in self.BLOCK:
            self._flush()

    def handle_data(self, data):
        if not self._skipping:
            self._buffer.append(data)

    def _flush(self):
        text = " ".join(unicodedata.normalize("NFKC", "".join(self._buffer)).split())
        self._buffer = []
        if text:
            self.lines.append(("#" * self._heading + " " if self._heading else "") + text)
        self._heading = 0

    def close(self):
        super().close()
        self._flush()


def html_lines(html: str) -> list[str]:
    """The page's text, one line per block, headings marked with "#"; a line repeated straight
    after itself (a widget's desktop and mobile copies) is kept once."""
    parser = _Lines()
    parser.feed(html)
    parser.close()
    tidy: list[str] = []
    for line in parser.lines:
        if not tidy or tidy[-1] != line:
            tidy.append(line)
    return tidy


def pdf_lines(path: Path | str) -> list[str]:
    """A PDF's text as lines, paragraphs joined, short title-like paragraphs as headings.

    Uses pdftotext (poppler-utils) when installed, else the pypdf package; neither is needed
    by the agent itself, only where ingest.py runs.
    """
    path = Path(path)
    if shutil.which("pdftotext"):
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"], check=True,
                              capture_output=True, text=True, timeout=120).stdout
    else:
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]
        except ImportError:
            raise RuntimeError("reading a PDF needs pdftotext (apt install poppler-utils) or pypdf") from None
        text = "\n\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    lines: list[str] = []
    for paragraph in re.split(r"\n\s*\n|\f", text):
        rows = [" ".join(unicodedata.normalize("NFKC", row).split()) for row in paragraph.splitlines()]
        rows = [row for row in rows if row]
        # pdftotext puts a heading on the line right above its paragraph, often with no blank
        # line between: a short first line that reads like a title is the paragraph's heading.
        while rows and _title_like(rows[0]) and (len(rows) > 1 or len(rows[0].split()) <= 10):
            lines.append(f"## {rows.pop(0)}")
        if rows:
            lines.append(" ".join(rows))
    return lines


def _title_like(row: str) -> bool:
    return (len(row.split()) <= 8 and row[:1].isupper() and not row.endswith((".", ",", ";", ":", "?", "!"))
            and not NUMBERISH.match(row))


def strip_shared(pages: dict[str, list[str]]) -> tuple[dict[str, list[str]], list[str]]:
    """Each page without the lines most pages repeat (header, menu, footer), and those lines."""
    if len(pages) < 3:
        return pages, []
    need = max(3, math.ceil(SHARED_SHARE * len(pages)))
    seen: dict[str, int] = {}
    for lines in pages.values():
        for line in set(lines):
            seen[line] = seen.get(line, 0) + 1
    shared = {line for line, n in seen.items() if n >= need}
    return ({url: [l for l in lines if l not in shared] for url, lines in pages.items()},
            sorted(shared))


# --------------------------------------------------------------------- passages


@dataclass
class Section:
    topic: str
    body: list[str] = field(default_factory=list)
    level: int = 0


def _is_question(line: str) -> bool:
    return line.rstrip().endswith("?") and 4 <= len(line.split()) <= 25 and not line.startswith("#")


def sections(lines: list[str], skip: list[re.Pattern] = ()) -> tuple[list[Section], list[str]]:
    """The page cut at headings and FAQ questions, and the topics of the sections skipped.

    A skipped heading takes everything under it, down to the next heading of its level or
    higher. A heading with nothing under it before a deeper one names that one too
    ("RESIDENTIAL SOLAR: Power Your Home with Clean Solar Energy"). Number lines right before
    a heading belong to it: "500", "+", "### Solar Projects" is "500+ Solar Projects".
    """
    found: list[Section] = []
    skipped: list[str] = []
    current: Section | None = None
    skip_level = 0  # inside a skipped section of this heading level; 0: not skipping
    numbers: list[str] = []
    prefix: tuple[int, str] | None = None  # an empty heading waiting to name the next deeper one

    def close():
        nonlocal current, prefix
        if current is not None:
            if current.body:
                found.append(current)
                prefix = None
            elif current.level < 7:
                prefix = (current.level, current.topic)
        current = None

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading or _is_question(line):
            level = len(heading.group(1)) if heading else 7
            text = heading.group(2).strip() if heading else line
            if skip_level and level <= skip_level:
                skip_level = 0
            if skip_level:
                continue
            if numbers and heading and any(STAT_MARK.search(n) for n in numbers):
                text = f"{''.join(numbers)} {text}"
            elif not heading:
                text = re.sub(r"^\d{1,2}[.)]?\s+", "", text)  # "1 How does solar work?"
            numbers = []
            if any(p.search(text) for p in skip):  # a skipped FAQ question skips just its answer
                close()
                skipped.append(text)
                skip_level = level
                continue
            close()
            if prefix and prefix[0] < level and level < 7:
                text = f"{prefix[1]}: {text}"
            if prefix and prefix[0] >= level:
                prefix = None
            current = Section(text, level=level)
            continue
        if skip_level:
            continue
        if NUMBERISH.match(line):
            numbers.append(line)
            continue
        numbers = []
        line = LEADING_MARK.sub("", line)
        if not line or JUNK.match(line) or (len(line.split()) <= 6 and BUTTON.match(line)):
            continue
        if current is None:
            current = Section("", level=0)
        current.body.append(line)
    close()
    return found, skipped


def _sentence_text(lines: list[str]) -> str:
    """Body lines as running text: a line with no end punctuation (a bullet) gets a full stop."""
    parts = [line if line.endswith((".", "!", "?", ":", ";")) else f"{line}." for line in lines]
    return " ".join(parts)


def _split(text: str, limit: int = MAX_WORDS) -> list[str]:
    """`text` in pieces of at most `limit` words, cut at sentence ends."""
    pieces, current = [], []
    for sentence in SENTENCES.split(text):
        if current and len(" ".join(current + [sentence]).split()) > limit:
            pieces.append(" ".join(current))
            current = []
        current.append(sentence)
    if current:
        pieces.append(" ".join(current))
    if len(pieces) > 1 and len(pieces[-1].split()) < 20:  # a stub is better kept with its section
        pieces[-2:] = [f"{pieces[-2]} {pieces[-1]}"]
    return pieces


def _id(source: str, text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", urlparse(source).path.lower()).strip("-")[:16] or "home"
    return f"{slug}-{hashlib.sha1(text.encode()).hexdigest()[:5]}"


def build_facts(pages: dict[str, list[str]], config: dict) -> tuple[list[dict], list[str]]:
    """Facts from every page's lines (in order), and a report of what was kept and dropped."""
    skip = [re.compile(p, re.I) for p in config.get("skip_sections", [])]
    drop = [re.compile(p, re.I) for p in config.get("drop", [])]
    pages, shared = strip_shared(pages)
    report = [f"{len(shared)} line(s) found on most pages (header, menu, footer) dropped everywhere"]
    facts: list[dict] = []
    seen: set[str] = set()
    for source, lines in pages.items():
        found, skipped = sections(lines, skip)
        kept_here = 0
        for topic in skipped:
            report.append(f"  skipped section  {source}  {topic!r}")
        for section in found:
            if any(p.search(section.topic) for p in drop):
                report.append(f"  dropped section  {source}  {section.topic!r} (topic matches a drop pattern)")
                continue
            kept: list[str] = []
            for line in section.body:
                sentences = [s for s in SENTENCES.split(line) if s]
                left = [s for s in sentences if not any(p.search(s) for p in drop)]
                for s in sentences:
                    if s not in left:
                        report.append(f"  dropped sentence {source}  {s[:90]!r}")
                if left:
                    kept.append(" ".join(left))
            text = _sentence_text(kept)
            # A stat card says its fact in the heading: "500+ Solar Projects" over four words.
            counted = f"{section.topic} {text}" if re.search(r"\d", section.topic) else text
            if len(counted.split()) < MIN_WORDS:
                continue
            pieces = _split(text)
            for n, piece in enumerate(pieces, 1):
                key = " ".join(piece.lower().split())
                if key in seen:
                    continue
                seen.add(key)
                topic = section.topic or "(untitled)"
                facts.append({"id": _id(source, piece),
                              "topic": topic if len(pieces) == 1 else f"{topic} ({n})",
                              "text": piece, "keywords": [], "source": source})
                kept_here += 1
        report.append(f"{source}: {kept_here} passage(s)")
    for n, pin in enumerate(config.get("pinned", [])):
        facts.insert(n, {"id": f"pinned-{n + 1}", "topic": pin["topic"], "text": pin["text"],
                         "keywords": [], "pinned": True, "source": pin.get("source", "")})
    words = sum(len(f["text"].split()) for f in facts)
    report.append(f"total: {len(facts)} facts ({sum(1 for f in facts if f.get('pinned'))} pinned), {words} words")
    return facts, report


# ------------------------------------------------------------------------ fetch


def _get(url: str, timeout: float = 20.0) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.status, response.read().decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def slug(url: str) -> str:
    """The file name a page is cached under: its path, or "home" for the site's root."""
    return re.sub(r"[^a-z0-9]+", "-", urlparse(url).path.lower()).strip("-") or "home"


def robots_for(site: str, get=_get) -> urllib.robotparser.RobotFileParser:
    robots = urllib.robotparser.RobotFileParser()
    status, text = get(urljoin(site, "/robots.txt"))
    if status in (401, 403):
        robots.disallow_all = True  # the convention: a robots.txt we may not read forbids everything
    elif status == 200:
        robots.parse(text.splitlines())
    else:
        robots.allow_all = True  # none at all: nothing is forbidden
    return robots


def sitemap_pages(site: str, robots_text_sitemaps: list[str] | None = None, get=_get,
                  limit: int = MAX_PAGES) -> list[str]:
    """The site's own pages from its sitemap(s), same host only, at most `limit`."""
    host = urlparse(site).netloc
    queue = list(robots_text_sitemaps or []) or [urljoin(site, "/sitemap.xml")]
    pages: list[str] = []
    seen: set[str] = set()
    while queue and len(pages) < limit:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        status, xml = get(url)
        if status != 200:
            continue
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml):
            if urlparse(loc).netloc != host:
                continue
            if loc.endswith(".xml"):
                queue.append(loc)
            elif loc not in pages:
                pages.append(loc)
    return pages[:limit]


def fetch_site(site: str, raw_dir: Path, pages: list[str] | None = None, *, get=_get,
               delay: float = FETCH_DELAY_S, sleep=time.sleep, log=print) -> dict[str, str]:
    """{url: html} for the pages allowed by robots.txt, each also saved to raw_dir/<slug>.html.
    Without `pages`, the sitemap's. A page robots.txt forbids is not fetched, and is reported."""
    robots = robots_for(site, get)
    if pages is None:
        pages = sitemap_pages(site, robots.site_maps(), get)
    raw_dir.mkdir(parents=True, exist_ok=True)
    fetched: dict[str, str] = {}
    for n, url in enumerate(pages):
        if not robots.can_fetch(USER_AGENT, url):
            log(f"  robots.txt forbids {url}: not fetched")
            continue
        if n:
            sleep(delay)
        status, html = get(url)
        if status != 200 or not html:
            log(f"  {url}: HTTP {status}, skipped")
            continue
        (raw_dir / f"{slug(url)}.html").write_text(html, encoding="utf-8")
        fetched[url] = html
        log(f"  fetched {url} ({len(html) // 1024} KB)")
    return fetched
