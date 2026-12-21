"""A campaign contact's page (Phase C, 21 Dec 2026): /calls-out/campaigns/<id>/contacts/<contact>.
Against a throwaway database: nothing is dialled, nothing paid, nothing on the network.

  - the results' names link to it, carrying the tab and search;
  - the profile: who, the masked number (never in full), email, company and source where the list
    has them (and no empty lines where it hasn't), the campaign, the AI employee, the outcome, the
    last contact and the tries;
  - the call activity: a contact with two answered calls (numbered, each its own tone, the latest lit
    until another is chosen with ?call=), one with tries nobody answered (counted, not numbered, no
    time invented), one with a retry scheduled, one given up, one not called at all (left out of the
    list, or the campaign not started);
  - the chosen call: its recording (or the words that there isn't one), summary, the answers the
    contact gave (an answer to a question the script no longer has still shown), the transcript with
    speakers and times, the follow-up;
  - ?call= only ever picks one of this contact's own calls (another contact's is ignored);
  - Previous and Next follow the results' order for the tab and search it was opened from, Back goes
    to those results;
  - no such campaign or contact, another workspace's, campaigns off, signed out: nothing shown.

Needs the laptop's Postgres (dev/compose.yaml).

    python test_campaign_contact.py
"""

import json
import re
import struct
import sys
import tempfile
import warnings
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import campaigns  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_campaigns import multipart  # noqa: E402
from test_dashboard_auth import ORIGIN, post, settings, sign_in  # noqa: E402
from voice_agent import campaign_script  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def upload(client, cid: str, data: bytes):
    body, kind = multipart({"csrf": client.cookies.get("cv_csrf")}, "list.csv", data)
    return client.post(f"/calls-out/campaigns/{cid}/upload", content=body, headers={"content-type": kind, "origin": ORIGIN})


def write_recording(root: Path, stem: str) -> None:
    """A two-second recording as the agent writes one: the caller's track, the agent's, the timeline."""
    folder = root / stem.split("/")[0]
    folder.mkdir(parents=True, exist_ok=True)
    for suffix in ("in", "out"):
        with wave.open(str(root / f"{stem}_{suffix}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(struct.pack("<h", 0) * 16000)
    (root / f"{stem}_timeline.json").write_text(json.dumps({"in_starts_at": 0.0, "out": [[0, 0.0]]}))


def pure() -> None:
    print("what the page works from")
    check("stamp: day, month, year, time", campaigns.stamp(datetime(2026, 12, 21, 9, 5, tzinfo=timezone.utc), timezone(timedelta(0))) == "21 Dec 2026, 9:05 am"
          and campaigns.stamp(None, timezone.utc) == "")
    check("duration: seconds, then minutes", campaigns.duration_text(38) == "38s" and campaigns.duration_text(84) == "1m 24s"
          and campaigns.duration_text(None) == "")
    check("email: the value with an @ under a key that says mail",
          campaigns.email_of({"E-mail": "a@b.in", "City": "X"}) == "a@b.in" and campaigns.email_of({"Mail": "no at sign"}) == ""
          and campaigns.email_of({}) == "")
    base = {"opted_out": False, "lead_outcome": None, "outcome": "", "end_reason": "", "failure": ""}
    check("an answered call's tone: opting out first, then its lead, busy only if written, else answered",
          campaigns.attempt_tone({**base, "opted_out": True, "lead_outcome": "booked"}) == "dnc"
          and campaigns.attempt_tone({**base, "lead_outcome": "call_back"}) == "lead"
          and campaigns.attempt_tone({**base, "lead_outcome": "not_interested"}) == "not_interested"
          and campaigns.attempt_tone({**base, "end_reason": "Line BUSY"}) == "busy"
          and campaigns.attempt_tone(base) == "answered" and campaigns.attempt_tone({**base, "outcome": "no_credit"}) == "other")


def pages(urls, recordings: Path) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "1", "CAMPAIGN_CALLS": "1",
                                                 "RECORDINGS_DIR": str(recordings)}), sender=sender, watch_notices=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000093")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id WHERE u.phone = '+919800000093'")[0][0]
        db(urls, "UPDATE workspaces SET timezone = 'Asia/Kolkata' WHERE id = %s", ws)
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        r = post(client, "/calls-out/campaigns", {"name": "Customer calls", "kind": "feedback", "list_source": "customers",
                                                  "declare": "1", "employee_id": str(emp)})
        cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        rows = ["Name,Mobile,Email,Company,Source,Area"]
        rows += [f"P{n},98765000{n:02d},,," for n in range(1, 9)]
        rows[1] = "P1,9876500001,p1@example.in,Kumar Textiles,Website,Nellore"   # everything the page can show
        rows.append("Short,12345,,,,")                                         # left out: not a number
        upload(client, cid, ("\n".join(rows) + "\n").encode())
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s", json.dumps({**campaign_script.playbook("feedback").as_json(), "offer": "our service",
                          "questions": ["How would you rate us from 0 to 10?", "What could we do better?"]}), cid)
        kid = {n: i for n, i in db(urls, "SELECT name, id FROM campaign_contacts WHERE campaign_id = %s", cid)}
        number = {n: m for n, m in db(urls, "SELECT name, number FROM campaign_contacts WHERE campaign_id = %s", cid)}
        now = datetime.now(timezone.utc)

        def call(name, minutes_ago, summary, *, stem="", lead=None, fields=None, turns=(), dnc=False, seconds=75, end_reason="hangup"):
            at = now - timedelta(minutes=minutes_ago)
            cid_ = db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number, to_number,"
                            " started_at, duration_s, summary, end_reason, recording_path) VALUES (%s, %s, 'vobiz', %s, 'outbound', %s,"
                            " '+918047090091', %s, %s, %s, %s, %s) RETURNING id",
                      ws, emp, f"ct-{name}-{minutes_ago}", number[name], at, seconds, summary, end_reason, stem)[0][0]
            if lead:
                db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome) VALUES (%s, %s, %s, %s, %s, %s)",
                   ws, cid_, emp, number[name], json.dumps(fields or {}), lead)
            for n, (who, text) in enumerate(turns):
                db(urls, "INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text, language, at_ms, interrupted, guards)"
                         " VALUES (%s, %s, %s, %s, %s, 'en', %s, false, '{}')", ws, cid_, n, who, text, n * 7000)
            return cid_

        def outbound(name, status, attempts, result_call=None, due=None, result=""):
            closed = now - timedelta(minutes=1) if status in ("done", "gave_up", "cancelled") else None
            db(urls, "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts, last_try_at,"
                     " consent_at, consent_said, result, closed_at, from_number, answered_at, result_call_id, campaign_id, contact_id)"
                     " VALUES (%s, %s, %s, 'campaign', %s, %s, %s, %s, now(), 'Campaign list: customers', %s, %s, '+918047090091', %s, %s, %s, %s)",
               ws, emp, number[name], status, due or now, attempts, now - timedelta(minutes=30) if attempts else None, result, closed,
               now if status == "done" else None, result_call, cid, kid[name])

        print("\nseven people in known states")
        write_recording(recordings, "vobiz/ct-second")
        first = call("P1", 300, "Picked up while driving; asked to be called later.", turns=[("agent", "Hello, this is Swathi, an AI assistant."),
                                                                                           ("caller", "I'm driving, call me later.")])
        second = call("P1", 60, "Rated the service 8 out of 10.", stem="vobiz/ct-second", lead="booked", seconds=84,
                      fields={"name": "P1", "campaign_q1": "8", "campaign_q2": "Faster replies", "campaign_q9": "An old answer"},
                      turns=[("agent", "Hello P1, this is Swathi from the business, an AI assistant."), ("caller", "Yes, go ahead."),
                             ("agent", "How would you rate us from 0 to 10?"), ("caller", "I'd say eight.")])
        outbound("P1", "done", 2, second)
        outbound("P2", "gave_up", 3, result="No answer after every try")
        outbound("P3", "queued", 1, due=now + timedelta(hours=2))
        dnc_call = call("P4", 120, "Asked not to be called again.", turns=[("agent", "Hello."), ("caller", "Don't call me again.")])
        outbound("P4", "done", 1, dnc_call)
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, %s, 'caller', %s)", ws, number["P4"], dnc_call)
        ni_call = call("P5", 90, "Not interested at the moment.", lead="not_interested", fields={"name": "P5"})
        outbound("P5", "done", 1, ni_call)
        outbound("P6", "queued", 0, due=now - timedelta(minutes=5))
        other_call = call("P7", 30, "A different person's call.", turns=[("agent", "Hi."), ("caller", "Secret words of P7.")])
        outbound("P7", "done", 1, other_call)
        db(urls, "UPDATE campaigns SET status = 'running', started_at = now() - interval '1 day' WHERE id = %s", cid)

        def get(name, query=""):
            return client.get(f"/calls-out/campaigns/{cid}/contacts/{kid[name]}{query}")

        print("\nopening it from the results")
        results = client.get(f"/calls-out/campaigns/{cid}?tab=all").text
        check("a name in the results links to the contact's page, carrying the tab",
              f'href="/calls-out/campaigns/{cid}/contacts/{kid["P1"]}?tab=all"' in results and "/conversations/" not in results[results.find("cw-results-table"):])
        search_page = client.get(f"/calls-out/campaigns/{cid}?tab=leads&q=P1").text
        check("  and the search", f'contacts/{kid["P1"]}?tab=leads&amp;q=P1"' in search_page)

        print("\nthe profile")
        r = get("P1", "?tab=all")
        page = r.text
        check("the page opens, for the right contact and campaign", r.status_code == 200 and "<title>Callvilo · P1 · Customer calls</title>" in page
              and "Customer calls" in page and "Swathi" in page)
        check("  the number masked, never in full", "+91 98••• ••001" in page and "9876500001" not in page)
        check("  email, company and the list's source, as the list gave them",
              "p1@example.in" in page and "Kumar Textiles" in page and "Website · " in page and "Our current customers" in page)
        check("  the outcome and the tries", "Booked" in page and "2 of 3 tries" in page and "Last contacted" in page)
        bare = get("P6").text
        check("a contact with none of the optional fields: no empty Email, Company lines", "<dt>Email</dt>" not in bare and "<dt>Company</dt>" not in bare
              and "<dt>Phone</dt>" in bare and "Not contacted yet" in bare)
        check("  nothing styled inline", 'style="' not in page and 'style="' not in bare)

        print("\ncall activity: two answered calls")
        check("both are listed, numbered 1 and 2, with their time, length, direction, employee and summary",
              len(re.findall(r'class="cd-attempt cd-tone-', page)) >= 2 and "Attempt 1" in page and "Attempt 2" in page
              and "Picked up while driving; asked to be called later." in page and "Rated the service 8 out of 10." in page
              and "1m 24s" in page and page.count("Outgoing") >= 2 and "2 tries · 2 with a call record" in page)
        check("  distinct tones: Answered, and a Lead with what it came to",
              "cd-tone-answered" in page and "cd-tone-lead" in page and "Lead: Booked" in page)
        check("  the latest is the one shown, and lit", re.search(r'is-picked"[\s\S]{0,1500}Attempt 2', page) and f"call={second}#details" in page
              and "I&#39;d say eight." in page)
        check("  its summary, transcript, speakers and times", "Hello P1, this is Swathi from the business" in page and "Swathi (AI)" in page
              and "turn-clock" in page and ">0:21<" in page.replace(" ", ""), page[page.find("Transcript"):][:800])
        check("  its answers, the question's own words first, and one for a question since removed",
              "<dt>How would you rate us from 0 to 10?</dt><dd>8</dd>" in page and "<dt>What could we do better?</dt><dd>Faster replies</dd>" in page
              and "<dt>Question 9</dt><dd>An old answer</dd>" in page, page[page.find("Key responses"):][:900])
        check("  the recording, since there is one", f"/conversations/{second}/recording.wav" in page and 'id="call-player"' in page)
        check("  Open full conversation, and the follow-up", f'href="/conversations/{second}"' in page and "Follow-up" in page and "Lead status" in page)
        earlier = get("P1", f"?tab=all&call={first}").text
        check("choosing the first call: it is lit, its own summary and transcript shown, not the other's",
              re.search(r'is-picked"[\s\S]{0,1500}Attempt 1', earlier) and "I&#39;m driving, call me later." in earlier
              and "I&#39;d say eight." not in earlier)
        check("  with no recording, it says so, and no player", "No recording for this call." in earlier and 'id="call-player"' not in earlier)
        check("  no lead: no answers, and why", "the call didn&#39;t become a lead" in earlier or "didn't become a lead" in earlier)

        print("\nthe call chosen can only be this contact's own")
        for label, wanted in (("another contact's call", other_call), ("nothing like a call", "not-a-call"), ("a call that doesn't exist", "00000000-0000-0000-0000-000000000000")):
            stranger = get("P1", f"?call={wanted}").text
            check(f"  {label}: ignored, the latest of this contact shown", "Secret words of P7" not in stranger and "I&#39;d say eight." in stranger)

        print("\nno answer, retry, given up, not called")
        gave = get("P2").text
        check("tries nobody answered: counted, not numbered, no time made up, nothing to show",
              "3 tries where nobody answered" in gave and "Attempt 1" not in gave and "No call to show" in gave and "No more tries" in gave
              and "3 tries · 0 with a call record" in gave)
        retry = get("P3").text
        check("a retry scheduled: its own entry, with the try and the time", "Retry scheduled" in retry and "Try 2 of 3" in retry and re.search(r"From \d", retry)
              and "cd-tone-retry" in retry)
        first_call = get("P6").text
        check("not called yet: a first call scheduled, 'Next in line'", "First call scheduled" in first_call and "Next in line" in first_call
              and "No call to show" in first_call)
        dnc = get("P4").text
        check("do-not-call: the tone and the label, on the header and in the timeline", dnc.count("cd-tone-dnc") >= 3 and "Do-not-call" in dnc)
        ni = get("P5").text
        check("not interested: its tone", "cd-tone-not_interested" in ni and "Not interested" in ni)
        left_out = client.get(f"/calls-out/campaigns/{cid}/contacts/{kid['Short']}")
        check("a contact left out of the list (not a number): the page, the reason, no calls",
              left_out.status_code == 200 and "Left out: Invalid phone number" in left_out.text and "left out of the campaign" in left_out.text
              and "No call to show" in left_out.text)

        print("\nPrevious, Next, and back to the results")
        names = re.findall(r'<td class="cell-name"><a href="[^"]*contacts/([0-9a-f-]+)\?tab=all">(P\d)', client.get(f"/calls-out/campaigns/{cid}?tab=all").text)
        order = [n for _, n in names]
        mid = order[2]
        page = get(mid, "?tab=all").text
        prev_id, next_id = kid[order[1]], kid[order[3]]
        check(f"in the results' own order ({', '.join(order)}): {mid} has {order[1]} before it and {order[3]} after, and says where it is",
              f'contacts/{prev_id}?tab=all"' in page and f'contacts/{next_id}?tab=all"' in page and f"Contact 3 of {len(order)}" in page, page[page.find("cd-nav"):][:700])
        first_page = get(order[0], "?tab=all").text
        last_page = get(order[-1], "?tab=all").text
        check("the first has no Previous link, the last no Next", "is-off" in first_page[first_page.find("cd-nav"):][:500]
              and 'rel="prev"' not in first_page and 'rel="next"' not in last_page and 'rel="prev"' in last_page)
        leads_only = get("P1", "?tab=leads&q=P1").text
        check("opened from a tab and search: those come along, and Back returns to them",
              f'href="/calls-out/campaigns/{cid}?tab=leads&amp;q=P1#results"' in leads_only and "Contact 1 of 1" in leads_only)
        elsewhere = get("P2", "?tab=leads").text
        check("a contact not in that tab: the whole list's order", "of " + str(len(order)) in elsewhere and f"?tab=all" in elsewhere)

        print("\nno such page")
        stranger_ws = db(urls, "INSERT INTO workspaces (name) VALUES ('Other') RETURNING id")[0][0]
        for label, url in (("a contact that isn't a uuid", f"/calls-out/campaigns/{cid}/contacts/nope"),
                           ("a contact that doesn't exist", f"/calls-out/campaigns/{cid}/contacts/00000000-0000-0000-0000-000000000000"),
                           ("a campaign that doesn't exist", f"/calls-out/campaigns/00000000-0000-0000-0000-000000000000/contacts/{kid['P1']}")):
            check(f"{label}: 404", client.get(url).status_code == 404)
        r = post(client, "/calls-out/campaigns", {"name": "Second", "kind": "feedback", "list_source": "customers", "declare": "1", "employee_id": str(emp)})
        second_id = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        check("a contact of another campaign, under this one's address: 404", client.get(f"/calls-out/campaigns/{second_id}/contacts/{kid['P1']}").status_code == 404)
        kept = dict(client.cookies)
        client.cookies.clear()
        check("signed out: sent to sign in", client.get(f"/calls-out/campaigns/{cid}/contacts/{kid['P1']}").status_code == 303)
        client.cookies.update(kept)
        off = create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "0"}), sender=sender, watch_notices=False)
        with TestClient(off, follow_redirects=False) as client_off:
            client_off.cookies = client.cookies
            check("campaigns off: nothing there", client_off.get(f"/calls-out/campaigns/{cid}/contacts/{kid['P1']}").status_code == 404)
        print("\nanother workspace sees none of it (21 Dec 2026)")
        wav_call = db(urls, "SELECT id FROM calls WHERE recording_path = 'vobiz/ct-second'")[0][0]
        before = db(urls, "SELECT (SELECT count(*) FROM campaigns), (SELECT count(*) FROM campaign_contacts), (SELECT count(*) FROM outbound_calls),"
                          " (SELECT status FROM campaigns WHERE id = %s), (SELECT script FROM campaigns WHERE id = %s)", cid, cid)
        mine = dict(client.cookies)
        client.cookies.clear()
        sign_in(client, sender, "9800000095")
        for label, url in (("the contact's page", f"/calls-out/campaigns/{cid}/contacts/{kid['P1']}"),
                           ("the campaign", f"/calls-out/campaigns/{cid}"), ("its report", f"/calls-out/campaigns/{cid}/export.csv"),
                           ("a step of it", f"/calls-out/campaigns/{cid}?step=script"),
                           ("a call's recording", f"/conversations/{wav_call}/recording.wav"), ("a call's conversation", f"/conversations/{wav_call}")):
            r = client.get(url)
            check(f"a stranger asking for {label}: not found, nothing of it in the reply", r.status_code == 404 and "Customer calls" not in r.text and "P1" not in r.text, r.status_code)
        listing = client.get("/calls-out/campaigns").text
        check("  their own campaign list has none of it", "Customer calls" not in listing)
        for action in ("pause", "resume", "stop", "start", "delete", "upload", "script", "edit", "columns", "practice", "test", "list/clear",
                       "export-full.csv"):
            r = post(client, f"/calls-out/campaigns/{cid}/{action}", {"name": "hijack", "offer": "hijack", "kind": "sales", "confirm": "1"})
            check(f"  and posting {action} to it is refused", r.status_code in (400, 403, 404, 405, 409), r.status_code)
        stranger_full = post(client, f"/calls-out/campaigns/{cid}/export-full.csv", {"confirm": "1"})
        check("  an owner of their own workspace asking for this one's full numbers: not found, no numbers, nothing logged",
              stranger_full.status_code == 404 and re.search(r"\+91\d{10}", stranger_full.text) is None
              and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'campaign.exported_full'")[0][0] == 0)
        client.cookies.clear()
        client.cookies.update(mine)
        after = db(urls, "SELECT (SELECT count(*) FROM campaigns), (SELECT count(*) FROM campaign_contacts), (SELECT count(*) FROM outbound_calls),"
                         " (SELECT status FROM campaigns WHERE id = %s), (SELECT script FROM campaigns WHERE id = %s)", cid, cid)
        check("  none of it changed anything: the campaigns, contacts, calls, status and script are as they were", after == before, (before, after))

        db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
        check("a viewer may look", get("P1").status_code == 200)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)

        print("\na campaign not started")
        db(urls, "DELETE FROM outbound_calls WHERE campaign_id = %s", cid)
        db(urls, "UPDATE campaigns SET status = 'draft', started_at = NULL WHERE id = %s", cid)
        draft = get("P1").text
        check("a draft's contact: the profile, and that nothing has been called", "No call to show" in draft and "campaign hasn&#39;t started" in draft.replace("&#39;", "&#39;")
              or "hasn't started" in draft, draft[draft.find("cd-empty"):][:300])


def main() -> None:
    pure()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        pages(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
