"""Make an employee's fact store from its business's own documents (voice_agent/ingest.py).

    python ingest.py example            # uses the pages already saved in raw/
    python ingest.py example --fetch    # fetches them again (robots.txt honoured)

Reads EMPLOYEES_DIR/<id>/sources.json (data/private/employees/<id>/ here; never in git):

    {"business": "Example Solar", "website": "https://example.com/",
     "pages": ["https://example.com/", ...],     # optional: the sitemap's pages otherwise
     "pdfs": ["brochure.pdf"],                   # optional, next to sources.json
     "skip_sections": ["testimonial", ...],      # headings whose whole section is left out
     "drop": ["save up to \\\\d+%", ...],           # sentences left out, wherever they are
     "pinned": [{"topic": ..., "text": ..., "source": ...}]}   # given on every turn

and writes facts.json next to it, with ingest_report.txt saying what was kept and dropped.
If facts.json exists already it writes facts.new.json instead, so facts edited on /ops are
never overwritten; --replace overwrites. Read the report and the facts before the agent uses
them: they are what it will tell callers.

Runs on this machine only (the server never fetches anything): copy the employee's folder to
EMPLOYEES_DIR on the server, then set EMPLOYEE=<id> in .env (voice_agent/employee.py).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from voice_agent import ingest
from voice_agent.employee import employees_dir


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("employee", help="the employee's folder name under EMPLOYEES_DIR")
    parser.add_argument("--fetch", action="store_true", help="fetch the pages again instead of using raw/")
    parser.add_argument("--replace", action="store_true", help="overwrite an existing facts.json")
    args = parser.parse_args()

    folder = employees_dir() / args.employee
    try:
        config = json.loads((folder / "sources.json").read_text(encoding="utf-8"))
    except OSError:
        print(f"no {folder / 'sources.json'}", file=sys.stderr)
        return 2
    raw = folder / "raw"
    pages: dict[str, list[str]] = {}
    site = config.get("website")
    if site:
        wanted = config.get("pages")
        if args.fetch:
            print(f"fetching from {site} (robots.txt honoured, one page every {ingest.FETCH_DELAY_S:g} s)")
            fetched = ingest.fetch_site(site, raw, wanted)
            pages.update({url: ingest.html_lines(html) for url, html in fetched.items()})
        else:
            if not wanted:
                print("sources.json lists no pages: run with --fetch to read the sitemap", file=sys.stderr)
                return 2
            for url in wanted:
                cached = raw / f"{ingest.slug(url)}.html"
                if not cached.exists():
                    print(f"no saved copy of {url} ({cached}); run with --fetch", file=sys.stderr)
                    return 2
                pages[url] = ingest.html_lines(cached.read_text(encoding="utf-8", errors="replace"))
    for name in config.get("pdfs", []):
        pages[name] = ingest.pdf_lines(folder / name)
    if not pages:
        print("nothing to read: give a website or pdfs in sources.json", file=sys.stderr)
        return 2

    facts, report = ingest.build_facts(pages, config)
    store = {
        "employee": config["business"],
        "review": f"Made by ingest.py on {date.today():%d %b %Y} from {len(pages)} source(s). Read every fact "
                  f"before the agent uses it: it will say them to callers. See ingest_report.txt.",
        "facts": facts,
    }
    target = folder / ("facts.new.json" if (folder / "facts.json").exists() and not args.replace else "facts.json")
    target.write_text(json.dumps(store, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (folder / "ingest_report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    print("\n".join(line for line in report if not line.startswith("  ")))
    print(f"wrote {target} and {folder / 'ingest_report.txt'}")
    if target.name == "facts.new.json":
        print("facts.json already exists (it may hold edits made on /ops): compare, then rename, or rerun with --replace")
    return 0


if __name__ == "__main__":
    sys.exit(main())
