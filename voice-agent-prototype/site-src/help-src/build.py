#!/usr/bin/env python3
"""Builds the Callvilo help pages (site-src/public/help/*.html) from help-src/*.body.html, and their PDFs.

    python3 help-src/build.py            # the three HTML pages
    python3 help-src/build.py --pdf      # also the two PDFs (needs google-chrome)

One source for the website and the PDF: the same page, with the print rules in help.css.
"""
import html, re, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "public" / "help"
MARK = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round"><path d="M4 12h2M8 8v8M12 5v14M16 8v8M20 12h0"/></svg>'
CONTACT = ('<p><b>Phone:</b> +91 81255 86960 or +91 79953 27940<br><b>Email:</b> '
           '<a href="mailto:support@callvilo.tech">support@callvilo.tech</a> or '
           '<a href="mailto:callvilo2026@gmail.com">callvilo2026@gmail.com</a></p>')

DOCS = {
    "features": dict(title="Feature guide", kicker="Feature guide",
                     h1="What Callvilo does, <em>in plain words.</em>",
                     lede="Callvilo gives your business an AI employee that answers the phone. This guide explains, without technical words, what it can do and how it helps you. No experience needed.",
                     pdf="callvilo-feature-guide.pdf"),
    "manual": dict(title="User manual", kicker="User manual",
                   h1="How to use Callvilo, <em>step by step.</em>",
                   lede="From signing in to your first live call, and everything you do afterwards. Each step has a picture, so you can follow along on your own screen.",
                   pdf="callvilo-user-manual.pdf"),
}

def toc_of(body):
    items = []
    for m in re.finditer(r'<h([23]) id="([^"]+)"[^>]*>(.*?)</h\1>', body, flags=re.S):
        lvl, id_, text = m.groups()
        text = re.sub(r'<span class="n">(\d+)</span>', r"\1. ", text)
        text = re.sub(r"<[^>]+>", "", text).strip()
        if lvl == "3" and not m.group(0).count('data-toc'):
            continue
        items.append((lvl, id_, text))
    return items

def head(title, extra=""):
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · Callvilo</title>
<meta name="description" content="Callvilo help: what the AI employee does and how to use it, in plain words.">
<link rel="icon" href="favicon.svg"><link rel="stylesheet" href="help.css">{extra}</head><body>
<header class="bar"><div class="bar-in"><a class="brand" href="/"><span class="mark">{MARK}</span>Callvilo</a>
<nav><a href="./">Help home</a><a href="features.html"{{f}}>Feature guide</a><a href="manual.html"{{m}}>User manual</a><a class="go" href="https://app.callvilo.tech/login">Sign in</a></nav></div></header>'''

FOOT = f'''<footer class="site">© 2026 Callvilo · Made in India · <a href="https://app.callvilo.tech/privacy">Privacy</a> · <a href="https://app.callvilo.tech/terms">Terms</a><br>Need help? Call +91 81255 86960 or +91 79953 27940 · <a href="mailto:support@callvilo.tech">support@callvilo.tech</a></footer></body></html>'''

def build_doc(key, meta):
    body = (HERE / f"{key}.body.html").read_text(encoding="utf-8").replace("{{CONTACT}}", CONTACT)
    body = re.sub(r'<ol class="steps" start="(\d+)">', lambda m: f'<ol class="steps s{m.group(1)}">', body)
    toc = toc_of(body)
    side = "".join(f'<a href="#{i}"{" class=\"sub\"" if l=="3" else ""}>{t}</a>' for l, i, t in toc)
    ptoc = "".join(f'<a href="#{i}"{" class=\"sub\"" if l=="3" else ""}>{t}</a>' for l, i, t in toc)
    css = f'<link rel="stylesheet" href="{key}.css">'
    page = head(meta["title"], css).replace("{f}", ' aria-current="page"' if key == "features" else "").replace("{m}", ' aria-current="page"' if key == "manual" else "")
    page += f'''<div class="wrap"><aside class="toc noprint"><b>On this page</b>{side}
<p class="dl"><a href="{meta["pdf"]}" download>⬇ Download as PDF</a></p></aside>
<main>
<section class="cover pc"><div class="kicker">{meta["kicker"]}</div><h1>{meta["h1"]}</h1><p class="lede">{meta["lede"]}</p>
<p class="printonly coverfoot">Callvilo · AI employees that answer the phone, in the languages your customers speak.<br>callvilo.tech · December 2026</p></section>
<nav class="printtoc printonly"><h2 class="nobreak">Contents</h2>{ptoc}</nav>
{body}
<section class="band"><h2>Still stuck? Talk to a person.</h2>{CONTACT}<p>Tell us what you were trying to do and what you saw on screen. A photo of the screen helps.</p></section>
</main></div>''' + FOOT
    (OUT / f"{key}.css").write_text('@page{@bottom-center{content:"Callvilo · %s · page " counter(page)}}\n' % meta["title"], encoding="utf-8")
    (OUT / f"{key}.html").write_text(page, encoding="utf-8")

def build_index():
    body = (HERE / "index.body.html").read_text(encoding="utf-8").replace("{{CONTACT}}", CONTACT)
    page = head("Help").replace("{f}", "").replace("{m}", "")
    page += f'<div class="wrap one"><main class="wide">{body}</main></div>' + FOOT
    (OUT / "index.html").write_text(page, encoding="utf-8")

def pdf(key, meta):
    src = OUT / f"{key}.html"
    dst = OUT / meta["pdf"]
    subprocess.run(["google-chrome", "--headless=new", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
                    "--virtual-time-budget=8000", f"--print-to-pdf={dst}", f"file://{src}"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("pdf", dst.name, dst.stat().st_size // 1024, "KB")

if __name__ == "__main__":
    for k, m in DOCS.items():
        build_doc(k, m)
    build_index()
    print("html built")
    if "--pdf" in sys.argv:
        for k, m in DOCS.items():
            pdf(k, m)
