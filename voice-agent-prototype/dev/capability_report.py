"""Prints the capability registry as Markdown, with the checks the tests make, for a review:

    venv/bin/python dev/capability_report.py > capability_registry.md

Every number comes from the registry and from the source (voice_agent/capabilities/scan.py), never from memory.
"""
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SARVAM_API_KEY", "x")
os.environ.setdefault("GROQ_API_KEY", "y")
os.environ.setdefault("CARTESIA_API_KEY", "z")

from voice_agent import capabilities as caps  # noqa: E402
from voice_agent.capabilities import CATEGORY_TITLES, PERMISSIONS, handlers_of, scan  # noqa: E402

out = []
w = out.append
w("# Callvilo capability registry\n")
w(f"{len(caps.ENTRIES)} capabilities in {len(caps.CATEGORIES)} kinds. Generated from `voice_agent/capabilities/` and checked against the source by `test_capabilities.py`.\n")
w("| Kind | Entries |\n|---|---|")
for key, entries in caps.by_category().items():
    w(f"| {CATEGORY_TITLES[key]} | {len(entries)} |")
kinds = Counter(h.split(":", 1)[0] for c in caps.ENTRIES for h in c.handlers)
w("\nHandlers by kind: " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())) + ".")
code = scan.routes()
w(f"\nThe source has {len(code)} routes and websockets, {len(scan.task_names())} named tasks, {len(scan.sql_objects()[0])} SQL functions, {len(scan.sql_objects()[1])} triggers and "
  f"{len(scan.audited_action_names())} audited action names. Every mutating route and websocket, task, SQL function, trigger and audited name is named by an entry "
  "or excluded with a reason (coverage.py); a page that only shows something (a GET) is not an action.\n")
for key, entries in caps.by_category().items():
    w(f"\n## {CATEGORY_TITLES[key]} ({len(entries)})\n")
    w(caps.CATEGORY_BLURBS[key] + "\n")
    w("| Id | Name | Started by | Runs in | How | Who may start it | Recorded today | Handlers |\n|---|---|---|---|---|---|---|---|")
    for c in entries:
        perm = PERMISSIONS[c.permission].split(":")[0] + ("" if c.permission_basis == "not applicable" else f" ({c.permission_basis})")
        hs = "<br>".join(f"`{h}`" for h in c.handlers[:4]) + (f"<br>+{len(c.handlers) - 4} more" if len(c.handlers) > 4 else "")
        w(f"| `{c.id}` | {c.name} | {c.initiated_by} | {c.executed_by} | {c.execution} | {perm} | {c.tracking.split(';')[0]} | {hs} |")
print("\n".join(out))
