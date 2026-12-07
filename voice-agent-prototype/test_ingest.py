"""Checks for ingestion: a business's documents -> facts (voice_agent/ingest.py, ingest.py).
A made-up three-page site with the furniture real ones have; the network is faked, so
nothing is fetched. No API key needed.

    python test_ingest.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from voice_agent import ingest

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


HEADER = """<header><nav><a href="/">Home</a><a href="/about/">About Us</a><a href="/faq/">FAQ</a></nav></header>"""
FOOTER = """<footer><h3>EXAMPLE SOLAR</h3><p>Clean energy since 1999.</p><p>owner@example.test</p>
<p>12 Example Road, Sampletown</p></footer>"""


def page(body: str) -> str:
    return (f"<html><head><title>x</title><style>.a{{}}</style></head><body>{HEADER}"
            f"<script>var tracking = 1;</script>{body}{FOOTER}</body></html>")


SITE = {
    "https://example.test/": page("""
      <h1>Power Your Home<br>With Solar</h1>
      <p>Example Solar designs and installs rooftop solar systems for homes and shops.</p>
      <span class="screen-reader-text">Skip to content</span>
      <div>☀</div><div>500+</div><h3>Solar Projects</h3><p>Delivered to customers.</p>
      <div>01</div><h4>Get in Touch</h4><p>Share your location and electricity needs with our team.</p>
      <div>Benefit 1</div><h3>Lower Bills</h3><p>Save up to 90%</p>
      <a>Get a Free Quote →</a><p>LEFT CONTENT</p>
      <h2>What Our Customers Say</h2><p>"Great team, very happy."</p><h4>Real Customer Name</h4><p>Home Owner</p>
      <h2>Calculate Your Savings</h2><p>Estimated savings ₹1,800 per month</p>
      <h2>Frequently Asked Questions</h2>
      <div>1</div><p>Will solar panels work on cloudy days?</p>
      <p>Solar panels still generate electricity in cloudy weather, but usually less than on sunny days.</p>
      <div>2</div><p>How much does a solar system cost?</p>
      <p>The cost depends on the system capacity and the roof. Contact us for a quotation.</p>
    """),
    "https://example.test/about/": page("""
      <h2>About Example Solar</h2>
      <p>We have 9+ years of experience. We are an engineering company based in Sampletown.</p>
      <h2>Our Services</h2>
      <p>""" + " ".join(f"We offer service number {n} to homes, which is described in this sentence." for n in range(20)) + """</p>
      <p>Get a Free Consultation</p>
    """),
    "https://example.test/faq/": page("""
      <h2>Power Your Home<br>With Solar</h2>
      <p>Example Solar designs and installs rooftop solar systems for homes and shops.</p>
      <h2>Request a Free Quote</h2><label>Full Name</label><label>Phone Number</label>
      <select><option>--- Select Choice ---</option><option>Less than ₹1500</option></select>
    """),
}
CONFIG = {
    "business": "Example Solar",
    "skip_sections": ["what our customers say", "calculate your savings", "request a free quote"],
    "drop": ["save up to \\d+\\s*%", "years of experience", "[\\w.+-]+@[\\w-]+(\\.[\\w-]+)*"],
    "pinned": [{"topic": "Contact", "text": "Office: 12 Example Road, Sampletown.", "source": "the footer"}],
}


def text_and_passages() -> None:
    print("from HTML to passages")
    lines = ingest.html_lines(SITE["https://example.test/"])
    check("headings keep their level; a line break inside one is a space",
          "# Power Your Home With Solar" in lines, lines[:8])
    check("scripts, styles and screen-reader text are gone",
          not any("tracking" in l or "Skip to content" in l or ".a{" in l for l in lines))

    pages = {url: ingest.html_lines(html) for url, html in SITE.items()}
    facts, report = ingest.build_facts(pages, CONFIG)
    by_topic = {f["topic"]: f for f in facts}
    blob = json.dumps(facts, ensure_ascii=False)
    unpinned = json.dumps(facts[1:], ensure_ascii=False)
    check("the menu and footer, on every page, are dropped everywhere",
          not any(w in unpinned for w in ("About Us", "since 1999", "12 Example Road", "EXAMPLE SOLAR")))
    check("a stat keeps its number: '500+ Solar Projects'", "500+ Solar Projects" in by_topic, list(by_topic)[:12])
    check("a step number is not a stat: 'Get in Touch', not '01 Get in Touch'",
          "Get in Touch" in by_topic and "01 Get in Touch" not in by_topic)
    check("an FAQ question is its answer's topic, without its number",
          by_topic.get("Will solar panels work on cloudy days?", {}).get("text", "").startswith("Solar panels still generate"))
    check("skipped sections are gone with everything under them (testimonials, a calculator, a form)",
          not any(w in blob for w in ("Great team", "Real Customer Name", "1,800", "Full Name", "Less than")))
    check("so are the sentences the owner dropped: a claim, a figure, an email address",
          not any(w in blob for w in ("90%", "9+ years", "owner@example.test")))
    check("the rest of a dropped sentence's paragraph stays",
          "We are an engineering company based in Sampletown." in blob)
    check("buttons, icons, widget labels and stubs are not facts",
          not any(w in blob for w in ("Free Quote", "LEFT CONTENT", "Benefit 1", "☀", "Get a Free Consultation")))
    check("a passage the site repeats on two pages is kept once",
          sum("designs and installs rooftop solar" in f["text"] for f in facts) == 1)
    long = [f for f in facts if f["topic"].startswith("Our Services")]
    check(f"a long section is split at sentence ends, each piece at most {ingest.MAX_WORDS} words or so",
          len(long) >= 2 and all(len(f["text"].split()) <= ingest.MAX_WORDS + 20 for f in long)
          and all(f["text"].endswith(".") for f in long), [len(f["text"].split()) for f in long])
    check("the pinned fact comes first, pinned", facts[0]["pinned"] and facts[0]["topic"] == "Contact")
    check("every fact says where it came from", all(f.get("source") for f in facts))
    check("ids are stable: the same text gives the same id",
          [f["id"] for f in facts] == [f["id"] for f in ingest.build_facts(pages, CONFIG)[0]])
    check("the report names what was skipped and dropped, and why",
          any("skipped section" in r and "What Our Customers Say" in r for r in report)
          and any("dropped sentence" in r and "90%" in r for r in report))


def fake_web(robots: str = "User-agent: *\nDisallow: /private/\nSitemap: https://example.test/sitemap_index.xml\n",
             robots_status: int = 200):
    sitemaps = {
        "https://example.test/sitemap_index.xml": "<sitemapindex><sitemap><loc>https://example.test/page-sitemap.xml</loc></sitemap></sitemapindex>",
        "https://example.test/page-sitemap.xml": "<urlset><url><loc>https://example.test/</loc></url>"
                                                 "<url><loc>https://example.test/about/</loc></url>"
                                                 "<url><loc>https://example.test/private/x/</loc></url>"
                                                 "<url><loc>https://elsewhere.test/page/</loc></url></urlset>",
    }
    asked: list[str] = []

    def get(url: str):
        asked.append(url)
        if url.endswith("/robots.txt"):
            return robots_status, robots if robots_status == 200 else ""
        if url in sitemaps:
            return 200, sitemaps[url]
        return (200, SITE[url]) if url in SITE else (404, "")
    return get, asked


def fetching() -> None:
    print("\nfetching, offline")
    get, asked = fake_web()
    sleeps: list[float] = []
    raw = Path(tempfile.mkdtemp(prefix="test_ingest_raw_"))
    fetched = ingest.fetch_site("https://example.test/", raw, get=get, sleep=sleeps.append, log=lambda *_: None)
    check("the sitemap index is followed to the pages; another host's page is left out",
          "https://example.test/about/" in fetched and not any("elsewhere" in u for u in asked))
    check("a page robots.txt disallows is never requested", not any("/private/" in u for u in asked))
    check("one page every few seconds", sleeps and all(s == ingest.FETCH_DELAY_S for s in sleeps))
    check("pages are saved as raw/<slug>.html", (raw / "home.html").exists() and (raw / "about.html").exists())
    get, asked = fake_web(robots_status=403)
    nothing = ingest.fetch_site("https://example.test/", raw, ["https://example.test/"], get=get,
                                sleep=lambda _: None, log=lambda *_: None)
    check("a robots.txt we may not read forbids everything", nothing == {} and asked == ["https://example.test/robots.txt"])
    get, _ = fake_web(robots_status=404)
    some = ingest.fetch_site("https://example.test/", raw, ["https://example.test/about/"], get=get,
                             sleep=lambda _: None, log=lambda *_: None)
    check("no robots.txt at all forbids nothing", list(some) == ["https://example.test/about/"])
    check("the name it fetches under is generic", "doc-ingest" in ingest.USER_AGENT and "trana" not in ingest.USER_AGENT.lower())


def command_line() -> None:
    print("\ningest.py")
    root = Path(tempfile.mkdtemp(prefix="test_ingest_employees_"))
    folder = root / "example"
    (folder / "raw").mkdir(parents=True)
    for url, html in SITE.items():
        (folder / "raw" / f"{ingest.slug(url)}.html").write_text(html, encoding="utf-8")
    (folder / "sources.json").write_text(json.dumps({**CONFIG, "website": "https://example.test/", "pages": list(SITE)}))
    env = {**os.environ, "EMPLOYEES_DIR": str(root)}
    run = lambda *args: subprocess.run([sys.executable, "ingest.py", "example", *args], env=env,
                                       capture_output=True, text=True, timeout=60)
    first = run()
    store = json.loads((folder / "facts.json").read_text(encoding="utf-8")) if (folder / "facts.json").exists() else {}
    check("writes facts.json from the saved pages, without the network, with a note to review it",
          first.returncode == 0 and store.get("employee") == "Example Solar" and len(store.get("facts", [])) > 5
          and "Read every fact" in store.get("review", ""), first.stderr[-300:])
    check("and the report", (folder / "ingest_report.txt").exists())
    (folder / "facts.json").write_text(json.dumps({**store, "facts": store["facts"][:1]}))  # "edited on /ops"
    second = run()
    check("a second run never overwrites facts.json: it writes facts.new.json",
          second.returncode == 0 and (folder / "facts.new.json").exists()
          and len(json.loads((folder / "facts.json").read_text())["facts"]) == 1)
    third = run("--replace")
    check("--replace overwrites it", third.returncode == 0 and len(json.loads((folder / "facts.json").read_text())["facts"]) > 1)
    (folder / "raw" / "about.html").unlink()
    missing = run()
    check("a page with no saved copy: says to use --fetch, and writes nothing",
          missing.returncode == 2 and "--fetch" in missing.stderr)


def tiny_pdf(blocks: list[str]) -> bytes:
    """A one-page PDF with these blocks of text, a clear gap between them as in a brochure,
    written by hand (no PDF library needed)."""
    text = "BT /F1 12 Tf 72 720 Td " + " 0 -40 Td ".join(f"({b}) Tj" for b in blocks) + " ET"
    stream = zlib.compress(text.encode("latin-1"))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def pdfs() -> None:
    print("\na PDF")
    if not shutil.which("pdftotext"):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            print("  skip neither pdftotext nor pypdf is installed here (only ingest.py's machine needs one)")
            return
    path = Path(tempfile.mkdtemp(prefix="test_ingest_pdf_")) / "brochure.pdf"
    path.write_bytes(tiny_pdf(["Our Rooftop Systems", "We install rooftop solar systems for homes and small shops in Sampletown."]))
    lines = ingest.pdf_lines(path)
    check("its text comes out, a short title-like line as a heading",
          any(l.startswith("## ") and "Rooftop Systems" in l for l in lines)
          and any("install rooftop solar systems" in l for l in lines), lines)
    facts, _ = ingest.build_facts({"brochure.pdf": lines}, {"business": "Example Solar"})
    check("and becomes a fact under that heading",
          any(f["topic"] == "Our Rooftop Systems" and "Sampletown" in f["text"] for f in facts), facts)


def main() -> None:
    text_and_passages()
    fetching()
    command_line()
    pdfs()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
