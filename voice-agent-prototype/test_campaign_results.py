"""A campaign's monitor and results (Phase B, 21 Dec 2026). Against a throwaway database: nothing is
dialled, nothing paid, nothing on the network. A campaign is given 15 calls in known states, so every
figure on the page can be counted by hand:

  - where each person stands (category_of): lead, not interested, do-not-call, answered with no lead
    (a wrong number is not a lead), not reached, not called yet; opting out comes first;
  - the cards, the rates (reached of those called, leads of those reached) and the progress counts,
    each from the calls themselves, summing to the list;
  - the monitor (running): the six cards, the progress ring and its legend, the next calls in the
    order the dialer takes them, live activity, the table;
  - the results (finished or stopped): the six cards, the outcome doughnut, the reach rate and the
    lead conversion, the five tabs, a search, the key response, Download report;
  - every drawn value is counted from the data (the rings' dash lengths are checked), nothing is
    styled inline (the page's security policy forbids it), and an empty campaign draws without error.

Needs the laptop's Postgres (dev/compose.yaml).

    python test_campaign_results.py
"""

import json
import re
import sys
import warnings
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import campaign_scripts, campaigns  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_campaigns import multipart  # noqa: E402
from test_dashboard_auth import ORIGIN, post, settings, sign_in  # noqa: E402
from voice_agent import campaign_script  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def upload(client, cid: str, data: bytes):
    from test_dashboard_auth import ORIGIN
    body, kind = multipart({"csrf": client.cookies.get("cv_csrf")}, "list.csv", data)
    return client.post(f"/calls-out/campaigns/{cid}/upload", content=body, headers={"content-type": kind, "origin": ORIGIN})


# ---------------------------------------------------------------------------------------- pure

def pure() -> None:
    print("category_of, key_response_of, due_text, try_text")
    row = {"opted_out": False, "status": "done", "lead_id": "L", "outcome": "booked", "attempts": 1, "summary": "", "result": ""}

    def cat(**over):
        return campaigns.category_of({**row, **over})

    check("a lead: done, a lead record, an outcome that is a lead", cat() == "lead")
    check("  call back and just asking too", cat(outcome="call_back") == "lead" and cat(outcome="just_asking") == "lead")
    check("  not interested: its own category, even with a lead record", cat(outcome="not_interested") == "not_interested")
    check("  a wrong number is answered, not a lead", cat(outcome="wrong_number") == "answered")
    check("  done with no lead record: answered", cat(lead_id=None, outcome=None) == "answered")
    check("  opting out comes first, whatever else", cat(opted_out=True) == "dnc" and cat(opted_out=True, outcome="not_interested") == "dnc")
    check("not reached: given up, or tried and waiting for the next try",
          cat(status="gave_up", lead_id=None) == "not_reached" and cat(status="queued", attempts=1, lead_id=None) == "not_reached")
    check("not called yet: waiting with no try, on a call now, or cancelled before any try",
          all(cat(status=s, attempts=0, lead_id=None) == "waiting" for s in ("queued", "calling", "cancelled")))
    check("  a try that was made, then cancelled by Stop, is still not reached", cat(status="cancelled", attempts=1, lead_id=None) == "not_reached")
    check("the categories are exactly these six, in this order",
          list(campaigns.CATEGORIES) == ["lead", "not_interested", "dnc", "answered", "not_reached", "waiting"])

    check("key response: the call's summary when it was answered",
          campaigns.key_response_of({"status": "done", "summary": " Wants a\nsite visit ", "result": "Talked"}) == "Wants a site visit")
    check("  else the dialer's note", campaigns.key_response_of({"status": "done", "summary": "", "result": "Talked"}) == "Talked"
          and campaigns.key_response_of({"status": "gave_up", "summary": "x", "result": "No answer after every try"}) == "No answer after every try")
    long = campaigns.key_response_of({"status": "done", "summary": "word " * 60, "result": ""})
    check("  long ones cut with an ellipsis", len(long) == campaigns.KEY_RESPONSE_CHARS and long.endswith("…"), long)

    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    check("due: now or past is 'Next in line'", campaigns.due_text(now - timedelta(minutes=5), now, IST) == "Next in line")
    check("  later today: the clock; another day: the day too",
          campaigns.due_text(now.replace(hour=15, minute=40), now, IST) == "From 3:40 pm"
          and campaigns.due_text(now.replace(day=22, hour=10, minute=0), now, IST) == "From 22 Dec, 10 am")
    check("tries: the first call, then 'Try 2 of 3'", campaigns.try_text(0, 3) == "First call" and campaigns.try_text(1, 3) == "Try 2 of 3")
    check("the tabs: five, 'calls' the old name of 'all'", list(campaigns.RESULT_TABS) == ["all", "leads", "not_interested", "dnc", "not_reached"]
          and campaigns.TAB_ALIASES == {"calls": "all"})


# ---------------------------------------------------------------------------------------- over HTTP

def kpi(page: str, label: str) -> str | None:
    m = re.search(r'<span class="cw-kpi-n">(\d+)</span><span class="cw-kpi-label">' + re.escape(label), page)
    return m.group(1) if m else None


def card(page: str, heading_id: str) -> str:
    """One card's markup: from its heading to the end of its section."""
    start = page.find(f'id="{heading_id}"')
    return page[start:page.find("</section>", start)]


def dashes(svg: str) -> list[float]:
    return [float(a) for a in re.findall(r'stroke-dasharray="([\d.]+) [\d.]+"', svg)]


def pages(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "1", "CAMPAIGN_CALLS": "1"}),
                     sender=sender, watch_notices=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000092")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id WHERE u.phone = '+919800000092'")[0][0]
        db(urls, "UPDATE workspaces SET timezone = 'Asia/Kolkata' WHERE id = %s", ws)
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        r = post(client, "/calls-out/campaigns", {"name": "Customer calls", "kind": "feedback", "list_source": "customers",
                                                  "declare": "1", "employee_id": str(emp)})
        cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        rows = "".join(f"C{n},98765000{n:02d}\n" for n in range(1, 16))
        upload(client, cid, ("Name,Mobile\n" + rows).encode())
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s", json.dumps(campaign_script.playbook("feedback").as_json()), cid)

        print("\nfifteen calls in known states")
        contacts = {n: i for n, i in db(urls, "SELECT name, id FROM campaign_contacts WHERE campaign_id = %s", cid)}
        now = datetime.now(timezone.utc)
        plan = {  # name: (state, outcome, summary, extra)
            "C1": ("done", "booked", "Booked a site visit for Saturday."),
            "C2": ("done", "call_back", "Asked for a call back on Monday evening."),
            "C3": ("done", "just_asking", "Asked about the price range."),
            "C4": ("done", "not_interested", "Already has a system; not interested."),
            "C5": ("done", "wrong_number", "Wrong number."),
            "C6": ("done", None, "The call dropped after the greeting."),
            "C7": ("done+dnc", None, "Asked not to be called again."),
            "C9": ("gave_up", None, ""), "C10": ("gave_up", None, ""),
            "C11": ("retry", None, ""), "C12": ("due", None, ""), "C13": ("later", None, ""),
            "C14": ("calling", None, ""), "C15": ("cancelled", None, ""),
            "C16": ("done", "booked", ""),
        }
        # C16 sits in the list as row 15's neighbour: add it to the list rows below by renaming C8's contact
        db(urls, "UPDATE campaign_contacts SET name = 'C16' WHERE campaign_id = %s AND name = 'C8'", cid)
        contacts = {n: i for n, i in db(urls, "SELECT name, id FROM campaign_contacts WHERE campaign_id = %s", cid)}
        t = now - timedelta(hours=3)
        for name, (state, outcome, summary) in plan.items():
            t += timedelta(minutes=7)
            contact = contacts[name]
            number = db(urls, "SELECT number FROM campaign_contacts WHERE id = %s", contact)[0][0]
            call = None
            if state.startswith("done"):
                call = db(urls, "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number,"
                                " to_number, started_at, duration_s, summary) VALUES (%s, %s, 'vobiz', %s, 'outbound', '+918047090091',"
                                " %s, %s, 80, %s) RETURNING id", ws, emp, f"res-{name}", number, t, summary)[0][0]
                if outcome:
                    db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome)"
                             " VALUES (%s, %s, %s, %s, '{}', %s)", ws, call, emp, number, outcome)
            status = {"done": "done", "done+dnc": "done", "gave_up": "gave_up", "retry": "queued", "due": "queued",
                      "later": "queued", "calling": "calling", "cancelled": "cancelled"}[state]
            attempts = {"done": 1, "done+dnc": 1, "gave_up": 3, "retry": 1, "calling": 1}.get(state, 0)
            due = {"due": now - timedelta(minutes=10), "retry": now + timedelta(minutes=30), "later": now + timedelta(hours=2)}.get(state, t)
            closed = t + timedelta(seconds=90) if status in ("done", "gave_up", "cancelled") else None
            db(urls, "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts, last_try_at,"
                     " consent_at, consent_said, result, closed_at, from_number, answered_at, result_call_id, campaign_id, contact_id)"
                     " VALUES (%s, %s, %s, 'campaign', %s, %s, %s, %s, now(), 'Campaign list: customers', %s, %s, '+918047090091',"
                     " %s, %s, %s, %s)", ws, emp, number, status, due, attempts, t if attempts else None,
               {"gave_up": "No answer after every try", "done": "Talked", "done+dnc": "Talked"}.get(state, ""), closed,
               t if status == "done" else None, call, cid, contact)
            if state == "done+dnc":  # the caller asks on the call: the opt-out is written after the call row exists
                db(urls, "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, %s, 'caller', %s)", ws, number, call)
        db(urls, "UPDATE campaigns SET status = 'running', started_at = now() - interval '3 hours' WHERE id = %s", cid)

        print("\nthe monitor")
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("Campaign in progress, with the stage bar on Running", "Campaign in progress" in page and "Outcome distribution" not in page
              and re.search(r'is-now"[^>]*>\s*<span class="hs-link">[\s\S]*?hs-name">Running<', page))
        got = {label: kpi(page, label) for label in ("Total contacts", "Calls made", "Reached", "Leads", "Not reached", "Do-not-call")}
        check("six cards, each counted: 15 on the list, 12 called, 8 reached, 4 leads, 3 not reached, 1 do-not-call",
              got == {"Total contacts": "15", "Calls made": "12", "Reached": "8", "Leads": "4", "Not reached": "3", "Do-not-call": "1"}, got)
        check("  the rates beside them: reached 67% of those called, leads 50% of those reached",
              "<small>(67%)</small>" in page and "(50% of reached)" in page)
        ring = card(page, "progress-heading")
        check("the progress ring and its legend: 8 reached, 2 given up, 1 retrying, 1 on a call, 2 waiting; 11 of 15 finished is 73%",
              all(f"<span>{w}</span><strong>{n}</strong>" in ring for w, n in (
                  ("Reached", 8), ("No answer, no more tries", 2), ("Will try again", 1), ("On a call now", 1), ("Waiting to be called", 2)))
              and ">73%</text>" in ring and "11 of 15 on the call list are finished" in ring, ring[:1500])
        lens = dashes(ring)
        check("  the ring's dashes are the shares of 15 (8, 2, 1, 1, 2, 1): " + ", ".join(f"{x:.2f}" for x in lens),
              [round(x, 2) for x in lens] == [53.33, 13.33, 6.67, 6.67, 13.33, 6.67], lens)
        queue = card(page, "queue-heading")
        names = re.findall(r"<strong>(C\d+)</strong>", queue)
        check("next calls: C12 (due), C11 (retry in 30 min), C13 (in 2 hours): the dialer's order", names == ["C12", "C11", "C13"], names)
        check("  each with its try and when", "First call" in queue and "Try 2 of 3" in queue and "Next in line" in queue
              and len(re.findall(r"From ", queue)) == 2 and "3 waiting" in queue, queue[:800])
        activity = card(page, "activity-heading")
        check("live activity: the latest calls with their state, linked when there is a conversation",
              "Calling now" in activity and "Not answered · no more tries" in activity and "Answered · Lead added" in activity
              and "Not interested · Added to do-not-call" in activity and "/conversations/" in activity, activity[-1800:])
        check("the table: five tabs with counts, a key response, next action, call time",
              all(w in page for w in ("All contacts (15)", "Leads (4)", "Not interested (1)", "Do-not-call (1)", "Not reached (3)"))
              and all(w in page for w in (">Key response<", ">Next action<", ">Call time<", "Booked a site visit for Saturday.")))
        check("  nothing styled inline (the page's policy forbids it)", 'style="' not in page)

        print("\nthe tabs and the search")
        def rows_of(url: str) -> list[str]:
            html = client.get(url).text
            table = html[html.find("cw-results-table"):]
            return re.findall(r'<td class="cell-name">(?:<a [^>]*>)?(C\d+)', table)
        check("all: everyone who has a call", sorted(rows_of(f"/calls-out/campaigns/{cid}?tab=all"), key=lambda x: int(x[1:]))
              == [f"C{n}" for n in (1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 16)])
        check("  ?tab=calls, the old name, is the same", rows_of(f"/calls-out/campaigns/{cid}?tab=calls") == rows_of(f"/calls-out/campaigns/{cid}?tab=all"))
        check("leads: the four, and not the not-interested or the wrong number",
              sorted(rows_of(f"/calls-out/campaigns/{cid}?tab=leads")) == ["C1", "C16", "C2", "C3"])
        check("not interested: C4 alone", rows_of(f"/calls-out/campaigns/{cid}?tab=not_interested") == ["C4"])
        check("do-not-call: C7 alone", rows_of(f"/calls-out/campaigns/{cid}?tab=dnc") == ["C7"])
        check("not reached: given up and retrying", sorted(rows_of(f"/calls-out/campaigns/{cid}?tab=not_reached")) == ["C10", "C11", "C9"])
        check("search by name, and by the last digits of a number",
              rows_of(f"/calls-out/campaigns/{cid}?tab=all&q=C9") == ["C9"] and rows_of(f"/calls-out/campaigns/{cid}?tab=all&q=98765000+13") == ["C13"])
        check("  a search with nothing found says so", "No one matches" in client.get(f"/calls-out/campaigns/{cid}?tab=all&q=zzz").text)
        key = client.get(f"/calls-out/campaigns/{cid}?tab=not_reached").text
        check("the key response of one not reached: the dialer's note", "No answer after every try" in key)
        check("  of a call with no summary: what the dialer wrote ('Talked')", "Talked" in client.get(f"/calls-out/campaigns/{cid}?tab=leads").text)

        print("\nstopped: the results")
        db(urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), result = 'The campaign was stopped'"
                 " WHERE campaign_id = %s AND status = 'queued'", cid)  # Stop cancels what waits; a call under way ends as it would
        db(urls, "UPDATE campaigns SET status = 'stopped', finished_at = now() WHERE id = %s", cid)
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("Campaign results, the bar on Results, the report to download",
              "Campaign results" in page and "Download report" in page and re.search(r'is-now"[^>]*>\s*<span class="hs-link">[\s\S]*?hs-name">Results<', page)
              and "Next calls" not in page and "Live activity" not in page)
        got = {label: kpi(page, label) for label in ("Total contacts", "Reached", "Leads", "Not interested", "Do-not-call", "Not reached")}
        check("six cards: 15 on the list, 8 reached, 4 leads, 1 not interested, 1 do-not-call, 3 not reached (two given up, one whose retry was cancelled)",
              got == {"Total contacts": "15", "Reached": "8", "Leads": "4", "Not interested": "1", "Do-not-call": "1", "Not reached": "3"}, got)
        doughnut = card(page, "outcomes-heading")
        counts = {w: int(n) for w, n in re.findall(r"<span>([^<]+)</span><strong>(\d+) <small", doughnut)}
        check("the outcome doughnut's legend: every person once, the six sum to 15", sum(counts.values()) == 15
              and counts.get("Leads") == 4 and counts.get("Not interested") == 1 and counts.get("Do-not-call") == 1
              and counts.get("Answered, no lead") == 2 and counts.get("Not reached") == 3 and counts.get("Not called (stopped)") == 4, counts)
        check("  the shares beside them: leads 27% of the list", ">27%</small>" in doughnut)
        lens = dashes(doughnut)
        check("  its ring's dashes are those shares of 15: 4, 1, 1, 2, 3 and 4 people",
              [round(x, 2) for x in lens] == [26.67, 6.67, 6.67, 13.33, 20.0, 26.67], lens)
        reach = card(page, "reach-heading")
        check("the reach rate: 8 of the 12 called picked up, drawn as that share",
              "<strong>8</strong> of <strong>12</strong>" in reach and ">67%</text>" in reach and [round(x, 2) for x in dashes(reach)] == [66.67], reach[:900])
        conv = card(page, "conv-heading")
        check("the lead conversion: 4 of the 8 reached became leads (50%), and the funnel 15, 12, 8, 4",
              "<strong>4</strong> of <strong>8</strong>" in conv and ">50%</text>" in conv
              and re.findall(r'aria-label="([^"]+): (\d+) of 15"', conv) == [("On the call list", "15"), ("Called", "12"), ("Reached", "8"), ("Leads", "4")], conv[:1500])
        check("  nothing styled inline", 'style="' not in page)
        csv_text = client.get(f"/calls-out/campaigns/{cid}/export.csv").text
        check("Download report: a Key response column, one line per person",
              csv_text.splitlines()[0].startswith("Name,Phone,Status,Outcome,Key response,Interest,Next step,Call time")
              and "Booked a site visit for Saturday." in csv_text and len(csv_text.strip().splitlines()) == 16)

        print("\nhostile content: shown as text, and a spreadsheet won't run it (21 Dec 2026)")
        db(urls, "UPDATE campaign_contacts SET name = %s WHERE id = %s", "=HYPERLINK(\"http://x\",\"hi\")", contacts["C1"])
        db(urls, "UPDATE campaign_contacts SET name = %s WHERE id = %s", "<script>alert(1)</script>", contacts["C2"])
        db(urls, "UPDATE calls SET summary = %s WHERE provider_call_id = 'res-C1'", "+1 formula <img src=x onerror=alert(3)>")
        csv_text = client.get(f"/calls-out/campaigns/{cid}/export.csv").text
        check("the report: a name, a key response starting = or + is written with a leading quote",
              "'=HYPERLINK" in csv_text and "'+1 formula" in csv_text and ",=HYPERLINK" not in csv_text and "\n=HYPERLINK" not in csv_text)
        check("  the phone column, starting +, is left as it is (a masked number, not a formula)", re.search(r",\+91 98••• ••\d{3},", csv_text) is not None)
        page = client.get(f"/calls-out/campaigns/{cid}?tab=all&q=%22%3E%3Cscript%3Ealert(7)%3C%2Fscript%3E").text
        check("a search typed as markup comes back escaped in the box, and nothing runs",
              "<script>alert(7)" not in page and "&gt;&lt;script&gt;alert(7)" in page)
        page = client.get(f"/calls-out/campaigns/{cid}?tab=all").text
        check("names and summaries as markup are text everywhere on the results", "<script>alert(1)" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "<img src=x" not in page)
        for url in (f"/calls-out/campaigns/{cid}/contacts/{contacts['C2']}", f"/calls-out/campaigns/{cid}/contacts/{contacts['C1']}"):
            body = client.get(url).text
            check("  and on the contact page" + (" (the summary)" if url.endswith(str(contacts["C1"])) else ""),
                  "<script>alert(1)" not in body and "<img src=x onerror" not in body and "alert" not in body.replace("&lt;script&gt;alert(1)&lt;/script&gt;", "").replace("onerror=alert(3)", ""))
        db(urls, "UPDATE calls SET summary = %s WHERE provider_call_id = 'res-C3'", "Phone him on 98765 43210 after 5.")
        masked_csv = client.get(f"/calls-out/campaigns/{cid}/export.csv").text
        check("a number said in a summary is masked in the report too (the key response), and in full only in the owner's request",
              "98765 43210" not in masked_csv and "+91 98••• ••210" in masked_csv and "98765 43210" in post(client, f"/calls-out/campaigns/{cid}/export-full.csv", {"confirm": "1"}).text)
        db(urls, "UPDATE campaign_contacts SET name = 'C1' WHERE id = %s", contacts["C1"])
        db(urls, "UPDATE campaign_contacts SET name = 'C2' WHERE id = %s", contacts["C2"])

        print("\nthe report's phone numbers, for every role (21 Dec 2026)")
        FULL = re.compile(r"\+91\d{10}")
        full_url = f"/calls-out/campaigns/{cid}/export-full.csv"
        logged = lambda: db(urls, "SELECT count(*) FROM activity_log WHERE action = 'campaign.exported_full'")[0][0]  # noqa: E731
        asked = lambda body: client.post(full_url, data=body, headers={"origin": ORIGIN})  # noqa: E731  (no token)
        for role in ("owner", "manager", "viewer"):
            db(urls, "UPDATE memberships SET role = %s WHERE workspace_id = %s", role, ws)
            page = client.get(f"/calls-out/campaigns/{cid}").text
            check(f"{role}: the report's link is the masked one; the Full numbers request is offered to the owner alone",
                  f"/calls-out/campaigns/{cid}/export.csv" in page and ("Full numbers…" in page) == (role == "owner")
                  and ("export-full.csv" in page) == (role == "owner"))
            for url in (f"/calls-out/campaigns/{cid}/export.csv", f"/calls-out/campaigns/{cid}/export.csv?numbers=full",
                        f"/calls-out/campaigns/{cid}/export.csv?full=1&full_numbers=1&confirm=1"):
                r = client.get(url)
                check(f"  {role} asking for {url.split('csv')[1] or 'the report'}: masked, none in full",
                      r.status_code == 200 and FULL.search(r.text) is None and "+91 98" in r.text and r.headers.get("cache-control") == "no-store"
                      and "full-numbers" not in r.headers.get("content-disposition", ""))
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
        before = logged()
        r = post(client, full_url, {})
        check("owner, without ticking: refused, nothing given, nothing logged", r.status_code == 400 and FULL.search(r.text) is None and logged() == before)
        r = post(client, full_url, {"confirm": "0"})
        check("  a tick that isn't one: the same", r.status_code == 400 and logged() == before)
        r = asked({"confirm": "1"})
        check("  without the page's token: refused (403), nothing logged", r.status_code == 403 and logged() == before)
        r = client.post(full_url, data={"confirm": "1", "csrf": client.cookies.get("cv_csrf")}, headers={"origin": "https://evil.example"})
        check("  from another site: refused, nothing logged", r.status_code == 403 and logged() == before)
        r = post(client, full_url, {"confirm": "1"})
        full = r.text
        check("owner, ticked: the report with every number in full, as its own file, never cached",
              r.status_code == 200 and len(FULL.findall(full)) == 15 and "full-numbers.csv" in r.headers.get("content-disposition", "")
              and r.headers.get("cache-control") == "no-store" and r.headers["content-type"].startswith("text/csv"))
        row = db(urls, "SELECT actor, target, after FROM activity_log WHERE action = 'campaign.exported_full' ORDER BY at DESC LIMIT 1")
        check("  and it was logged first: who, which campaign, how many", logged() == before + 1 and row and row[0][1] == "Customer calls"
              and row[0][2] == "15 full phone numbers", row)
        check("  the masked report is unchanged by it", FULL.search(client.get(f"/calls-out/campaigns/{cid}/export.csv").text) is None)
        for role in ("manager", "viewer"):
            db(urls, "UPDATE memberships SET role = %s WHERE workspace_id = %s", role, ws)
            r = post(client, full_url, {"confirm": "1"})
            check(f"{role} asking for full numbers: refused (403), no numbers, nothing logged",
                  r.status_code == 403 and FULL.search(r.text) is None and logged() == before + 1, r.status_code)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
        r = post(client, f"/calls-out/campaigns/00000000-0000-0000-0000-000000000000/export-full.csv", {"confirm": "1"})
        check("a campaign that doesn't exist: not found, nothing logged", r.status_code == 404 and logged() == before + 1)
        print("\nwho sees what")
        db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("a viewer sees the results, with no Delete", "Outcome distribution" in page and "Delete this campaign" not in page)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("an owner sees the warning behind the Full numbers button, with the tick",
              "This file will contain your customers" in page and 'name="confirm"' in page and "recorded in Activity" in page)

        print("\nan empty campaign draws without error")
        db(urls, "DELETE FROM do_not_call WHERE workspace_id = %s", ws)
        db(urls, "DELETE FROM outbound_calls WHERE campaign_id = %s", cid)
        for status in ("running", "finished"):
            db(urls, "UPDATE campaigns SET status = %s WHERE id = %s", status, cid)
            r = client.get(f"/calls-out/campaigns/{cid}")
            check(f"{status}, no calls: the page, zeros and no division by zero",
                  r.status_code == 200 and kpi(r.text, "Total contacts") == "0"
                  and ("Nobody is waiting" in r.text if status == "running" else "Outcome distribution" in r.text), r.status_code)

def main() -> None:
    pure()
    with throwaway_database() as urls:
        pages(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
