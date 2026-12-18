"""What an employee knows: reading the business's website or a file into passages, which the
assistant (dashboard/assistant.py) turns into facts for the owner to tick, edit and add to.

    pages = read_site("examplesolar.in")               # {url: html}, robots.txt honoured
    passages = site_passages(pages)                    # [{"text", "source": "From: About page"}]
    passages = file_passages("brochure.pdf", data)     # PDF, Word (.docx) or plain text

The dashboard runs on the server, so what it fetches is chosen by whoever types the address.
fetch() therefore only goes out to the public internet:
  - http or https, on port 80 or 443 only;
  - the name is looked up once, every address it has must be public (not this machine, not a
    private network, not link-local or reserved), and the connection is made to that address
    (so a name that changes its answer between the check and the connection gets nowhere);
  - each redirect is checked the same way, at most MAX_REDIRECTS;
  - at most MAX_PAGE_BYTES a page, MAX_PAGES pages, FETCH_DELAY_S between them, and robots.txt
    is honoured, under a generic name.
The passages are cut by voice_agent/ingest.py, as for the files-based employees.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import subprocess
import tempfile
import time
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from voice_agent import ingest

MAX_PAGES = 8
MAX_PAGE_BYTES = 2_000_000
MAX_REDIRECTS = 4
FETCH_DELAY_S = 1.0
TIMEOUT_S = 15
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024
FILE_KINDS = {".pdf": "PDF", ".docx": "Word", ".txt": "text", ".md": "text"}
USER_AGENT = ingest.USER_AGENT


class ReadError(RuntimeError):
    """Why a website or file could not be read, in words for the owner."""


# ------------------------------------------------------------------ fetching, public internet only


# What owners type for "Do you have a website?" when they have none (18 Dec 2026: an answer that was
# not a web address sent the whole hire form back with an error). With no dot in it, any of these words,
# or these phrases, means no website. app.js has the same list for the hire chat (NO_SITE).
NO_SITE_WORDS = {"no", "nope", "none", "nil", "na", "n/a", "nothing", "nahi", "nahin", "nai", "ledu", "illa", "illai",
                 "లేదు", "లేవు", "नहीं", "नही", "இல்லை", "ಇಲ್ಲ", "ഇല്ല"}
NO_SITE_PHRASES = ("don't have", "dont have", "do not have", "not yet", "no website", "not available")


def means_no_site(typed: str) -> bool:
    """True when the owner's answer to "Do you have a website?" means they have none ("no", "లేదు",
    "we don't have one"), not a web address."""
    text = (typed or "").strip().lower()
    if not text or "." in text.rstrip(".!"):
        return False
    words = set(re.findall(r"[^\s,!?।.]+", text))
    return bool(words & NO_SITE_WORDS) or any(p in text for p in NO_SITE_PHRASES)


def site_url(typed: str) -> str:
    """The site's root as https://host/ from what the owner typed ("examplesolar.in",
    "www.examplesolar.in/about"); ReadError if it is not a web address."""
    typed = (typed or "").strip()
    if not re.match(r"^https?://", typed, re.I):
        typed = "https://" + typed
    parts = urlsplit(typed)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() not in ("http", "https") or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
        raise ReadError("That doesn't look like a website address. Try something like yourbusiness.in.")
    if re.fullmatch(r"[0-9.]+", host):
        raise ReadError("Use the website's name, like yourbusiness.in, not a numeric address.")
    if parts.port not in (None, 80, 443) or parts.username or parts.password:
        raise ReadError("Use the website's ordinary address, with no port or password in it.")
    return f"{parts.scheme.lower()}://{host}/"


def public_address(host: str, port: int) -> str:
    """One of `host`'s addresses, if every one of them is public; ReadError otherwise."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ReadError(f"Couldn't find {host}. Check the address.") from None
    addresses = {info[4][0] for info in infos}
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
            raise ReadError(f"{host} isn't a public website.")
    if not addresses:
        raise ReadError(f"Couldn't find {host}. Check the address.")
    return sorted(addresses)[0]


class _Pinned(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedTLS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _one(url: str, resolve=public_address) -> tuple[int, str, str]:
    """(status, body, Location) of one GET, to a public address only."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or (443 if scheme == "https" else 80)
    if scheme not in ("http", "https") or port not in (80, 443) or not parts.hostname:
        raise ReadError("Only ordinary web pages can be read.")
    address = resolve(parts.hostname, port)
    conn = (_PinnedTLS if scheme == "https" else _Pinned)(parts.hostname, port, address, TIMEOUT_S)
    try:
        conn.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                     headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain,*/*;q=0.5"})
        response = conn.getresponse()
        body = response.read(MAX_PAGE_BYTES + 1)
        if len(body) > MAX_PAGE_BYTES:
            body = body[:MAX_PAGE_BYTES]
        charset = response.headers.get_content_charset() or "utf-8"
        return response.status, body.decode(charset, errors="replace"), response.headers.get("Location", "")
    finally:
        conn.close()


def fetch(url: str, resolve=public_address) -> tuple[int, str]:
    """(status, text) of `url`, following redirects that stay on the public internet. A page
    that cannot be reached is (0, "")."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            status, text, location = _one(url, resolve)
        except ReadError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError, ValueError):
            return 0, ""
        if status in (301, 302, 303, 307, 308) and location:
            url = urljoin(url, location)
            continue
        return status, text
    return 0, ""


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
                self.links.append(href)


def same_site_links(html: str, base: str, limit: int) -> list[str]:
    """The page's links to other pages of the same site, in order, without files and anchors."""
    parser = _Links()
    parser.feed(html)
    host = urlsplit(base).hostname
    found: list[str] = []
    for href in parser.links:
        url = urljoin(base, href).split("#")[0]
        parts = urlsplit(url)
        if parts.hostname != host or parts.scheme not in ("http", "https"):
            continue
        if re.search(r"\.(?:jpe?g|png|gif|webp|svg|pdf|zip|mp4|mp3|docx?|xlsx?)$", parts.path, re.I):
            continue
        if url not in found:
            found.append(url)
        if len(found) >= limit:
            break
    return found


def read_site(typed: str, get=fetch, sleep=time.sleep) -> dict[str, str]:
    """{url: html} of up to MAX_PAGES of the site's pages: its sitemap's, else the home page and
    the pages it links to. robots.txt is honoured. ReadError if nothing could be read."""
    site = site_url(typed)
    robots = ingest.robots_for(site, get)
    pages = ingest.sitemap_pages(site, robots.site_maps(), get, limit=MAX_PAGES)
    fetched: dict[str, str] = {}
    if not pages:
        if not robots.can_fetch(USER_AGENT, site):
            raise ReadError("The website asks not to be read by tools like this one (robots.txt).")
        status, html = get(site)
        if status != 200 or not html:
            raise ReadError("Couldn't open the website. Check the address, or upload a brochure instead.")
        fetched[site] = html
        pages = same_site_links(html, site, MAX_PAGES * 3)
    for url in pages:
        if len(fetched) >= MAX_PAGES:
            break
        if url in fetched or not robots.can_fetch(USER_AGENT, url):
            continue
        if fetched:
            sleep(FETCH_DELAY_S)
        status, html = get(url)
        if status == 200 and html:
            fetched[url] = html
    if not fetched:
        raise ReadError("Couldn't read any page of the website. Upload a brochure instead.")
    return fetched


class _Title(HTMLParser):
    """A page's <title> and its og:site_name / application-name, if it has them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title, self.site_name, self._in_title = "", "", False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and not self.title:
            self._in_title = True
        elif tag == "meta" and not self.site_name and (
                a.get("property", "").lower() == "og:site_name" or a.get("name", "").lower() == "application-name"):
            self.site_name = a.get("content", "")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


# "Power Astra Solar | Rooftop solar in Nellore": the business is before the first separator.
_TITLE_SEPARATOR = re.compile(r"\s+[|\-\u2013\u2014:\u2022\u00b7\u00bb]\s+|\s*\|\s*|:\s+")
_GENERIC = {"home", "home page", "homepage", "welcome", "index", "official website", "official site"}
TITLE_CHARS = 80


def site_title(pages: dict[str, str], site: str = "") -> str:
    """The business's name as its website gives it, for the employee's business name: the
    home page's og:site_name, else its <title> up to the first separator, skipping "Home" and
    the like; "" when there is neither. The home page is `site`'s, else the shortest URL read."""
    if not pages:
        return ""
    home = pages.get(site) or pages[min(pages, key=lambda u: (len(urlsplit(u).path.strip("/")), len(u)))]
    parser = _Title()
    try:
        parser.feed(home[:200_000])
    except Exception:  # noqa: BLE001 - a page too broken to parse has no title for us
        return ""
    for text in (parser.site_name, parser.title):
        for part in _TITLE_SEPARATOR.split(" ".join(text.split())):
            part = part.strip(" .")
            if len(part) >= 2 and part.lower() not in _GENERIC:
                return part[:TITLE_CHARS].strip()
    return ""


def page_label(url: str) -> str:
    """"From: About us page" for https://example.in/about-us/, "From: Home page" for the root."""
    path = urlsplit(url).path.strip("/").split("/")[-1] if urlsplit(url).path.strip("/") else ""
    path = re.sub(r"\.(?:html?|php|aspx?)$", "", path)
    words = re.sub(r"[-_]+", " ", path).strip()
    return f"From: {words[:1].upper() + words[1:]} page" if words else "From: Home page"


def site_passages(pages: dict[str, str]) -> list[dict]:
    lines = {url: ingest.html_lines(html) for url, html in pages.items()}
    found, _report = ingest.build_facts(lines, {})
    return [{"text": f["text"], "source": page_label(f["source"])} for f in found]


# ------------------------------------------------------------------ files


def _docx_lines(data: bytes) -> list[str]:
    """A Word file's paragraphs, headings as "## " lines; the standard library only."""
    import io
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise ReadError("That Word file is too big to read.")
            xml = z.read(info)
    except (zipfile.BadZipFile, KeyError):
        raise ReadError("That doesn't look like a Word (.docx) file.") from None
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        raise ReadError("That Word file couldn't be read.") from None
    lines = []
    for paragraph in root.iter(f"{w}p"):
        text = "".join(t.text or "" for t in paragraph.iter(f"{w}t")).strip()
        if not text:
            continue
        style = paragraph.find(f"{w}pPr/{w}pStyle")
        heading = style is not None and "heading" in (style.get(f"{w}val") or "").lower()
        lines.append(f"## {text}" if heading else text)
    return lines


def _pdf_lines(data: bytes) -> list[str]:
    if not data.startswith(b"%PDF"):
        raise ReadError("That doesn't look like a PDF.")
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            return ingest.pdf_lines(tmp.name)
        except RuntimeError:
            raise ReadError("PDFs can't be read on this server yet. Upload a Word file, or add the facts yourself.") \
                from None
        except (subprocess.SubprocessError, OSError, ValueError):
            raise ReadError("That PDF couldn't be read. If it is a scan, add the facts yourself.") from None


def file_lines(filename: str, data: bytes) -> list[str]:
    """An uploaded file's text as lines (headings as "## " lines in a PDF or Word file); ReadError
    if it is not one we read."""
    suffix = Path(filename or "").suffix.lower()
    if suffix not in FILE_KINDS:
        raise ReadError("Upload a PDF, a Word (.docx) file or a text file. Photos can't be read yet.")
    if len(data) > MAX_FILE_BYTES:
        raise ReadError("That file is over 20 MB.")
    if not data:
        raise ReadError("That file is empty.")
    if suffix == ".pdf":
        return _pdf_lines(data)
    if suffix == ".docx":
        return _docx_lines(data)
    lines = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = re.sub(r"\*\*|__|`", "", line).strip()  # Markdown's bold and code marks
        heading = re.match(r"#{1,6}\s+(.+)", line)
        if heading:
            line = "## " + heading.group(1).strip().rstrip("#").strip()
        if line.strip("#").strip():
            lines.append(line)
    return lines


def file_passages(filename: str, data: bytes, lines: list[str] | None = None) -> list[dict]:
    """The passages in an uploaded file (or in its `lines`, read already); ReadError if it is not
    one we read, or has nothing to use."""
    lines = file_lines(filename, data) if lines is None else lines
    found, _report = ingest.build_facts({filename: lines}, {})
    label = f"From: {Path(filename).name[:80]}"
    passages = [{"text": f["text"], "source": label} for f in found]
    if not passages:
        raise ReadError("Found no sentences to use in that file. If it is a scan or photos, add the facts yourself.")
    return passages
