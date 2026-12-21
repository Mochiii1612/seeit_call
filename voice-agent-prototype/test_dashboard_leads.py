"""The dashboard's Phase 2 pages: Leads (counts, search, outcome filter, CSV), a Conversation
(transcript with interruptions, summary, details, mark done, the recording mixed on demand)
and Activity, for its owner. Drives the real app over HTTP against a throwaway database, with
calls written the way the agent writes them (voice_agent/call_records.py). Needs the laptop's
Postgres (dev/compose.yaml). No network, no API key.

    python test_dashboard_leads.py
"""

import re
import asyncio
import csv
import io
import json
import os
import sys
import tempfile
import time
import uuid
import warnings
import wave
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import numpy as np
import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import import_employee, leads, recording  # noqa: E402
from dashboard.leads import mask, when  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_cost, call_records  # noqa: E402
from voice_agent.call_records import record_from  # noqa: E402

failures = 0
NUMBER = "+918000000001"
RATE = 8000


CALLBACKS: dict = {}  # call id -> the callback time main() gave it
RATES = {"as_of": "2026-12-01", "usd_to_inr": 90,  # the Conversation page's cost, with round numbers
         "line": {"vobiz": {"rupees_per_minute": 0.5, "increment_s": 60}},
         "stt": {"sarvam:saaras:v4": {"rupees_per_minute": 0.6}},
         "tts": {"sarvam:bulbul:v3": {"rupees_per_1k_characters": 3.0}},
         "llm": {"sarvam:qwen38-27b": {"rupees_per_1m_input": 18, "rupees_per_1m_cached": 5, "rupees_per_1m_output": 230}}}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def call(cid: str, caller: str, minutes_ago: float, turns: list, details: dict, checks: dict | None = None) -> dict:
    t0 = time.time() - minutes_ago * 60
    return {"id": cid, "caller": caller, "callee": NUMBER, "started": t0, "ended": t0 + 95,
            "turns": [{**t, "at": t0 + t.get("at", 0)} for t in turns],
            "details": [{"key": k, "label": k, "value": v, "check": (checks or {}).get(k, "")}
                        for k, v in details.items()]}


CALLS = [
    (call("CALL-ANIL", "+919800000567", 30, [
        {"at": 6, "transcript": "Can I put panels on my terrace", "language": "en", "reply": "Sure. What is your bill?"},
        {"at": 14, "transcript": "Do you give a warranty on inverters?", "language": "en",
         "reply": "I don't have that information.", "guards": ["said it doesn't have that fact"]},
        {"at": 25, "transcript": "Saturday morning works", "language": "en", "reply": "Good, then Saturday …",
         "interrupted": True},
        {"at": 33, "transcript": "Anil Rao, Lake View Colony", "language": "en", "reply": "Thank you Anil."}],
        {"name": "Anil Rao", "locality": "Lake View Colony", "monthly_bill": "1,900 rupees"},
        {"name": "confirmed", "locality": "confirmed"}),
     "Asked about panels for the terrace; agreed to a site survey on Saturday morning.", "booked", "vobiz/r1"),
    (call("CALL-MEENA", "+919900000031", 90, [{"at": 5, "transcript": "Call me back later", "language": "te",
                                                 "reply": "Okay."}], {"name": "Meena", "locality": "Station Road"},
                {"name": "corrected", "locality": "unconfirmed"}),
     "Asked for a call back in the evening.", "call_back", ""),
    (call("CALL-FORMULA", "+917000000552", 200, [{"at": 5, "transcript": "Just asking the price", "language": "hi",
                                                   "reply": "Okay."}], {"name": "=HYPERLINK(\"x\")"},
                {"name": "confirmed"}),  # only asking: a lead because the name was confirmed
     "Asked the price only.", "just_asking", ""),
    (call("CALL-SILENT", "+919000000000", 300, [], {}), "", "", ""),
    # Not interested, and the name it heard was never confirmed: a conversation, not a lead.
    (call("CALL-NOPE", "+919000000077", 20, [{"at": 5, "transcript": "Not interested, cut the call", "language": "en",
                                                "reply": "(cached goodbye clip)"}], {"name": "Rvai"},
          {"name": "unconfirmed"}), "Said they were not interested.", "not_interested", ""),
]


def recordings(root: Path) -> None:
    """recordings/vobiz/r1_*: the caller talking for 3 s, the agent's two replies at 1 s and 2.5 s,
    the first cut short at 2.5 s by the second (a barge-in clear)."""
    (root / "vobiz").mkdir(parents=True)
    caller = np.full(3 * RATE, 1000, "<i2")
    agent = np.concatenate([np.full(2 * RATE, 2000, "<i2"), np.full(RATE, 3000, "<i2")])
    for suffix, pcm in (("in", caller), ("out", agent)):
        with wave.open(str(root / "vobiz" / f"r1_{suffix}.wav"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
            w.writeframes(pcm.tobytes())
    (root / "vobiz" / "r1_timeline.json").write_text(json.dumps(
        {"rate": RATE, "in_starts_at": 0.5, "out": [[0, 1.5], [2 * RATE * 2, 3.0]]}))


def mixing(root: Path) -> None:
    print("the recording, mixed on demand")
    wav = recording.mixed(root, "vobiz/r1")
    with wave.open(io.BytesIO(wav)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    at = lambda s: int(pcm[int(s * RATE)])  # noqa: E731
    check("before the agent speaks: the caller alone", at(0.5) == 1000, at(0.5))
    check("the agent's first reply 1 s into the caller's audio, mixed with it", at(1.2) == 3000, at(1.2))
    check("cut where its second reply starts (2.5 s), which then plays", at(2.6) == 4000, at(2.6))
    check("and runs past the caller's audio", len(pcm) == int(3.5 * RATE) and at(3.2) == 3000, len(pcm))
    for stem in ("../etc/passwd", "vobiz/../../x", "other/r1", "vobiz/a/b", "", "vobiz/r1\x00"):
        check(f"a stem like {stem!r} is refused", recording.files(root, stem) is None)
    check("a call with no timeline has no recording", recording.mixed(root, "vobiz/missing") is None)

    print("\nwhere each turn begins in the recording (the player lights the one being heard)")
    starts, spans = recording.agent_spans(root, "vobiz/r1")
    check("the agent's audio: 1.5-3.0 s (cut where the next began), then 3.0-4.0 s",
          starts == 0.5 and spans == [(1.5, 3.0), (3.0, 4.0)], (starts, spans))
    check("no timeline: none", recording.agent_spans(root, "vobiz/missing") == (0.0, []))
    turns = [{"speaker": "agent", "at_ms": 1400}, {"speaker": "caller", "at_ms": 5200},
             {"speaker": "agent", "at_ms": 3100}, {"speaker": "caller", "at_ms": 14000}]
    got = leads.play_starts(turns, starts, spans)
    check("an agent turn at its audio, in seconds of the recording (1.5 - 0.5)", got[0] == 1.0, got)
    check("a caller turn where the agent's audio before it ended (3.0 - 0.5), not at its final", got[1] == 2.5, got)
    check("never earlier than the turn before", got[2] >= got[1], got)
    check("at most CALLER_MAX_S before its final", got[3] == 14.0 - leads.CALLER_MAX_S - 0.5, got)
    got = leads.play_starts([{"speaker": "agent", "at_ms": 0}, {"speaker": "caller", "at_ms": 6000}])
    check("no timeline: a caller turn CALLER_GUESS_S before its final", got == [0.0, 6.0 - leads.CALLER_GUESS_S], got)


def pages(urls, root: Path, ids: dict) -> None:
    sender = FakeSender()
    def app():
        return create_app(settings(urls.dashboard, RECORDINGS_DIR=str(root)), sender=sender)
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("UPDATE users SET phone = '+919800000001' WHERE id = %s", (ids["user_id"],))
        viewer = admin.execute("INSERT INTO users (phone) VALUES ('+919800000002') RETURNING id").fetchone()[0]
        admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')",
                      (ids["workspace_id"], viewer))
        call_ids = {r[0]: r[1] for r in admin.execute("SELECT provider_call_id, id FROM calls")}
        # A voice as production's employees have it (18 Dec 2026: the lists' pictures crashed on it).
        admin.execute("""UPDATE employees SET voice = '{"speaker": "pavan", "backend": "cartesia"}' """
                      "WHERE workspace_id = %s", (ids["workspace_id"],))
        # What CALL-ANIL used, as the agent writes it (voice_agent/call_records.py), priced by RATES below.
        admin.execute(
            "INSERT INTO usage_log (workspace_id, call_id, kind, model, input_tokens, cached_tokens, output_tokens,"
            " characters, audio_seconds, billed_minutes, estimated, ok) VALUES"
            " (%(ws)s, %(c)s, 'call_line', 'vobiz', 0, 0, 0, 0, 0, 2, false, true),"
            " (%(ws)s, %(c)s, 'call_stt', 'sarvam:saaras:v4', 0, 0, 0, 0, 95, 0, false, true),"
            " (%(ws)s, %(c)s, 'call_tts', 'sarvam:bulbul:v3', 0, 0, 0, 600, 0, 0, false, true),"
            " (%(ws)s, %(c)s, 'call_llm', 'sarvam:qwen38-27b', 12000, 4000, 300, 0, 0, 0, true, true),"
            " (%(ws)s, %(c)s, 'call_details', 'sarvam:qwen38-27b', 600, 0, 80, 0, 0, 0, false, true)",
            {"ws": ids["workspace_id"], "c": call_ids["CALL-ANIL"]})
        # And what it was charged, as the agent writes it with CREDITS on.
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, note, actor)"
                      " VALUES (%s, 'call_charge', -792, %s, 'Call, 1 min 35 s, standard voice at ₹5 a minute', 'agent')",
                      (ids["workspace_id"], call_ids["CALL-ANIL"]))
    rates = root / "rates.json"
    rates.write_text(json.dumps(RATES))
    call_cost.RATES_FILE = rates
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000001")
        owner = dict(client.cookies)

        print("\nLeads")
        r = client.get("/leads")
        text = r.text
        check("the pages with the employee's picture open with a real voice setting (its own face)", r.status_code == 200
              and client.get("/calendar").status_code == 200
              and client.get(f"/conversations/{call_ids['CALL-ANIL']}").status_code == 200
              and client.get("/conversations").status_code == 200, r.status_code)
        check("the page, under Leads in the sidebar", r.status_code == 200 and 'href="/leads" aria-current="page"' in text)
        check("a lead for each caller who spoke, newest first (no lead for the silent call)",
              text.index("Anil Rao") < text.index("Meena") < text.index("=HYPERLINK") and "+91 90" not in text)
        listed = text.split('class="lp-table"')[1].split("</table>")[0]
        check("phone numbers masked in the list", "+91 98•••567" in listed and "+919800000567" not in listed)
        check("the Location column from the employee's place field, its money field beside the lead",
              ">Location<" in text and "Lake View Colony" in text and "₹1,900 / month" in text)
        check("the cards: 3 leads, 1 needing follow-up, 1 booked, 3 new this week",
              [s.split("</span>")[0] for s in text.split('class="kpi-value">')[1:]] == ["3", "1", "1", "3"])
        check("each card opens the leads it counts", 'href="/leads?stage=follow"' in text
              and 'href="/leads?stage=booked"' in text and 'href="/leads?stage=new"' in text)
        rows_of = lambda page: page.count("data-row-href=")
        stage = lambda k: client.get("/leads", params={"stage": k}).text
        check("  and so do the stage tabs: Follow-up, Booked, New, Closed",
              rows_of(stage("follow")) == 1 and "Meena" in stage("follow") and rows_of(stage("booked")) == 1
              and "Anil Rao" in stage("booked") and rows_of(stage("new")) == 3 and "No leads match" in stage("closed"))
        check("  an unknown stage shows all", rows_of(stage("x")) == 3)
        check("the first lead open beside the list: its summary, details and next action",
              'class="lp-panel"' in text and "Next action" in text and 'href="tel:+919800000567"' in text
              and 'class="lp-row is-selected"' in text)
        check("  ?sel=none closes it", 'class="lp-panel"' not in client.get("/leads", params={"sel": "none"}).text)
        check("  and another workspace's lead (or nonsense) is never shown",
              'class="lp-panel"' not in client.get("/leads", params={"sel": "00000000-0000-0000-0000-000000000000"}).text
              and 'class="lp-panel"' not in client.get("/leads", params={"sel": "x"}).text)
        check("the Location menu lists the places leads gave, and filters by one",
              '<option value="Station Road">' in text
              and rows_of(client.get("/leads", params={"area": "station road"}).text) == 1)
        check("the sidebar: an icon per link, and on Leads itself no number (opening it clears it)",
              text.count('<span class="nav-icon">') >= 10 and 'title="Leads · ' not in text, text[:0])
        before = client.get("/calendar", cookies={"cv_seen": "leads:0"}).text
        check("  elsewhere, Leads counts the leads since it was last opened",
              "3 new leads since you last looked" in before, before[:0])
        opened = client.get("/leads", cookies={"cv_seen": "leads:0"})
        seen = opened.cookies.get("cv_seen") or ""
        check("  and opening Leads remembers when, so the number goes",
              seen.startswith("leads:") and int(seen.split(":")[1].split(",")[0]) > time.time() - 60
              and 'title="Leads · ' not in client.get("/calendar", cookies={"cv_seen": seen}).text, seen)
        check("light by default: the light theme, dark.css linked, and the theme switch",
              '<html lang="en" data-theme="light">' in text and "/static/dark.css?v=" in text and 'action="/theme"' in text)
        theme = lambda value, referer: client.post("/theme", data={"theme": value, "csrf": client.cookies.get("cv_csrf")},
                                                   headers={"referer": referer})
        dark = theme("dark", "http://testserver/leads?outcome=booked")
        check("  Dark: remembered in a cookie, back to the page it was chosen on",
              dark.status_code == 303 and dark.headers["location"] == "/leads?outcome=booked"
              and dark.cookies.get("cv_theme") == "dark")
        check("  and every page comes dark", '<html lang="en" data-theme="dark">'
              in client.get("/calendar", cookies={"cv_theme": "dark"}).text)
        away = theme("light", "https://example.com/x")
        check("  never sent off the site, and anything else is light",
              away.headers["location"] == "/" and away.cookies.get("cv_theme") == "light"
              and 'data-theme="light"' in client.get("/leads", cookies={"cv_theme": "neon"}).text)
        check("  the switch: Light and Dark, the one in use ticked",
              re.search(r'value="light"[^>]*aria-pressed="true"', text) is not None and 'value="dark"' in text)
        check("Showing 3 leads", "Showing 1–3 of 3 leads" in text)
        check("outcomes as chips", re.search(r'lp-chip-booked">.*?</svg>Booked</span>', text, re.S) is not None
              and re.search(r'lp-chip-call_back">.*?</svg>Call back</span>', text, re.S) is not None)
        for q, who in (("lake view", "Anil Rao"), ("99000", "Meena"), ("survey", "Anil Rao")):
            found = client.get("/leads", params={"q": q}).text
            check(f"search {q!r} finds {who} only", who in found and rows_of(found) == 1)
        meena = text[text.index("Meena"):]
        meena = meena[:meena.index("</tr>")]
        anil_row = text[text.index("Anil Rao"):]
        anil_row = anil_row[:anil_row.index("</tr>")]
        check("Check this on the fields the caller corrected or did not confirm, with why",
              meena.count('class="check-flag"') == 2 and "The caller corrected this" in meena
              and "Not confirmed by the caller" in meena, meena)
        check("and not on the ones they confirmed, nor on a lead from before checks (none stored)",
              "check-flag" not in anil_row and text.count('class="check-flag"') == 2)
        check("not interested and nothing confirmed: not on Leads", "Rvai" not in text and "+91 90••• ••077" not in text)
        check("search treats % as a character", "No leads match" in client.get("/leads", params={"q": "%"}).text)
        booked = client.get("/leads", params={"outcome": "call_back"}).text
        check("the outcome filter", "Meena" in booked and "Anil Rao" not in booked
              and '<option value="call_back" selected>' in booked and "Clear filters" in booked)
        # The leads were 30, 90 and 200 minutes ago: just after midnight, some were yesterday.
        midnight = leads.since("today", leads.ZoneInfo("Asia/Kolkata")).timestamp()
        today = sum(time.time() - m * 60 >= midnight for m in (30, 90, 200))
        check("time range: today has the ones since midnight; an unknown range shows all",
              rows_of(client.get("/leads", params={"range": "today"}).text) == today
              and rows_of(client.get("/leads", params={"range": "1y"}).text) == 3)
        oldest = client.get("/leads", params={"sort": "oldest"}).text
        check("oldest first", oldest.index("=HYPERLINK") < oldest.index("Meena") < oldest.index("Anil Rao"))
        by_name = client.get("/leads", params={"sort": "name"}).text
        check("by name", by_name.index("Anil Rao") < by_name.index("Meena"))
        cards = client.get("/leads", params={"view": "cards", "outcome": "booked"}).text
        check("Cards: one card per lead, opening its call with the filters kept",
              cards.count('class="lead-card"') == 1 and "Anil Rao" in cards
              and "?from=leads&amp;outcome=booked" in cards, cards[:0])
        check("a filter for one employee that is not theirs: none", "No leads match" in client.get(
            "/leads", params={"employee": "00000000-0000-0000-0000-000000000000"}).text)
        check("an unknown outcome shows all", rows_of(client.get("/leads", params={"outcome": "x' OR 1=1"}).text) == 3)

        r = client.get("/leads.csv")
        rows = list(csv.reader(io.StringIO(r.text)))
        check("CSV: a download with every field, the outcome and the summary",
              r.headers["content-type"].startswith("text/csv") and "attachment" in r.headers["content-disposition"]
              and rows[0][:3] == ["When", "Phone", "Name"] and rows[0][-3:] == ["Outcome", "Summary", "Done"]
              and len(rows) == 4, rows[:2])
        check("CSV: phone numbers masked, for everyone (the owner's full-number request is tested in test_privacy_exports)",
              rows[1][1] == "+91 98••• ••567" and "+919800000567" not in r.text, rows[1])
        check("CSV: a value that starts like a formula is made harmless",
              any(row[2] == "'=HYPERLINK(\"x\")" for row in rows), [row[2] for row in rows])
        check("CSV: a Check this column, naming the fields to check", rows[0][-4] == "Check this"
              and {row[-4] for row in rows[1:]} == {"", "Name, Area / locality"}
              and next(row for row in rows if "Meena" in row)[-4] == "Name, Area / locality", rows)
        check("CSV: the filter applies", len(list(csv.reader(io.StringIO(
            client.get("/leads.csv", params={"outcome": "booked"}).text)))) == 2)

        print("\nLeads: added by hand, and the panel's actions")
        with psycopg.connect(urls.admin, autocommit=True) as db_admin:
            one = lambda sql, *a: db_admin.execute(sql, a).fetchone()
            r = post(client, "/leads/new", {"name": "Walk In", "phone": "98765 43210", "need": "5 kW rooftop",
                                            "area": "Kondapur", "outcome": "call_back", "callback_at": "2030-01-02T10:30"})
            loc = r.headers.get("location", "")
            added = one("SELECT id, call_id, caller_number, fields, outcome, callback_at FROM leads"
                        " WHERE fields->>'name' = 'Walk In'")
            check("Add lead: saved with what was written, no call, and opened beside the list",
                  r.status_code == 303 and added is not None and added[1] is None and added[2] == "+919876543210"
                  and added[3].get("area") == "Kondapur" and added[3].get("need") == "5 kW rooftop"
                  and added[4] == "call_back" and f"sel={added[0]}" in loc and "saved=added" in loc, (loc, added))
            check("  never queued for the AI to call, though it is a call back",
                  one("SELECT count(*) FROM outbound_calls WHERE lead_id = %s", added[0])[0] == 0)
            page = client.get(loc).text
            check("  its panel: added by hand, its enquiry and place", "Lead added." in page and "Added by hand" in page
                  and "5 kW rooftop" in page and "Kondapur" in page, page[:0])
            check("  logged", one("SELECT count(*) FROM activity_log WHERE action = 'lead.added'")[0] == 1)
            bad = post(client, "/leads/new", {"name": "Wrong", "phone": "12345"})
            check("  a wrong number is refused, saying why, and nothing is added",
                  bad.status_code == 303 and "add_error=" in bad.headers["location"]
                  and one("SELECT count(*) FROM leads WHERE fields->>'name' = 'Wrong'")[0] == 0)
            notlead = post(client, "/leads/new", {"name": "Nope", "phone": "9876543299", "outcome": "wrong_number"})
            check("  a lead added as a wrong number is refused: that is a call, not a lead (17 Dec 2026)",
                  notlead.status_code == 303 and "add_error=" in notlead.headers["location"]
                  and one("SELECT count(*) FROM leads WHERE fields->>'name' = 'Nope'")[0] == 0)
            check("  and the Leads page has no Wrong number or Not interested to filter by",
                  '<option value="wrong_number"' not in client.get("/leads").text)
            check("  without the form's token: refused",
                  post(client, "/leads/new", {"name": "X", "phone": "9876543211"}, csrf=False).status_code == 403)
            r = post(client, f"/leads/{added[0]}/callback", {"at": "2030-01-03T11:00", "back": f"/leads?sel={added[0]}"})
            moved = one("SELECT callback_at FROM leads WHERE id = %s", added[0])[0]
            check("Reschedule moves the follow-up, back to the page it was on",
                  r.status_code == 303 and r.headers["location"] == f"/leads?sel={added[0]}&saved=moved"
                  and moved.astimezone(leads.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M") == "2030-01-03 11:00",
                  (r.headers.get("location"), moved))
            r = post(client, f"/leads/{added[0]}/done", {"done": "1", "back": "https://example.com/leads"})
            check("Mark done by the lead's own id, never sent off the site",
                  r.status_code == 303 and r.headers["location"] == "/leads?saved=done"
                  and one("SELECT done FROM leads WHERE id = %s", added[0])[0] is True, r.headers.get("location"))
            pair = [str(one("SELECT id FROM leads WHERE call_id = %s", call_ids[c])[0]) for c in ("CALL-ANIL", "CALL-MEENA")]
            r = post(client, "/leads/done", {"ids": ",".join(pair + ["nonsense"]), "back": "/leads?stage=follow"})
            check("ticked rows marked done at once", r.status_code == 303 and r.headers["location"] == "/leads?stage=follow&saved=done"
                  and one("SELECT count(*) FROM leads WHERE done AND id = ANY(%s::uuid[])", pair)[0] == 2)
            db_admin.execute("UPDATE leads SET done = false, done_at = NULL, done_by = NULL WHERE id = ANY(%s::uuid[])", (pair,))
            db_admin.execute("DELETE FROM leads WHERE id = %s", (added[0],))

            # Schedule callback, on the Calendar (17 Dec 2026).
            r = post(client, "/calendar/callback", {"name": "Kavya", "phone": "98765 43277", "callback_date": "2030-01-04",
                                                    "callback_time": "11:30", "need": "Inverter quote", "kind": "call_back",
                                                    "back": "/calendar?employee=x&show=backs&m=2026-12"})
            kavya = one("SELECT id, callback_at, outcome, call_id, fields->>'need' FROM leads WHERE caller_number = '+919876543277'")
            check("Schedule callback on the Calendar: a lead with that time, never one the AI dials, back on that day",
                  r.status_code == 303
                  and r.headers["location"] == "/calendar?employee=x&show=backs&m=2030-01&sel=2030-01-04&saved=added"
                  and kavya is not None and kavya[2] == "call_back" and kavya[3] is None and kavya[4] == "Inverter quote"
                  and kavya[1].astimezone(leads.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M") == "2030-01-04 11:30",
                  (r.headers.get("location"), kavya))
            page = client.get(r.headers["location"]).text
            check("  the Calendar says so, and has the form", "Callback scheduled." in page and 'id="schedule-callback"' in page
                  and 'action="/calendar/callback"' in page)
            r = post(client, "/calendar/callback", {"name": "Kavya R", "phone": "+919876543277", "callback_date": "2030-01-05",
                                                    "callback_time": "10:00", "kind": "booked", "back": "/calendar"})
            again = one("SELECT count(*), max(outcome), max(callback_at), max(fields->>'name') FROM leads"
                        " WHERE caller_number = '+919876543277'")
            check("  the same number again moves its open lead (a visit now), no second lead",
                  r.headers["location"] == "/calendar?m=2030-01&sel=2030-01-05&saved=moved" and again[0] == 1
                  and again[1] == "booked" and again[3] == "Kavya"
                  and again[2].astimezone(leads.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M") == "2030-01-05 10:00",
                  (r.headers.get("location"), again))
            r = post(client, "/calendar/callback", {"name": "Old", "phone": "9876543278", "callback_date": "2020-01-01",
                                                    "callback_time": "10:00", "back": "/calendar?m=2026-12"})
            check("  a time that has passed is refused, back with the form open and why",
                  r.headers["location"].startswith("/calendar?m=2026-12&cb_error=That+time+has+passed")
                  and r.headers["location"].endswith("#schedule-callback")
                  and one("SELECT count(*) FROM leads WHERE caller_number = '+919876543278'")[0] == 0, r.headers.get("location"))
            r = post(client, "/calendar/callback", {"name": "Bad", "phone": "12345", "callback_date": "2030-01-04",
                                                    "callback_time": "10:00", "back": "https://example.com/calendar"})
            check("  so is a phone number that isn't one, and never sent off the site",
                  r.headers["location"].startswith("/calendar?cb_error=That+phone+number"), r.headers.get("location"))
            check("  the error shows in the form", "That time has passed" in client.get(
                "/calendar", params={"cb_error": "That time has passed. Pick one from now on."}).text)
            check("  without the form's token: refused", post(client, "/calendar/callback", {"name": "X"}, csrf=False).status_code == 403)
            db_admin.execute("DELETE FROM leads WHERE caller_number = '+919876543277'")

        print("\nConversations")
        text = client.get("/conversations").text
        charged = text[text.index('id="calls-charged"'):][:700]
        check("the cards: 5 calls, 3 became leads, and what they were charged (owner), never our cost",
              [s.split("</span>")[0] for s in text.split('class="stat-value">')[1:]][:2] == ["5", "3"]
              and "Charged for calls" in charged and "₹7.92" in charged and "1 call charged" in charged
              and "calls-cost" not in text and "Spent on calls" not in text, charged)
        check("filters: outcome", client.get("/conversations", params={"outcome": "booked"}).text.count(
            'class="cell-name"') == 1)
        check("search in what was said", "Anil Rao" in client.get("/conversations", params={"q": "survey"}).text)
        found = client.get("/conversations", params={"outcome": "booked"}).text
        check("a call opened from a filtered list keeps the filter for its side list",
              "?outcome=booked" in found and "· filtered" in client.get(
                  f"/conversations/{call_ids['CALL-ANIL']}", params={"outcome": "booked"}).text)
        r = client.get("/conversations.csv")
        rows = list(csv.reader(io.StringIO(r.text)))
        check("CSV of the calls", "attachment" in r.headers["content-disposition"] and len(rows) == 6
              and rows[0][:3] == ["When", "Phone", "Name"], rows[:2])
        check("the menu is always open: no fold button, and the old fold cookie changes nothing",
              'class="shell"' in text and "data-rail-toggle" not in text and 'class="shell"' in client.get(
                  "/conversations", cookies={"cv_rail": "1"}).text)

        print("\na Conversation")
        anil = call_ids["CALL-ANIL"]
        r = client.get(f"/conversations/{anil}")
        text = r.text
        check("its page: name, incoming, length, language, who answered",
              r.status_code == 200 and "<h1>Anil Rao</h1>" in text and "Incoming" in text and "1 min 35 s" in text
              and "English" in text and "Handled by Enquiry assistant" in text)
        check("the transcript: the greeting, then caller and agent in turn",
              text.count('class="turn turn-agent') == 5 and text.count('class="turn turn-caller') == 4)
        check("an interruption is marked", "turn-cut" in text and "talked over this" in text
              and "Good, then Saturday" in re.sub(r"</?mark[^>]*>", "", text))
        check("what it picked up is marked in the transcript, by kind",
              '<mark class="hl k-time" title="When">Saturday</mark>' in text)
        check("a question it had no fact for is marked", "It had no fact for this" in text)
        check("the summary, the outcome and the details",
              "agreed to a site survey" in text and 'chip chip-booked' in text and "1,900 rupees" in text)
        check("call back: a tel: link with the full number", 'href="tel:+919800000567"' in text)
        charge = text[text.index('id="call-charge"'):]
        charge = charge[:charge.index("</section>")]
        check("what the call was charged, and what for", "Charged for this call" in charge and "₹7.92" in charge
              and "1 min 35 s, standard voice at ₹5 a minute." in charge, charge)
        check("never what it cost us: no cost, parts, rates or GST on the page",
              not any(word in text for word in ("Cost of this call", "₹4.01", "Phone line", "Speech recognition",
                                                "After-call notes", "as of 2026-12-01", "Before GST", "call-cost")))
        other = client.get(f"/conversations/{call_ids['CALL-MEENA']}").text
        check("a call that was not charged says so", "Not charged." in other[other.index('id="call-charge"'):][:400])
        check("its details, confirmed: no Check this", 'class="check-flag"' not in text)
        page = client.get(f"/conversations/{call_ids['CALL-MEENA']}").text
        details = page[page.index("Lead details"):]
        details = details[:details.index("</section>")]
        check("Meena's: Check this on both, saying why",
              details.count('class="check-flag">Check this') == 2
              and "The caller corrected this on the call" in details and "Not confirmed by the caller" in details, details)
        nope = client.get(f"/conversations/{call_ids['CALL-NOPE']}")
        details = nope.text[nope.text.index("Lead details"):]
        details = details[:details.index("</section>")]
        check("the not-interested call is under Conversations, its page saying why it is not a lead",
              nope.status_code == 200 and 'id="not-a-lead"' in details and "Not given" not in details
              and "Said they were not interested." in nope.text, details)
        check("and in the Conversations list", "Said they were not interested." in client.get("/conversations").text)
        check("the player, from this app (the Content-Security-Policy allows it)",
              f'src="/conversations/{anil}/recording.wav"' in text)
        wav = client.get(f"/conversations/{anil}/recording.wav")
        check("the recording: one WAV of both sides", wav.status_code == 200 and wav.headers["content-type"] == "audio/wav"
              and wav.content == recording.mixed(root, "vobiz/r1"))
        check("the page: speed buttons, a download button, each turn's start for the highlight",
              'data-rate="1.5"' in text and f'href="/conversations/{anil}/recording.wav?download=1"' in text
              and 'data-follows="call-player"' in text and 'data-start="' in text)
        check("  one player of the page's own: play, the call's waveform, the time, and a single ⋯ menu",
              "data-controls" in text and 'class="cv-wave"' in text and 'viewBox="0 0 360 28"' in text
              and text.count('class="player-menu"') == 1 and "data-play" in text)
        check("  what was said as a chat: AI employee and caller bubbles, the time at each foot",
              'class="turn turn-agent' in text and 'class="turn turn-caller' in text and 'class="turn-clock"' in text)
        saved = client.get(f"/conversations/{anil}/recording.wav?download=1")
        check("download: the same WAV, saved as a file named by the call's local time",
              saved.status_code == 200 and saved.content == wav.content
              and saved.headers.get("content-disposition", "").startswith('attachment; filename="call-')
              and saved.headers["content-disposition"].endswith('.wav"'), saved.headers.get("content-disposition"))
        part = client.get(f"/conversations/{anil}/recording.wav", headers={"Range": "bytes=100-199"})
        check("a byte range, for seeking", part.status_code == 206 and len(part.content) == 100
              and part.content == wav.content[100:200], part.status_code)
        suresh = call_ids["CALL-MEENA"]
        check("a call without a recording says so", "No recording for this call." in client.get(f"/conversations/{suresh}").text
              and client.get(f"/conversations/{suresh}/recording.wav").status_code == 404)
        check("a made-up id is not found", client.get("/conversations/not-a-uuid").status_code == 404
              and client.get("/conversations/00000000-0000-4000-8000-000000000000").status_code == 404)
        silent = client.get(f"/conversations/{call_ids['CALL-SILENT']}").text
        check("a call with no lead: in Conversations, no mark-done", "Mark as done" not in silent
              and client.get("/conversations").text.count('class="cell-name"') == 5)  # CALL-NOPE too

        print("\na call's page: the list it was opened from beside it")
        meena_id = call_ids["CALL-MEENA"]
        filtered = client.get("/leads", params={"outcome": "call_back"}).text
        check("Leads links open the call with the list's search and filter",
              f'href="/conversations/{meena_id}?from=leads&amp;outcome=call_back"' in filtered, filtered[:0])
        page = client.get(f"/conversations/{meena_id}", params={"from": "leads", "outcome": "call_back"}).text
        side = page[page.index('class="call-list"'):page.index("</aside>")]
        check("from Leads: the filtered leads beside it, the open one lit",
              "Meena" in side and "Anil Rao" not in side and 'class="call-item is-open"' in side
              and 'aria-current="page"' in side and "· filtered" in side, side[:600])
        check("  back goes to Leads with the same filter", 'href="/leads?outcome=call_back"' in page)
        page = client.get(f"/conversations/{anil}").text
        side = page[page.index('class="call-list"'):page.index("</aside>")]
        check("from Conversations: every call beside it", side.count('<a class="call-item') == 5, side.count('<a class="call-item'))
        check("  newer and older links in the same list", "</svg>Newer</" in page and "Older<svg" in page
              and page.count('href="/conversations/') >= 7)
        r = post(client, f"/conversations/{meena_id}/done", {"done": "1", "from": "leads", "outcome": "call_back"})
        check("mark as done keeps the list it was opened from",
              r.status_code == 303 and r.headers["location"] == f"/conversations/{meena_id}?from=leads&outcome=call_back",
              r.headers.get("location"))
        post(client, f"/conversations/{meena_id}/done", {"done": "0"})
        check("the stylesheet and script by version, so a deploy is seen at once",
              '/static/app.css?v=' in page and '/static/app.js?v=' in page)

        r = post(client, f"/conversations/{anil}/done", {"done": "1"})
        check("mark as done", r.status_code == 303 and "Done · mark as not done" in client.get(f"/conversations/{anil}").text)
        check("shown as done in the list", 'class="lp-done">' in client.get("/leads").text)
        check("mark done without the form's token is refused",
              post(client, f"/conversations/{anil}/done", {"done": "0"}, csrf=False).status_code == 403)
        post(client, f"/conversations/{anil}/done", {"done": "0"})
        post(client, "/settings/workspace", {"name": "Example Solar Sampletown"})

        print("\nActivity")
        r = client.get("/activity")
        text = r.text
        check("the owner sees it, under Workspace", r.status_code == 200 and 'href="/activity" aria-current="page"' in text)
        check("sign-ins, with where from", "Signed in" in text and " from " in text)
        check("the lead marked done, and not done again", "Marked a lead done: Anil Rao" in text
              and "Marked a lead not done: Anil Rao" in text)
        check("the rename, before and after", "Example Solar → Example Solar Sampletown" in text)
        check("the import that made the workspace", "Moved an employee into Callvilo" in text)
        check("newest first", text.index("Renamed the workspace") < text.index("Marked a lead done"))

    with TestClient(app(), follow_redirects=False) as viewer_client:
        sign_in(viewer_client, sender, "9800000002")
        signed_in = {"viewer": dict(viewer_client.cookies)}
        print("\na viewer")
        nil = "00000000-0000-0000-0000-000000000000"
        check("has no Add lead, and may not add, mark done or reschedule a lead",
              "Add lead" not in viewer_client.get("/leads").text
              and "add_error=" in post(viewer_client, "/leads/new", {"name": "V", "phone": "9876543212"}).headers.get("location", "")
              and post(viewer_client, f"/leads/{nil}/done", {"done": "1"}).status_code == 403
              and post(viewer_client, f"/leads/{nil}/callback", {"at": "2030-01-01T10:00"}).status_code == 403
              and post(viewer_client, "/leads/done", {"ids": nil}).status_code == 403)
        check("sees the leads and conversations", "Anil Rao" in viewer_client.get("/leads").text
              and viewer_client.get(f"/conversations/{anil}").status_code == 200)
        check("does not see what the call was charged", 'id="call-charge"' not in viewer_client.get(f"/conversations/{anil}").text)
        check("cannot mark a lead done (no button, and the POST is refused)",
              "Mark as done" not in viewer_client.get(f"/conversations/{anil}").text
              and post(viewer_client, f"/conversations/{anil}/done", {"done": "1"}).status_code == 403)
        check("no Activity link, and the page is refused", 'href="/activity"' not in viewer_client.get("/").text
              and viewer_client.get("/activity").status_code == 403)

    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("INSERT INTO users (phone) VALUES ('+919800000003')")
    with TestClient(app(), follow_redirects=False) as outsider:
        sign_in(outsider, sender, "9800000003")  # gets their own, empty workspace
        signed_in["outsider"] = dict(outsider.cookies)
        print("\nsomeone from another workspace")
        check("sees no leads", "No leads yet" in outsider.get("/leads").text)
        check("cannot open the conversation, its recording or the CSV's rows",
              outsider.get(f"/conversations/{anil}").status_code == 404
              and outsider.get(f"/conversations/{anil}/recording.wav").status_code == 404
              and len(outsider.get("/leads.csv").text.strip().splitlines()) == 1)
        check("cannot mark it done", post(outsider, f"/conversations/{anil}/done", {"done": "1"}).status_code == 403)
    with TestClient(app(), follow_redirects=False) as nobody:
        check("signed out: the recording is refused", nobody.get(f"/conversations/{anil}/recording.wav").status_code == 401)
    failing_calls(urls, app, {"owner": owner, **signed_in})
    calendar_page(urls, app, {"owner": owner, **signed_in})
    outgoing(urls, app, {"owner": owner, **signed_in})
    editing(urls, app, {"owner": owner, **signed_in})
    home_callbacks(urls, app, {"owner": owner, **signed_in})


def listed(page: str) -> int:
    """How many a list says it holds in all ("Showing <strong>3</strong>" or "Showing 1–15 of <strong>40</strong>")."""
    found = re.search(r"Showing (?:\d+–\d+ of )?<strong>(\d+)</strong>", page)
    return int(found.group(1)) if found else -1


def outgoing(urls, app, cookies: dict) -> None:
    """14 Dec 2026: the calls we made (Phase 9) are marked Outgoing on Conversations, with why we
    called on the call's page, and the list can show only incoming or only outgoing calls."""
    print("\nConversations: outgoing calls")
    stamp = time.time()
    for cid, minutes_ago in (("CALL-OUT-REMIND", 2), ("CALL-OUT-TEST", 1)):
        asyncio.run(call_records.write(urls.agent, record_from(
            call(cid, "+919800000777", minutes_ago, [{"at": 3, "transcript": "Yes, tomorrow is fine.", "language": "en",
                                                      "reply": "Thank you, see you then."}], {}),
            provider="vobiz", greeting="Hello, this is Example Solar.", language="en", end_reason="hung up")))
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        ws = admin.execute("SELECT workspace_id FROM calls WHERE provider_call_id = 'CALL-OUT-TEST'").fetchone()[0]
        admin.execute("UPDATE calls SET direction = 'outbound' WHERE provider_call_id LIKE 'CALL-OUT-%%'")
        for cid, purpose, said in (("CALL-OUT-REMIND", "reminder", "Booked on a call"),
                                   ("CALL-OUT-TEST", "callback", "Test call (./deploy.sh outbound-test)")):
            admin.execute(
                "INSERT INTO outbound_calls (workspace_id, to_number, purpose, status, due_at, consent_at, consent_said,"
                " closed_at, result_call_id, appointment_at) SELECT %s, '+919800000777', %s, 'done', now(), now(), %s,"
                " now(), id, CASE WHEN %s = 'reminder' THEN to_timestamp(%s) END FROM calls WHERE provider_call_id = %s",
                (ws, purpose, said, purpose, stamp + 86400, cid))
        ids = dict(admin.execute("SELECT provider_call_id, id FROM calls WHERE provider_call_id LIKE 'CALL-OUT-%%'"))
        incoming = admin.execute("SELECT count(*) FROM calls WHERE workspace_id = %s AND direction = 'inbound'",
                                 (ws,)).fetchone()[0]
        inbound_id = admin.execute("SELECT id FROM calls WHERE provider_call_id = 'CALL-ANIL'").fetchone()[0]
    client = TestClient(app(), follow_redirects=False)
    client.cookies.update(cookies["owner"])
    with client:
        text = client.get("/conversations").text
        check("the list marks the two outgoing calls, the test one as a test",
              text.count('class="chip chip-out"') == 2 and "Outgoing · test" in text
              and 'title="We called them: a reminder of their visit"' in text, text.count("chip-out"))
        check("a filter for incoming or outgoing", '<select name="dir">' in text and ">Outgoing</option>" in text)
        out = client.get("/conversations", params={"dir": "out"}).text
        check("only outgoing: the two, and the cards say filtered", out.count('class="cell-name"') == 2
              and ", filtered" in out, out.count('class="cell-name"'))
        inn = client.get("/conversations", params={"dir": "in"}).text
        check("only incoming: all the others, none marked", listed(inn) == incoming
              and "chip-out" not in inn.split("<table", 1)[-1], (listed(inn), incoming))
        check("an unknown value is ignored", listed(client.get("/conversations", params={"dir": "x"}).text) == incoming + 2)
        check("15 a page: the first 15, the count of all, and a Next that keeps the filter",
              text.count('class="cell-name"') == 15 and f"Showing 1–15 of <strong>{incoming + 2}</strong>" in text
              and 'rel="next"' in text and 'href="/conversations?page=2"' in text
              and 'href="/conversations?dir=in&amp;page=2"' in inn, text.count('class="cell-name"'))
        second = client.get("/conversations", params={"page": "2"}).text
        check("  the next page: the rest, with Previous back to the first",
              second.count('class="cell-name"') == min(15, incoming + 2 - 15) and 'rel="prev"' in second
              and 'href="/conversations"' in second and 'class="pager-n is-on" aria-current="page">2<' in second)
        check("  a page past the end shows the last one", 'aria-current="page">' in client.get(
            "/conversations", params={"page": "999"}).text and client.get("/conversations", params={"page": "x"}).status_code == 200)
        page = client.get(f"/conversations/{ids['CALL-OUT-REMIND']}").text
        check("the call's page says why we called: a reminder, with the visit's time",
              "Outgoing</span>: a reminder of their visit (" in page, page[page.find("page-sub"):][:400])
        check("and the test call says so", "Outgoing</span>: a test call" in
              client.get(f"/conversations/{ids['CALL-OUT-TEST']}").text)
        check("an incoming call's page says Incoming, with no Outgoing tag",
              "Incoming call</span>" in (got := client.get(f"/conversations/{inbound_id}").text) and "chip-out" not in got)
        rows = list(csv.reader(io.StringIO(client.get("/conversations.csv", params={"dir": "out"}).text)))
        check("the CSV has a Direction column, and keeps the filter",
              rows[0][-1] == "Direction" and len(rows) == 3 and {r[-1] for r in rows[1:]} == {"Outgoing"}, rows[:3])



def editing(urls, app, cookies: dict) -> None:
    """15 Dec 2026: a lead's details, outcome and call-back time corrected on its page, or the lead
    deleted (the call and its transcript stay; a callback still waiting for it is cancelled)."""
    print("\na lead corrected, or deleted")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        ids = dict(admin.execute("SELECT provider_call_id, id FROM calls"))
        anil, meena = str(ids["CALL-ANIL"]), str(ids["CALL-MEENA"])
        ws, meena_lead = admin.execute("SELECT workspace_id, id FROM leads WHERE call_id = %s", (meena,)).fetchone()
        admin.execute("UPDATE leads SET field_checks = '{\"name\": \"Unsure\"}'::jsonb WHERE call_id = %s", (anil,))
        waiting = admin.execute(
            "INSERT INTO outbound_calls (workspace_id, to_number, purpose, status, due_at, consent_at, consent_said, lead_id)"
            " VALUES (%s, '+919800000555', 'callback', 'queued', now() + interval '1 day', now(), 'Call me tomorrow', %s)"
            " RETURNING id", (ws, meena_lead)).fetchone()[0]

    def lead_of(call_id: str):
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            return admin.execute("SELECT fields, outcome, callback_at, field_checks FROM leads WHERE call_id = %s",
                                 (call_id,)).fetchone()

    client = TestClient(app(), follow_redirects=False)
    client.cookies.update(cookies["owner"])
    with client:
        page = client.get(f"/conversations/{anil}").text
        check("the owner sees Edit this lead and Delete", "Edit this lead" in page and "Delete this lead" in page)
        before = lead_of(anil)
        form = {f"field_{k}": v for k, v in before[0].items()}
        form.update({"field_name": "  Anil   Kumar Rao ", "lead_outcome": "booked", "lead_callback_at": "2026-12-20T15:30",
                     "from": "leads", "outcome": "call_back"})
        r = post(client, f"/conversations/{anil}/lead", form)
        check("saved: back on its page, the list's own filter kept, and Saved shown",
              r.status_code == 303 and r.headers["location"] == f"/conversations/{anil}?from=leads&outcome=call_back&saved=lead#lead"
              and "Saved." in client.get(r.headers["location"].split("#")[0]).text, r.headers.get("location"))
        after = lead_of(anil)
        check("  the name tidied, the outcome and the time in the workspace's zone",
              after[0]["name"] == "Anil Kumar Rao" and after[1] == "booked"
              and after[2].astimezone(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M") == "2026-12-20 15:30", after)
        check("  a corrected detail loses its Check this", "name" not in (after[3] or {}), after[3])
        check("  the other details unchanged", {k: v for k, v in after[0].items() if k != "name"}
              == {k: v for k, v in before[0].items() if k != "name"})
        r = post(client, f"/conversations/{anil}/lead", {**form, "lead_callback_at": "tomorrow"})
        check("an unreadable time is refused, with why", "lead_error=" in r.headers["location"]
              and "couldn" in client.get(r.headers["location"].split("#")[0]).text)
        check("  an unknown outcome too", "lead_error=" in post(client, f"/conversations/{anil}/lead",
                                                                {**form, "lead_outcome": "sold"}).headers["location"])
        r = post(client, f"/conversations/{anil}/lead", {**form, "lead_callback_at": ""})
        check("an empty time takes it off the calendar", r.status_code == 303 and lead_of(anil)[2] is None)
        check("without the form's token: refused",
              post(client, f"/conversations/{anil}/lead", form, csrf=False).status_code == 403)

        r = post(client, f"/conversations/{meena}/lead", {"action": "delete", "from": "leads"})
        check("deleted: back to Leads, where it is gone", r.status_code == 303 and r.headers["location"] == "/leads"
              and "Meena" not in client.get("/leads").text and lead_of(meena) is None, r.headers.get("location"))
        check("  the call and its transcript stay", client.get(f"/conversations/{meena}").status_code == 200)
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            status = admin.execute("SELECT status, result FROM outbound_calls WHERE id = %s", (waiting,)).fetchone()
        check("  the callback waiting for it is cancelled", status == ("cancelled", "Its lead was deleted"), status)
        text = client.get("/activity").text
        check("  both in Activity", "Changed a lead: Anil Kumar Rao" in text and "Deleted a lead: Meena" in text)
        check("deleting it again: refused", post(client, f"/conversations/{meena}/lead",
                                                 {"action": "delete"}).status_code == 403)
    for who in ("viewer", "outsider"):
        other = TestClient(app(), follow_redirects=False)
        other.cookies.update(cookies[who])
        with other:
            if who == "viewer":
                check("a viewer has no Edit or Delete", "Edit this lead" not in other.get(f"/conversations/{anil}").text)
            r = post(other, f"/conversations/{anil}/lead", {**form, "lead_outcome": "wrong_number"})
            check(f"{'an' if who == 'outsider' else 'a'} {who} cannot change it", lead_of(anil)[1] == "booked", r.headers.get("location"))
            check(f"  nor delete it", post(other, f"/conversations/{anil}/lead", {"action": "delete"}).status_code == 403
                  and lead_of(anil) is not None)

def home_callbacks(urls, app, cookies: dict) -> None:
    """15 Dec 2026: Home's Call backs: relative times, due soon apart from stale, and Done, Later
    and Reschedule all, in the background (JSON) or as plain forms."""
    print("\nHome's Call backs")
    tz = ZoneInfo("Asia/Kolkata")
    fetch = {"x-requested-with": "fetch"}
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        anil = str(admin.execute("SELECT id FROM calls WHERE provider_call_id = 'CALL-ANIL'").fetchone()[0])
        admin.execute("UPDATE leads SET done = false, callback_at = now() - interval '5 days' WHERE call_id = %s", (anil,))
        admin.execute("UPDATE leads SET done = true WHERE call_id <> %s", (anil,))

    def lead():
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            return admin.execute("SELECT callback_at, done FROM leads WHERE call_id = %s", (anil,)).fetchone()

    def panel(text: str) -> str:
        start = text.index('id="callbacks"')
        return text[start:text.index("Recent conversations", start)]

    def send(client, path, data, headers=None):
        token = client.cookies.get("cv_csrf")
        return client.post(path, data={**data, "csrf": token}, headers={"origin": "http://testserver", **(headers or {})})

    client = TestClient(app(), follow_redirects=False)
    client.cookies.update(cookies["owner"])
    with client:
        home = panel(client.get("/").text)
        check("a 5-day-old call-back is stale, folded apart, with its age as the pill",
              'class="cb-stale"' in home and "5 days overdue" in home and "Anil" in home.split('class="cb-stale"')[1], home[:400])
        check("  View all overdue, and Reschedule all", 'href="/calendar/overdue">View all 1 overdue' in home
              and "Reschedule all 1 to tomorrow, 10 am" in home)
        check("  Call, Later and Done on the row", 'href="tel:+919800000567"' in home and "<span>Later</span>" in home
              and f'action="/conversations/{anil}/done"' in home)
        r = send(client, "/callbacks/stale", {}, fetch)
        at = lead()[0].astimezone(tz)
        tomorrow = datetime.now(tz).date().toordinal() + 1
        check("Reschedule all: moved to 10 am tomorrow, answered in JSON",
              r.json() == {"ok": True, "moved": 1} and at.date().toordinal() == tomorrow and (at.hour, at.minute) == (10, 0), (r.text, at))
        home = panel(client.get("/").text)
        check("  now due soon, nothing stale", 'class="cb-stale"' not in home and "Tomorrow, 10:00 am" in home)
        r = send(client, f"/conversations/{anil}/callback", {"snooze": "1h"}, fetch)
        gap = (lead()[0] - datetime.now(tz)).total_seconds()
        check("Later, in 1 hour: an hour on, to the next 5 minutes", r.json()["ok"] and 55 * 60 < gap <= 65 * 60
              and r.json()["when"] in ("in 1 h", "in 59 min", "in 58 min", "in 57 min", "in 56 min", "in 55 min"), (r.text, gap))
        r = send(client, f"/conversations/{anil}/callback", {"at": "2026-12-30T09:15"})
        check("Reschedule to a picked time, without script: back to Home",
              r.status_code == 303 and r.headers["location"] == "/#callbacks"
              and lead()[0].astimezone(tz).strftime("%Y-%m-%d %H:%M") == "2026-12-30 09:15", r.headers.get("location"))
        check("  an unreadable time is refused", send(client, f"/conversations/{anil}/callback", {"at": "soon"}, fetch).status_code == 400)
        r = send(client, f"/conversations/{anil}/done", {"done": "1", "next": "/"}, fetch)
        check("Done in the background: JSON, and gone from Home", r.json() == {"ok": True} and lead()[1]
              and "Anil" not in panel(client.get("/").text))
        send(client, f"/conversations/{anil}/done", {"done": "0"}, fetch)
        check("  Undo puts it back", not lead()[1] and "Anil" in panel(client.get("/").text))
        r = send(client, f"/conversations/{anil}/done", {"done": "1", "next": "/"})
        check("  Done without script: back to Home", r.status_code == 303 and r.headers["location"] == "/" and lead()[1])
        send(client, f"/conversations/{anil}/done", {"done": "0"}, fetch)
    viewer = TestClient(app(), follow_redirects=False)
    viewer.cookies.update(cookies["viewer"])
    with viewer:
        before = lead()
        home = viewer.get("/").text
        check("a viewer sees the call-backs but no actions", "Anil" in panel(home) and "cb-actions" not in home)
        r = send(viewer, f"/conversations/{anil}/callback", {"snooze": "tomorrow"}, fetch)
        check("  and cannot move one", r.status_code == 403 and lead() == before, r.text)
        r = send(viewer, "/callbacks/stale", {}, fetch)
        check("  nor reschedule them all", r.status_code == 403, r.text)


def calendar_page(urls, app, cookies: dict) -> None:
    print("\nthe Calendar: calls and call-backs, by the month, the week and the day")
    tz = ZoneInfo("Asia/Kolkata")
    today = datetime.now(tz).date()
    # Anil's call was 30 minutes ago: just after midnight that is yesterday, so his checks use its day.
    call_day = datetime.fromtimestamp(time.time() - 30 * 60, tz).date()

    def signed_in(who: str) -> TestClient:
        client = TestClient(app(), follow_redirects=False)
        client.cookies.update(cookies[who])
        return client

    with signed_in("outsider") as outsider:
        month = outsider.get("/calendar").text
        check("another workspace's month is empty",
              "No calls or call-backs in" in month and "Anil Rao" not in month and "Meena" not in month)
        check("  and so is its day", "Anil Rao" not in outsider.get("/calendar/day").text)
    with signed_in("owner") as client:
        text = client.get("/calendar").text
        check("in the menu, and the month opens", 'href="/calendar"' in text and "<h1>Calendar</h1>" in text
              and 'class="month-grid"' in text and f"{today:%B %Y}" in text)
        grid = text[text.index('class="month-grid"'):]
        check("today's day is marked and counts its calls, opening its log",
              "is-today" in grid and f'href="/calendar/day?d={today.isoformat()}' in grid and "mcell-calls" in grid)
        check("four cards over it: today's call-backs, the overdue ones, visits booked, calls",
              all(f'<span class="kpi-label">{name}</span>' in text for name in
                  ("Today&#39;s callbacks", "Overdue callbacks", "Appointments booked", "Total calls")))
        check("beside it today, as a timeline", 'id="day"' in text and f"{today:%A}, {today.day} {today:%B %Y}" in text
              and "Today</span>" in text[text.index('id="day"'):])
        attn = text[text.index('class="lp-card cal-attn"'):]
        check("Needs your attention, under the month: Anil's missed one, how late, a number to ring and Mark done",
              "Anil Rao" in attn and "ag-chip-late" in attn and 'href="tel:+91' in attn and "/done" in attn
              and 'data-attn-tab="overdue" aria-selected="true"' in attn
              and text.index('class="month-grid"') < text.index('class="lp-card cal-attn"'))
        anil_id = re.search(r'href="/conversations/([0-9a-f-]{36})\?from=leads"><strong>Anil Rao', attn).group(1)
        anil_lead = re.search(r'value="([0-9a-f-]{36})" data-check aria-label="Select Anil Rao"', attn).group(1)
        done = post(client, f"/conversations/{anil_id}/done", {"done": "1", "next": "/calendar?show=backs"})
        check("  Done there marks it and comes back to the Calendar as it was",
              done.status_code == 303 and done.headers["location"] == "/calendar?show=backs"
              and "Anil Rao" not in client.get("/calendar").text.split('class="lp-card cal-attn"')[-1])
        away = post(client, f"/conversations/{anil_id}/done", {"done": "0", "next": "//example.com/calendar"})
        check("  and never sends anyone off the site", away.headers["location"].startswith(f"/conversations/{anil_id}"))
        done = post(client, f"/leads/{anil_lead}/done", {"done": "1", "back": "/calendar?show=backs"})
        check("  its Mark done button comes back to the Calendar too",
              done.status_code == 303 and done.headers["location"] == "/calendar?show=backs&saved=done")
        away = post(client, f"/leads/{anil_lead}/done", {"done": "0", "back": "//example.com/calendar"})
        check("  and not off the site", away.headers["location"].startswith("/leads?saved=reopened"))
        day_of_call = client.get("/calendar", params={"m": f"{call_day:%Y-%m}", "sel": call_day.isoformat()}).text
        panel = day_of_call[day_of_call.index('id="day"'):day_of_call.index('class="lp-card cal-attn"')]
        check("a day picked in the month shows beside it: its calls, opening with that day's calls beside them",
              f"{call_day:%A}, {call_day.day} {call_day:%B %Y}" in panel and "Incoming call · " in panel
              and f"?from=calendar&amp;d={call_day.isoformat()}" in panel
              and ("mcell is-sel" in day_of_call or "is-today is-sel" in day_of_call))
        stranger = str(uuid.uuid4())
        nobody = client.get("/calendar", params={"employee": stranger}).text
        check("an AI employee with no calls: an empty month and day, and the filter kept in the links",
              "No calls or call-backs in" in nobody and "Nothing on this day for this AI employee" in nobody
              and "Anil Rao" not in nobody and f'href="/calendar?employee={stranger}&amp;m=' in nobody)
        later = client.get("/calendar", params={"m": "2030-01"}).text
        check("another month: nothing in it, and a way back to this month",
              "No calls or call-backs in January 2030" in later and 'href="/calendar">This month' in later)
        check("a bad month shows this one", f"{today:%B %Y}" in client.get("/calendar", params={"m": "2026-13"}).text)

        # Show (15 Dec 2026): the month's totals are its filter: calls, became leads, call-backs, overdue.
        anil_day = datetime.fromtimestamp(CALLBACKS["CALL-ANIL"], tz).date()
        late = client.get("/calendar", params={"m": f"{anil_day:%Y-%m}", "show": "overdue"}).text
        check("Show overdue: the events filter beside the month, Overdue chosen and marked red",
              '<option value="overdue" selected>Overdue callbacks</option>' in late
              and "cal-select is-late" in late and "is-show-overdue" in late)
        cell = late[late.index('class="month-grid"'):]
        check("  Anil's day counts its overdue one and opens that day's overdue call-backs",
              f'href="/calendar/day?d={anil_day.isoformat()}&amp;tab=backs&amp;show=overdue"' in cell
              and "</strong> overdue" in cell)
        check("  the months either side keep the filter", f'href="/calendar?m=' in late and "&amp;show=overdue" in late)
        lead_view = client.get("/calendar", params={"show": "leads", "m": f"{call_day:%Y-%m}"}).text
        check("Show leads: Anil's day counts its leads and opens only the calls that became leads",
              f'href="/calendar/day?d={call_day.isoformat()}&amp;lead=1"' in lead_view and "</strong> lead" in lead_view)
        only = client.get("/calendar/day", params={"d": call_day.isoformat(), "lead": "1"}).text
        check("  that day, narrowed to them: Anil's call, and the filter set",
              "Anil Rao" in only and '<option value="1" selected>Became leads</option>' in only)
        backs_view = client.get("/calendar", params={"show": "backs"}).text
        check("Show call-backs: days open on their call-backs, and show no calls", "&amp;tab=backs" in backs_view
              and ("mchip-cb" in backs_view or "mchip-appt" in backs_view or "No call-backs in" in backs_view)
              and "mchip-calls" not in backs_view)
        check("  a filter it does not know shows everything",
              '<option value="all" selected>All events</option>' in client.get("/calendar", params={"show": "x"}).text)

        # The week of Meena's callback (26 h away): her name in its hour, since that hour has only her.
        meena_day = datetime.fromtimestamp(CALLBACKS["CALL-MEENA"], tz).date()
        week = client.get("/calendar", params={"from": meena_day.isoformat()}).text
        grid = week[week.index('class="week"'):]
        check("the week: Meena's callback is a card in its hour, opening her call",
              "Meena" in grid and "wk-ev ev-call_back" in grid
              and "/conversations/" in grid and "?from=leads" in grid, grid[:0])
        check("  each card says which employee took the call", "via " in grid)
        this_week = client.get("/calendar", params={"from": today.isoformat()}).text
        check("  today's column is marked, and its calls counted by the hour",
              "wk-col is-today" in this_week and f"/calendar/day?d={today.isoformat()}&amp;hour=" in this_week)
        later = client.get("/calendar", params={"from": "2030-01-07"}).text
        check("  another week: nothing in it, and a way back to this week",
              "No calls or call-backs this week" in later and 'href="/calendar?from=' in later and ">This week<" in later
              and "7 Jan – 13 Jan 2030" in later)
        check("  a bad date shows this week", client.get("/calendar", params={"from": "x"}).status_code == 200)
        week_leads = client.get("/calendar", params={"from": meena_day.isoformat(), "show": "leads"}).text
        check("  the week by leads: counts that open the calls that became leads, no call-back cards",
              "wk-ev" not in week_leads[week_leads.index('class="week"'):] and "lead=1" in week_leads
              and "&amp;show=leads" in week_leads)
        week_backs = client.get("/calendar", params={"from": meena_day.isoformat(), "show": "backs"}).text
        check("  by call-backs: Meena's card, and no call counts",
              "Meena" in week_backs and 'class="wk-n" href=' not in week_backs[week_backs.index('class="week"'):])

        day = client.get("/calendar/day", params={"d": call_day.isoformat()}).text
        check("the day's log: its calls, each opening with that day's calls beside it",
              "Anil Rao" in day and f"?from=calendar&amp;d={call_day.isoformat()}" in day and 'class="hour-bar"' in day)
        anil = [row for row in day.split('class="log-row') if "Anil Rao" in row][0]
        cid = anil.split('href="/conversations/')[1].split("?")[0]
        page = client.get(f"/conversations/{cid}", params={"from": "calendar", "d": call_day.isoformat()}).text
        check("  a call opened from it lists that day and leads back to it",
              f"Calls · {call_day:%a} {call_day.day} {call_day:%b}" in page
              and f'href="/calendar/day?d={call_day.isoformat()}"' in page)
        backs = client.get("/calendar/day", params={"d": meena_day.isoformat(), "tab": "backs"}).text
        check("  its call-backs tab: Meena's, by status", "Meena" in backs and 'class="day-filters"' in backs)
        check("  a bad day, hour or page place shows today", client.get(
            "/calendar/day", params={"d": "x", "hour": "99", "before": "nonsense", "p": "z"}).status_code == 200)
        meena = [chip for chip in grid.split("<a ") if "Meena" in chip][0]
        meena_page = client.get(f"/conversations/{meena.split('href=\"/conversations/')[1].split('?')[0]}").text
        check("her call's page shows it under Details, linking to its day", "On the calendar" in meena_page
              and f'href="/calendar/day?d={meena_day.isoformat()}' in meena_page)

        # A busy day: 120 calls between 10:00 and 11:59, a page of 100 at a time, newest first.
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            ws = admin.execute("SELECT workspace_id FROM calls WHERE provider_call_id = 'CALL-ANIL'").fetchone()[0]
            for i in range(120):
                at = datetime(2026, 1, 15, 10, 0, tzinfo=tz).timestamp() + i * 60
                admin.execute("INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number,"
                              " started_at, duration_s, summary) VALUES (%s, 'test', %s, 'inbound', %s,"
                              " to_timestamp(%s), 30, %s)", (ws, f"CAL-BUSY-{i}", f"+9198800{i:05d}", at, f"Busy call {i}"))
        busy = client.get("/calendar/day", params={"d": "2026-01-15"}).text
        first = re.findall(r'href="/conversations/([0-9a-f-]+)\?', busy)
        check("a busy day: the first page has 100 calls of 120, and says so",
              len(first) == 100 and "Showing 1–100 of <strong>120</strong>" in busy and "Busy call 119" in busy)
        more = re.search(r'href="(/calendar/day\?[^"]*before=[^"]*)"', busy)
        second = client.get(more.group(1).replace("&amp;", "&")).text if more else ""
        rest = re.findall(r'href="/conversations/([0-9a-f-]+)\?', second)
        check("  the next page: the other 20, none twice and none missed",
              len(rest) == 20 and len(set(first) | set(rest)) == 120 and "Busy call 0<" in second
              and "Showing 101–120 of <strong>120</strong>" in second, (len(rest), second[:0]))
        ten = client.get("/calendar/day", params={"d": "2026-01-15", "hour": "10"}).text
        check("  one hour of it: the 60 at 10 am", "of <strong>60</strong>" in ten and "Busy call 59" in ten
              and "Busy call 60<" not in ten)
        month = client.get("/calendar", params={"m": "2026-01"}).text
        check("  the month counts them on their day", "<strong>120</strong>" in month)
        sheet = client.get("/calendar/day.csv", params={"d": "2026-01-15"})
        rows = list(csv.reader(io.StringIO(sheet.text)))
        check("  its CSV: every call, not a page", sheet.status_code == 200 and len(rows) == 121
              and 'filename="calls-2026-01-15.csv"' in sheet.headers.get("content-disposition", ""))
        sheet = client.get("/calendar/day.csv", params={"d": "2026-01-15", "hour": "11"})
        check("  and with the hour, that hour's", len(list(csv.reader(io.StringIO(sheet.text)))) == 61)
        none = client.get("/calendar/day", params={"d": "2026-01-15", "lead": "1"}).text
        check("  none of them became a lead: Became leads finds none, and its CSV is only the header",
              "No calls on this day match" in none and len(client.get(
                  "/calendar/day.csv", params={"d": "2026-01-15", "lead": "1"}).text.strip().splitlines()) == 1)
        check("  and the month by leads says so",
              "No calls became leads in January 2026" in client.get("/calendar", params={"m": "2026-01", "show": "leads"}).text)
    with signed_in("outsider") as outsider:
        check("another workspace never sees that busy day",
              "Busy call" not in outsider.get("/calendar/day", params={"d": "2026-01-15"}).text
              and len(outsider.get("/calendar/day.csv", params={"d": "2026-01-15"}).text.strip().splitlines()) == 1)


def failing_calls(urls, app, cookies: dict) -> None:
    """9 Dec 2026: Sarvam's credit ran out and every call failed (voice_agent/failures.py). Home
    says so in red while the latest call failed, and stops once a call goes through."""
    print("\nHome: calls failing because a paid service stopped serving the agent")

    def write(cid: str, minutes_ago: float, failure: str) -> None:
        asyncio.run(call_records.write(urls.agent, record_from(
            call(cid, "+919800000999", minutes_ago, [], {}), provider="vobiz", greeting="Hello, this is Example Solar.",
            language="en", end_reason="hung up", failure=failure)))

    def signed_in(who: str) -> TestClient:  # sessions from pages(): a new sign-in code would be rate-limited
        client = TestClient(app(), follow_redirects=False)
        client.cookies.update(cookies[who])
        return client

    with signed_in("owner") as client:
        check("signed in", client.get("/").status_code == 200)
        check("no warning while the latest call went through", "Calls are failing" not in client.get("/").text)
        write("CALL-FAILED-1", 3, "Sarvam credit exhausted")
        write("CALL-FAILED-2", 1, "Sarvam credit exhausted")
        home = client.get("/").text
        check("two failed calls since the last good one: the red warning, with how many",
              'class="alert alert-error alert-failing" role="alert"' in home
              and "Calls are failing: Sarvam credit exhausted" in home and "2 calls since" in home, home[-1500:])
        with signed_in("viewer") as viewer:
            check("a viewer sees it too", "Calls are failing: Sarvam credit exhausted" in viewer.get("/").text)
        check("not on the hire page", "Calls are failing" not in client.get("/hire").text)
        with psycopg.connect(urls.admin) as conn:
            stored = conn.execute("SELECT failure FROM calls WHERE provider_call_id = 'CALL-FAILED-2'").fetchone()
        check("calls.failure holds what failed", stored == ("Sarvam credit exhausted",), stored)
        write("CALL-OK-AGAIN", 0.5, "")
        check("a call goes through again: the warning is gone", "Calls are failing" not in client.get("/").text)
    with signed_in("outsider") as outsider:
        write("CALL-FAILED-3", 0.2, "Sarvam API key refused")
        check("another workspace never sees this one's failures", "Calls are failing" not in outsider.get("/").text)


def times() -> None:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from dashboard.schedule import relative, snooze_until
    tz = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 8, 15, 0, tzinfo=tz)
    print("\nhow times and numbers are shown")
    check("call-backs: days, hours and minutes overdue",
          [relative(now - timedelta(**k), now) for k in ({"days": 7}, {"days": 1, "hours": 2}, {"hours": 3}, {"minutes": 25})]
          == ["7 days overdue", "1 day overdue", "3 h overdue", "25 min overdue"])
    check("  and to come", [relative(now + timedelta(**k), now) for k in ({"minutes": 20}, {"hours": 2}, {"hours": 27})]
          == ["in 20 min", "in 2 h", "Tomorrow, 6:00 pm"])
    check("  snoozed: an hour on to the next 5 minutes, or 10 am tomorrow",
          snooze_until("1h", tz, now.replace(minute=7)) == now.replace(hour=16, minute=10)
          and snooze_until("tomorrow", tz, now) == now.replace(day=9, hour=10) and snooze_until("x", tz, now) is None)
    check("today", when(datetime(2026, 12, 8, 9, 5, tzinfo=tz), tz, now) == "9:05 am today")
    check("yesterday", when(datetime(2026, 12, 7, 22, 0, tzinfo=tz), tz, now) == "Yesterday")
    check("this year", when(datetime(2026, 12, 6, 9, 0, tzinfo=tz), tz, now) == "6 Dec")
    check("another year", when(datetime(2025, 12, 6, 9, 0, tzinfo=tz), tz, now) == "6 Dec 2025")
    check("a masked number", mask("+919800000567") == "+91 98••• ••567")


def main() -> None:
    times()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "recordings"
        recordings(root)
        mixing(root)
        example_employee(Path(tmp) / "employees")
        os.environ["EMPLOYEES_DIR"] = str(Path(tmp) / "employees")
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="owner@example.com",
                                   number=NUMBER)
        # The callbacks the agent worked out after the calls (voice_agent/details.py, CALLBACK).
        callbacks = {"CALL-MEENA": time.time() + 26 * 3600, "CALL-ANIL": time.time() - 3 * 3600}
        CALLBACKS.update(callbacks)
        for c, summary, outcome, stem in CALLS:
            asyncio.run(call_records.write(urls.agent, record_from(
                c, provider="vobiz", greeting="Hello, this is Example Solar.", language="en", end_reason="hung up",
                recording_path=stem, summary=summary, outcome=outcome, callback_at=callbacks.get(c["id"]))))
        pages(urls, root, ids)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
