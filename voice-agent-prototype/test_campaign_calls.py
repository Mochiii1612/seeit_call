"""A campaign's calls (Phase 10c): started from its page, placed by the dialer like callbacks and
reminders, made by the agent from the campaign's script. Against a throwaway database and fakes:
nothing is dialled, nothing paid, nothing on the network.

  - CAMPAIGN_CALLS (config.py): 1 or 0, off in production, and nothing without CAMPAIGNS;
  - call_by: an enquiry may be called from the ordinary number until the end of its 7th day;
  - Start: refused without the flag, for a viewer, without a live employee, a working number or a
    saved script, for sales calls (140 numbers), and when started already; queues one call per
    contact who may be called from the ordinary number (not the do-not-call list, not those needing
    a 140 number), with the owner's word about the list as its consent; logged;
  - the page: what Start will do (or why it can't), then the progress, each contact's call, and
    Pause / Resume / Stop; Calls out's own lists leave campaign calls out;
  - the claim: callbacks and reminders first, a paused campaign holds its calls, one call at a time
    per business, calls past their call_by given up, a stopped campaign's late retry cancelled, a
    campaign with nothing left marked finished;
  - pausing to change the employee moves the calls still waiting to the new one;
  - the agent: outbound_answered returns the campaign's script and the contact's row; the call opens
    and is noted from them and is cut a minute after the script's length;
  - credit (Phase 10d, CREDITS=1): a campaign's reserve (the most one call can cost), what the
    balance covers before Start and while it runs, Start and Resume refused without credit for a
    call, the claim pausing a campaign the balance can't cover (logged as Callvilo), the reserve
    following the voice and the script;
  - opt-outs (Phase 10e): 5 people reached by a business's campaign calls asking not to be called
    within 10 days pause all its running campaigns (logged); inbound callers' and the team's
    additions don't count; Start and Resume then need the owner's tick that they reviewed, which
    starts the count again;
  - test calls (15 Dec): the button only for a workspace switched on (campaign_tests.switch, as
    ./deploy.sh campaign-tests does), the first 5 callable contacts called one at a time (a mock
    dials nobody here: each comes back unanswered, on its one try), 20 a day, only between 9 AM and
    8:30 PM; kept out of a started campaign's counts;
  - a campaign call's answers: its questions noted as details (campaign_q1...), a campaign call the
    person spoke on always a lead, the answers on the conversation page under the questions and in
    the campaign's tables.

Needs the laptop's Postgres (dev/compose.yaml).

    python test_campaign_calls.py
"""

import re
import asyncio
import json
import re
import sys
import warnings
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM, end_call, phone_call  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import calls_out, campaign_scripts, campaign_tests, campaigns, dialer, leads  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_campaigns import multipart  # noqa: E402
from test_dashboard_auth import ORIGIN, post, settings, sign_in  # noqa: E402
from voice_agent import call_records, campaign_script, outbound, pricing, telephony  # noqa: E402
from voice_agent.call_records import Route, record_from  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")
TODAY = datetime.now(IST).date()


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def claim(urls, now: datetime, credit: bool = False) -> list:
    """The dialer's claim; `credit`: as with CREDITS=1 (a call needs 2 minutes at ₹7, dialer.min_balance)."""
    with psycopg.connect(urls.dashboard, autocommit=True) as conn:
        return [r[0] for r in conn.execute("SELECT id FROM claim_due_callbacks(%s, 5, %s, %s)",
                                           (now, 1400 if credit else 0, credit)).fetchall()]


def upload(client: TestClient, cid: str, data: bytes):
    body, kind = multipart({"csrf": client.cookies.get("cv_csrf")}, "list.csv", data)
    return client.post(f"/calls-out/campaigns/{cid}/upload", content=body, headers={"content-type": kind, "origin": ORIGIN})


def working_day(after: int) -> datetime:
    """11 am India time on the first Monday-to-Saturday at least `after` days from today."""
    day = TODAY + timedelta(days=after)
    while day.isoweekday() == 7:
        day += timedelta(days=1)
    return datetime.combine(day, time(11, 0), IST)


# ---------------------------------------------------------------------------------------- pure

def pure() -> None:
    print("CAMPAIGN_CALLS")
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@127.0.0.1/x", "CALLVILO_SECRET": "s" * 40,
            "OTP_SENDER": "dev"}
    check("a laptop: on with CAMPAIGNS", load_dashboard_settings({**base, "CAMPAIGNS": "1"}).campaign_calls_on)
    check("  nothing without CAMPAIGNS", not load_dashboard_settings({**base, "CAMPAIGNS": "0"}).campaign_calls_on)
    check("  0 turns it off", not load_dashboard_settings({**base, "CAMPAIGNS": "1", "CAMPAIGN_CALLS": "0"}).campaign_calls_on)
    try:
        load_dashboard_settings({**base, "CAMPAIGN_CALLS": "yes"})
        check("  'yes' refused", False)
    except ConfigError as exc:
        check("  'yes' refused", "CAMPAIGN_CALLS" in str(exc))

    print("\ncall_by: an enquiry's 7 days")
    by = campaigns.call_by("enquiries", date(2026, 12, 10), IST)
    check("enquired 10 Dec: callable until midnight starting 18 Dec, India time",
          by == datetime(2026, 12, 18, 0, 0, tzinfo=IST), by)
    check("  as needs_140 counts it: on day 7 still ordinary, on day 8 a 140 number",
          campaigns.needs_140("follow_up", "enquiries", date(2026, 12, 10), date(2026, 12, 17)) == ""
          and campaigns.needs_140("follow_up", "enquiries", date(2026, 12, 10), date(2026, 12, 18)) != "")
    check("  customers, people who opted in: no limit", campaigns.call_by("customers", date(2026, 12, 10), IST) is None
          and campaigns.call_by("opted_in", None, IST) is None)
    check("why a call was made: 'a campaign call'", leads.why_called("campaign") == "a campaign call")

    print("\nthe agent's side, from outbound_answered's row")
    script = campaign_script.playbook("follow_up").as_json()
    row = {"purpose": "campaign", "name": "Ravi 2", "campaign_kind": "follow_up", "campaign_script": {**script, "max_minutes": 4},
           "contact_related_on": date(2026, 12, 12), "contact_fields": {"City": "Nellore", "Empty": ""}}
    part = outbound._campaign_part(row)
    check("its script, and the contact as the list has them (a name with digits not said; empty columns left out)",
          part["script"].max_minutes == 4 and part["contact"] == campaign_script.Contact(
              name="", related_on="12 December 2026", fields={"City": "Nellore"}) and part["language"] == "en", part)
    bad = outbound._campaign_part({**row, "campaign_script": "not json", "campaign_kind": "nonsense", "name": "Ravi"})
    check("  a script that can't be read: the kind's playbook (an unknown kind: sales); the name said",
          bad["script"] == campaign_script.playbook("sales") and bad["contact"].name == "Ravi")
    check("  a callback: nothing of a campaign", outbound._campaign_part({"purpose": "callback"}) == {})
    ctx = outbound.Outbound(id="x", workspace_id=None, employee_id=None, to_number="", purpose="campaign",
                            consent_at=None, **part)
    check("cut a minute after the script's 4 minutes; other calls: no such limit",
          outbound.campaign_limit_s(ctx) == 300 and outbound.campaign_limit_s(None) is None
          and outbound.campaign_limit_s(outbound.Outbound(id="x", workspace_id=None, employee_id=None, to_number="",
                                                          purpose="callback", consent_at=None)) is None)


# ---------------------------------------------------------------------------------------- over HTTP and the queue

def pages(urls) -> None:
    sender = FakeSender()

    def app(**extra):
        return create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "1", "CAMPAIGN_CALLS": "1", **extra}),
                          sender=sender, watch_notices=False)

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, "9800000091")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE u.phone = '+919800000091'")[0][0]
        db(urls, "UPDATE workspaces SET timezone = 'Asia/Kolkata' WHERE id = %s", ws)
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090091', %s)", ws, emp)
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919000000095', 'team')", ws)

        print("\nbefore Start")
        r = post(client, "/calls-out/campaigns", {"name": "December follow-ups", "kind": "follow_up",
                                                  "list_source": "enquiries", "declare": "1", "employee_id": str(emp)})
        cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        d2, d5, d30 = ((TODAY - timedelta(days=n)).strftime("%d/%m/%Y") for n in (2, 5, 30))
        upload(client, cid, (f"Name,Mobile,Enquiry date,City\nRavi,9876543210,{d2},Nellore\nAsha,9123456789,{d5},Kavali\n"
                             f"Kiran,9000000093,{d30},\nBlocked,9000000095,{d2},\n").encode())
        page = client.get(f"/calls-out/campaigns/{cid}?step=review").text
        check("no 'calls aren't on' note with calling on; Start waits for the saved script",
              "Campaign calls aren't switched on" not in page and "Start campaign (queue calls)" in page
              and "Read the script through and save it first" in page and 'action="/calls-out/campaigns/' + cid + '/start"' not in page)
        r = post(client, f"/calls-out/campaigns/{cid}/start", {})
        check("  posted anyway: refused, with why", r.status_code == 400 and "save it before starting" in r.text)
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s",
           json.dumps(campaign_script.playbook("follow_up").as_json()), cid)
        page = client.get(f"/calls-out/campaigns/{cid}?step=review").text
        check("script saved: the review says who is called, from which number, when, and who isn't",
              "<dt>Contact list</dt><dd>2 contacts (of 4)</dd>" in page and "+91 80••• ••091" in page
              and 'action="/calls-out/campaigns/' + cid + '/start"' in page
              and "Mon to Sat, 10 am to 7 pm" in page and "Up to 3 tries each, 2 hours apart" in page
              and "1 needs a 140 number and won't be called" in page and "within 7 days of their enquiry" in page, page[page.find('id="calls"'):][:1500])

        for change, undo, why in (
                ("UPDATE employees SET status = 'draft' WHERE id = %s", "UPDATE employees SET status = 'live' WHERE id = %s",
                 "Swathi isn&#39;t live"),
                ("UPDATE phone_numbers SET rent_stopped_at = now() WHERE employee_id = %s",
                 "UPDATE phone_numbers SET rent_stopped_at = NULL WHERE employee_id = %s", "no working phone number")):
            db(urls, change, emp)
            r = post(client, f"/calls-out/campaigns/{cid}/start", {})
            check(f"refused: {why.replace('&#39;', chr(39))}", r.status_code == 400 and why in r.text
                  and why in client.get(f"/calls-out/campaigns/{cid}?step=review").text)
            db(urls, undo, emp)
        with TestClient(app(CAMPAIGN_CALLS="0"), follow_redirects=False) as off:
            off.cookies = client.cookies
            page = off.get(f"/calls-out/campaigns/{cid}?step=review").text
            check("CAMPAIGN_CALLS off: the note, no Start, and a post refused",
                  "Campaign calls aren't switched on" in page and 'action="/calls-out/campaigns/' + cid + '/start"' not in page
                  and post(off, f"/calls-out/campaigns/{cid}/start", {}).status_code == 400)
            db(urls, "UPDATE workspaces SET campaign_tests = true WHERE id = %s", ws)
            page = off.get("/calls-out/campaigns").text
            check("  with test calls on: the list's banner says only test calls are made yet",
                  "Only test calls are made yet." in page and "No calls are made yet." not in page)
            db(urls, "UPDATE workspaces SET campaign_tests = false WHERE id = %s", ws)
        db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
        check("a viewer: no Start, and a post refused", f"/calls-out/campaigns/{cid}/start" not in client.get(f"/calls-out/campaigns/{cid}?step=review").text
              and post(client, f"/calls-out/campaigns/{cid}/start", {}).status_code == 403)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
        check("no CSRF token: refused", post(client, f"/calls-out/campaigns/{cid}/start", {}, csrf=False).status_code == 403)
        check("nothing queued by any of that", db(urls, "SELECT count(*) FROM outbound_calls") == [(0,)])

        print("\nStart")
        r = post(client, f"/calls-out/campaigns/{cid}/start", {})
        check("started: back to its calls", r.status_code == 303 and r.headers["location"].endswith("?started=2#calls"), r.headers)
        rows = db(urls, "SELECT k.name, o.purpose, o.status, o.employee_id, o.consent_at = g.declared_at, o.consent_said,"
                        " o.call_by, o.lead_id FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                        " JOIN campaigns g ON g.id = o.campaign_id ORDER BY k.row_n")
        check("Ravi and Asha queued (not Kiran: 30 days; not the do-not-call number), each until its 7 days end",
              rows == [(n, "campaign", "queued", emp, True, "Campaign list: people who enquired",
                        datetime.combine(TODAY - timedelta(days=ago) + timedelta(days=8), time(0), IST), None)
                       for n, ago in (("Ravi", 2), ("Asha", 5))], rows)
        check("  running, who started it and when, logged",
              db(urls, "SELECT status, started_at IS NOT NULL, started_by IS NOT NULL FROM campaigns WHERE id = %s", cid)
              == [("running", True, True)]
              and db(urls, "SELECT after FROM activity_log WHERE action = 'campaign.started'") == [("2 to call",)])
        page = client.get(r.headers["location"]).text
        calls_tab = client.get(f"/calls-out/campaigns/{cid}?tab=calls").text
        check("  its page: started, the counts, Pause and Stop; each contact's call",
              "Campaign started: 2 calls are waiting" in page and "Campaign in progress" in page
              and "<strong>0 / 2</strong>" in page and "/pause" in page and "/stop" in page and "/resume" not in page
              and "All contacts (2)" in page and calls_tab.count('<span class="chip cw-out">Waiting</span>') == 2,
              page[page.find('id="calls"'):][:1200])
        check("  Calls out's own lists leave them out", "98••• ••210" not in client.get("/calls-out").text)
        r = post(client, f"/calls-out/campaigns/{cid}/start", {})
        check("started again: refused", r.status_code == 400 and "already started" in r.text
              and db(urls, "SELECT count(*) FROM outbound_calls") == [(2,)])
        check("its script can't change while it runs", post(client, f"/calls-out/campaigns/{cid}/script", {}).status_code == 400)

        print("\nthe dialer's claim")
        when = working_day(1)
        check("(the business's hours: its defaults, written on Start)",
              db(urls, "SELECT callbacks_on, from_time, max_attempts FROM callout_settings WHERE workspace_id = %s", ws)
              == [(False, time(10, 0), 3)])
        check("paused: none", post(client, f"/calls-out/campaigns/{cid}/pause", {}).status_code == 303
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("paused",)] and claim(urls, when) == [])
        page = client.get(f"/calls-out/campaigns/{cid}?done=paused").text
        check("  its page: paused, Resume", "Calls paused." in page and "/resume" in page and "/pause" not in page)
        check("  pausing again: refused", post(client, f"/calls-out/campaigns/{cid}/pause", {}).status_code == 400)
        other = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Divya', 'live') RETURNING id", ws)[0][0]
        db(urls, "UPDATE phone_numbers SET employee_id = %s WHERE workspace_id = %s", other, ws)
        fields = {**{k: v for k, v in campaign_script.playbook("follow_up").as_json().items()
                     if k in ("close", "offer", "opening", "language")},
                  "offer": "rooftop solar", "max_minutes": "4", "employee_id": str(other)}
        r = post(client, f"/calls-out/campaigns/{cid}/script", fields)
        check("paused, the employee changed with the script: the calls waiting move to Divya",
              r.status_code == 303 and db(urls, "SELECT DISTINCT employee_id FROM outbound_calls") == [(other,)], r.text[:300])
        with TestClient(app(CAMPAIGN_CALLS="0"), follow_redirects=False) as off:
            off.cookies = client.cookies
            check("  CAMPAIGN_CALLS off: it can't be resumed", post(off, f"/calls-out/campaigns/{cid}/resume", {}).status_code == 400)
        check("resumed", post(client, f"/calls-out/campaigns/{cid}/resume", {}).status_code == 303
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("running",)])

        db(urls, "UPDATE callout_settings SET callbacks_on = true, on_since = now() WHERE workspace_id = %s", ws)
        call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at)"
                        " VALUES (%s, 'vobiz', 'cb-1', 'inbound', '+919800000097', now()) RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome, callback_at)"
                 " VALUES (%s, %s, %s, '+919800000097', '{\"name\": \"Meena\"}', 'call_back', %s)",
           ws, call, other, when - timedelta(minutes=30))
        callback = db(urls, "SELECT id FROM outbound_calls WHERE purpose = 'callback'")[0][0]
        check("a callback due later than the campaign's calls goes first", claim(urls, when) == [callback])
        check("  one call at a time per business: nothing more while it is under way", claim(urls, when) == [])
        db(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE id = %s", callback)
        first = claim(urls, when)
        ravi_id = db(urls, "SELECT o.id FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                           " WHERE k.name = 'Ravi'")[0][0]
        check("then a campaign call, from Divya's number", len(first) == 1
              and db(urls, "SELECT purpose, status, from_number FROM outbound_calls WHERE id = %s", first[0])
              == [("campaign", "calling", "+918047090091")])

        print("\nthe agent answers it")
        db(urls, "UPDATE outbound_calls SET status = CASE WHEN id = %s THEN 'calling' ELSE 'queued' END,"
                 " attempts = CASE WHEN id = %s THEN 1 ELSE 0 END WHERE purpose = 'campaign'", ravi_id, ravi_id)
        placed = asyncio.run(outbound.answered(urls.agent, str(ravi_id), "u-1"))
        check("Ravi: the campaign's script, and his row of the list",
              placed is not None and placed.campaign and placed.contact.name == "Ravi"
              and placed.contact.related_on == f"{(TODAY - timedelta(days=2)).day} {TODAY - timedelta(days=2):%B %Y}"
              and placed.contact.fields == {"City": "Nellore"} and placed.language == "en"
              and placed.script.max_minutes == 4 and placed.script.offer == "rooftop solar"
              and placed.books, placed)  # a follow-up's goal is a booking
        line, lang = outbound.opening(placed, "Divya", "Example Solar", "en")
        note = outbound.note(placed, "Example Solar")
        check("  it opens with who is calling, that it is an AI, and asks for Ravi; noted as a campaign call",
              "Divya" in line and "Ravi" in line and "AI" in line and lang == "en"
              and "a call you are making for a campaign of Example Solar" in note and "City: Nellore" in note, (line, note))
        check("  answered once only", asyncio.run(outbound.answered(urls.agent, str(ravi_id), "u-1")) is None)

        async def agent_claims() -> tuple:
            phone, wire = phone_call(FakeLLM())
            phone.router = type("R", (), {"url": urls.agent})()
            db(urls, "UPDATE outbound_calls SET answered_at = NULL WHERE id = %s", ravi_id)
            ok = await phone.claim_outbound(telephony.CallStarted(
                call_id="C-1", stream_id="S", from_number="919876543210", to_number="918047090091", sample_rate=8000,
                summary="", direction="outbound", outbound_id=str(ravi_id)))
            got = (ok, phone.max_seconds, phone.length_limit_s())
            await end_call(phone)
            return got
        got = asyncio.run(agent_claims())
        check("  the call is cut a minute after its 4 minutes", got[0] and got[1] == 300 and got[2] == 300.0, got)
        page = client.get(f"/calls-out/campaigns/{cid}?tab=calls").text
        check("  its page: calling now", "<small>1 on a call now</small>" in page
              and '<span class="chip cw-out">Calling now</span>' in page)

        print("\nending")
        lead_call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at)"
                             " VALUES (%s, 'vobiz', 'out-1', 'outbound', '+919876543210', now()) RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome)"
                 " VALUES (%s, %s, %s, '+919876543210', '{}', 'not_interested')", ws, lead_call, other)
        db(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now(), result_call_id = %s,"
                 " result = 'Talked: not interested' WHERE id = %s", lead_call, ravi_id)
        page = client.get(f"/calls-out/campaigns/{cid}?tab=calls").text
        ravi_k = db(urls, "SELECT id FROM campaign_contacts WHERE campaign_id = %s AND name = 'Ravi'", cid)[0][0]
        check("Ravi reached: his name opens his contact page (21 Dec 2026), with what he said; counted",
              f'<a href="/calls-out/campaigns/{cid}/contacts/{ravi_k}?tab=all">Ravi</a>' in page
              and '<span class="cw-kpi-n">1</span><span class="cw-kpi-label">Reached' in page
              and ">Not interested</span>" in page, page[page.find('cw-kpis'):][:1500])
        check("  and the contact page leads on to the full conversation",
              f'href="/conversations/{lead_call}"' in client.get(f"/calls-out/campaigns/{cid}/contacts/{ravi_k}").text)
        asha_by = db(urls, "SELECT call_by FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                           " WHERE k.name = 'Asha'")[0][0]
        late = working_day((asha_by.astimezone(IST).date() - TODAY).days)
        check("Asha, past her 7 days: given up, not called", claim(urls, late) == []
              and db(urls, "SELECT o.status, o.result FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                           " WHERE k.name = 'Asha'") == [("gave_up", "Not reached while their enquiry was recent (7 days)")])
        claim(urls, late)
        check("  nothing left: the campaign is finished", db(
            urls, "SELECT status, finished_at IS NOT NULL FROM campaigns WHERE id = %s", cid) == [("finished", True)])
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("  its page: finished, no Pause or Stop, Delete offered",
              "Finished" in page and "/pause" not in page and "/stop" not in page and "Delete this campaign" in page)
        check("  a finished campaign: nothing to stop, its script fixed",
              post(client, f"/calls-out/campaigns/{cid}/stop", {}).status_code == 400
              and post(client, f"/calls-out/campaigns/{cid}/script", fields).status_code == 400)

        print("\nStop")
        r = post(client, "/calls-out/campaigns", {"name": "Customers", "kind": "feedback", "list_source": "customers",
                                                  "declare": "1", "employee_id": str(other)})
        stop_id = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        upload(client, stop_id, b"Name,Mobile\nGopal,9876500001\nLatha,9876500002\n")
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s",
           json.dumps(campaign_script.playbook("feedback").as_json()), stop_id)
        check("a customers list: no 7-day limit", post(client, f"/calls-out/campaigns/{stop_id}/start", {}).status_code == 303
              and db(urls, "SELECT count(*), count(call_by) FROM outbound_calls WHERE campaign_id = %s", stop_id) == [(2, 0)])
        busy = claim(urls, when)
        r = post(client, f"/calls-out/campaigns/{stop_id}/stop", {})
        check("stopped: the call waiting cancelled, the one under way left to end, logged",
              r.status_code == 303 and r.headers["location"].endswith("?done=stopped#calls")
              and db(urls, "SELECT status, result FROM outbound_calls WHERE campaign_id = %s AND id <> %s", stop_id, busy[0])
              == [("cancelled", "The campaign was stopped")]
              and db(urls, "SELECT status, finished_at IS NOT NULL FROM campaigns WHERE id = %s", stop_id) == [("stopped", True)]
              and db(urls, "SELECT after FROM activity_log WHERE action = 'campaign.stopped'") == [("1 calls cancelled",)])
        db(urls, "UPDATE outbound_calls SET status = 'queued' WHERE id = %s", busy[0])  # its try ended: a retry queued
        check("  that try's retry: cancelled at the next claim, never placed", claim(urls, when) == []
              and db(urls, "SELECT status FROM outbound_calls WHERE id = %s", busy[0]) == [("cancelled",)])
        check("  it can't be resumed or started again", post(client, f"/calls-out/campaigns/{stop_id}/resume", {}).status_code == 400
              and post(client, f"/calls-out/campaigns/{stop_id}/start", {}).status_code == 400)
        check("  its page: stopped, Delete offered", "Stopped" in client.get(f"/calls-out/campaigns/{stop_id}").text
              and "Campaign stopped." in client.get(f"/calls-out/campaigns/{stop_id}?done=stopped").text)
        check("  deleted: its calls stay in the history, without it",
              post(client, f"/calls-out/campaigns/{stop_id}/delete", {}).status_code == 303
              and db(urls, "SELECT count(*), count(campaign_id) FROM outbound_calls WHERE purpose = 'campaign'"
                           " AND to_number LIKE '+9198765000%%'") == [(2, 0)])

        print("\nsales calls")
        r = post(client, "/calls-out/campaigns", {"name": "Offer", "kind": "sales", "list_source": "customers",
                                                  "declare": "1", "employee_id": str(other)})
        sales = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        upload(client, sales, b"Name,Mobile\nGopal,9876500001\n")
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s", json.dumps(campaign_script.playbook("sales").as_json()), sales)
        r = post(client, f"/calls-out/campaigns/{sales}/start", {})
        check("can't start: a 140-series number is needed", r.status_code == 400 and "140-series number" in r.text
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", sales) == [("draft",)])

        print("\nanother workspace")
        with TestClient(app(), follow_redirects=False) as outsider:
            sign_in(outsider, sender, "9800000092")
            got = [post(outsider, f"/calls-out/campaigns/{cid}/{verb}", {}).status_code
                   for verb in ("start", "pause", "resume", "stop")]
            check("can't start, pause, resume or stop it", all(code in (400, 403, 404) for code in got)
                  and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("finished",)], got)


def credit(urls) -> None:
    print("\ncredit (Phase 10d): the reserve")
    prices = pricing.load_pricing()
    three = campaign_script.Script(**{**campaign_script.playbook("follow_up").__dict__, "max_minutes": 3})
    check("a 3-minute script: up to 4 minutes (the grace), ₹20 in a Starter voice, ₹28 in a Premium one",
          campaign_scripts.reserve_of(prices, three, "sarvam") == 4 * prices.per_minute["standard"] == 2000
          and campaign_scripts.reserve_of(prices, three, "cartesia") == 4 * prices.per_minute["premium"] == 2800)
    check("what ₹30 covers of 3 calls at ₹20: at least 1, not all; ₹0: none; no reserve known: all",
          campaigns.coverage(3000, 2000, 3) == {"balance": 3000, "reserve": 2000, "count": 3, "covers": 1, "all": False}
          and campaigns.coverage(-500, 2000, 3)["covers"] == 0 and campaigns.coverage(0, 0, 3)["all"])

    sender = FakeSender()
    app = create_app(settings(urls.dashboard, CALLS_OUT="1", CAMPAIGNS="1", CAMPAIGN_CALLS="1", CREDITS="1"),
                     sender=sender, watch_notices=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000094")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE u.phone = '+919800000094'")[0][0]
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status, voice) VALUES"
                       " (%s, 'Swathi', 'live', '{\"backend\": \"sarvam\", \"speaker\": \"x\"}') RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090094', %s)", ws, emp)
        r = post(client, "/calls-out/campaigns", {"name": "Feedback", "kind": "feedback", "list_source": "customers",
                                                  "declare": "1", "employee_id": str(emp)})
        cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        upload(client, cid, b"Name,Mobile\nGopal,9876500011\nLatha,9876500012\nRavi,9876500013\n")
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s",
           json.dumps({**campaign_script.playbook("feedback").as_json(), "max_minutes": 3}), cid)

        print("\ncredit: before Start")
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("no credit: Start says so, and isn't offered",
              "Add credit first: one call can cost up to ₹20 and you have ₹0." in page
              and f"/calls-out/campaigns/{cid}/start" not in page, page[page.find('id="calls"'):][:900])
        r = post(client, f"/calls-out/campaigns/{cid}/start", {})
        check("  posted anyway: refused, nothing queued", r.status_code == 400 and "Add credit first" in r.text
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("draft",)])
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'topup', 3000, 'test')", ws)
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("₹30: covers at least 1 of the 3, and says it pauses when short",
              "Your ₹30 covers at least 1 (₹20 a call at most); it pauses when short" in page, page[page.find('id="calls"'):][:1500])
        r = post(client, f"/calls-out/campaigns/{cid}/start", {})
        check("started, its reserve stored", r.status_code == 303
              and db(urls, "SELECT status, reserve_paise, paused_reason FROM campaigns WHERE id = %s", cid)
              == [("running", 2000, "")])
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("  its page: what the credit covers of the calls left",
              "covers at least 1 of the 3 calls left (up to ₹20 each)" in page)

        print("\ncredit: running short")
        when = working_day(1)
        first = claim(urls, when, credit=True)
        check("₹30: a call placed", len(first) == 1)
        db(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE id = %s", first[0])
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'adjustment', -1500, 'that call')", ws)
        check("₹15 left, under the ₹20 a call can cost: nothing placed", claim(urls, when, credit=True) == [])
        check("  the campaign paused for credit, and logged as Callvilo",
              db(urls, "SELECT status, paused_reason FROM campaigns WHERE id = %s", cid) == [("paused", "credit")]
              and db(urls, "SELECT actor, target, after FROM activity_log WHERE action = 'campaign.paused' AND workspace_id = %s", ws)
              == [("Callvilo", "Feedback", "Out of credit (a call can cost up to ₹20.00)")])
        check("  its calls still waiting, no tries used",
              db(urls, "SELECT count(*) FROM outbound_calls WHERE campaign_id = %s AND status = 'queued' AND attempts = 0", cid)
              == [(2,)])
        page = client.get(f"/calls-out/campaigns/{cid}").text
        check("  its page: paused, out of credit; add credit, then resume",
              "Paused: out of credit" in page and "Your ₹15 of credit doesn't cover another call (up to ₹20 each)" in page
              and "/resume" in page, page[page.find('id="calls"'):][:1200])
        r = post(client, f"/calls-out/campaigns/{cid}/resume", {})
        check("  resumed with ₹15: refused", r.status_code == 400 and "Add credit first: one call can cost up to ₹20 and you have ₹15." in r.text
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("paused",)])
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'topup', 5000, 'test')", ws)
        r = post(client, f"/calls-out/campaigns/{cid}/resume", {})
        check("₹65: resumed", r.status_code == 303
              and db(urls, "SELECT status, paused_reason FROM campaigns WHERE id = %s", cid) == [("running", "")])
        check("  and covers both calls left", "covers the 2 calls left" in client.get(f"/calls-out/campaigns/{cid}").text)

        print("\ncredit: the reserve follows the voice and the script")
        check("paused by the owner: paused_reason 'owner', never paused for credit while ₹65 covers a call",
              post(client, f"/calls-out/campaigns/{cid}/pause", {}).status_code == 303
              and db(urls, "SELECT paused_reason FROM campaigns WHERE id = %s", cid) == [("owner",)])
        db(urls, "UPDATE employees SET voice = '{\"backend\": \"cartesia\", \"speaker\": \"x\"}' WHERE id = %s", emp)
        post(client, f"/calls-out/campaigns/{cid}/resume", {})
        check("a Premium voice: resumed at ₹28 a call", db(urls, "SELECT status, reserve_paise FROM campaigns WHERE id = %s", cid)
              == [("running", 2800)])
        post(client, f"/calls-out/campaigns/{cid}/pause", {})
        fields = {**{k: v for k, v in campaign_script.playbook("feedback").as_json().items()
                     if k in ("close", "opening", "language")}, "offer": "our service", "max_minutes": "5"}
        r = post(client, f"/calls-out/campaigns/{cid}/script", fields)
        check("  paused, a 5-minute script saved: ₹42 a call (6 minutes at ₹7)", r.status_code == 303
              and db(urls, "SELECT reserve_paise FROM campaigns WHERE id = %s", cid) == [(4200,)], r.text[:300])
        db(urls, "UPDATE campaigns SET status = 'running', paused_reason = '' WHERE id = %s", cid)
        db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'adjustment', -3000, 'calls')", ws)
        check("  ₹35 left, under ₹42: paused for credit at the next claim", claim(urls, when, credit=True) == []
              and db(urls, "SELECT status, paused_reason FROM campaigns WHERE id = %s", cid) == [("paused", "credit")])
        db(urls, "UPDATE campaigns SET status = 'running', paused_reason = '' WHERE id = %s", cid)
        check("CREDITS off (no check): never paused for credit, its calls placed", len(claim(urls, when)) == 1
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid) == [("running",)])


def optouts(urls) -> None:
    print("\nopt-outs (Phase 10e)")
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, CALLS_OUT="1", CAMPAIGNS="1", CAMPAIGN_CALLS="1"), sender=sender,
                     watch_notices=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000096")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE u.phone = '+919800000096'")[0][0]
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090096', %s)", ws, emp)

        def campaign(name: str, first: int) -> str:
            r = post(client, "/calls-out/campaigns", {"name": name, "kind": "feedback", "list_source": "customers",
                                                      "declare": "1", "employee_id": str(emp)})
            cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
            upload(client, cid, ("Name,Mobile\n" + "".join(f"P{n},98765{n:05d}\n" for n in range(first, first + 8))).encode())
            db(urls, "UPDATE campaigns SET script = %s WHERE id = %s",
               json.dumps(campaign_script.playbook("feedback").as_json()), cid)
            return cid

        def count() -> int:
            with psycopg.connect(urls.dashboard, autocommit=True) as conn:
                conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws),))
                return conn.execute("SELECT campaign_optouts(%s, now())", (ws,)).fetchone()[0]

        def opted_out(cid: str, n: int) -> None:
            """The n-th contact of a campaign reached, and asked not to be called again."""
            number = db(urls, "SELECT o.to_number FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                              " WHERE o.campaign_id = %s ORDER BY k.row_n OFFSET %s LIMIT 1", cid, n)[0][0]
            call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at)"
                            " VALUES (%s, 'vobiz', gen_random_uuid()::text, 'outbound', %s, now()) RETURNING id", ws, number)[0][0]
            db(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now(), result_call_id = %s"
                     " WHERE campaign_id = %s AND to_number = %s", call, cid, number)
            db(urls, "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, %s, 'caller', %s)",
               ws, number, call)

        first, second = campaign("First", 100), campaign("Second", 200)
        post(client, f"/calls-out/campaigns/{first}/start", {})
        post(client, f"/calls-out/campaigns/{second}/start", {})
        third = campaign("Third", 300)
        when = working_day(1)
        for n in range(3):
            opted_out(first, n)
        opted_out(second, 0)
        inbound = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at)"
                           " VALUES (%s, 'vobiz', 'in-1', 'inbound', '+919811100001', now()) RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, '+919811100001', 'caller', %s)",
           ws, inbound)
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919811100002', 'team')", ws)
        check("4 from campaign calls; an inbound caller's and the team's don't count", count() == 4, count())
        claim(urls, when)
        check("  at 4: still running", db(urls, "SELECT DISTINCT status FROM campaigns WHERE id IN (%s, %s)", first, second)
              == [("running",)])
        opted_out(second, 1)
        claim(urls, when)
        check("the 5th: both running campaigns paused, each logged as Callvilo",
              db(urls, "SELECT status, paused_reason FROM campaigns WHERE id IN (%s, %s)", first, second)
              == [("paused", "optouts")] * 2
              and db(urls, "SELECT actor, after FROM activity_log WHERE action = 'campaign.paused' AND workspace_id = %s", ws)
              == [("Callvilo", "5 people asked not to be called in 10 days")] * 2)
        page = client.get(f"/calls-out/campaigns/{first}").text
        check("  its page: why, the warning, its own 3, and Resume asks for the review",
              "Paused: 5 people asked not to be called" in page and "Campaigns that were running are paused" in page
              and '<span class="cw-kpi-n">3</span><span class="cw-kpi-label">Do-not-call' in page and 'name="reviewed"' in page,
              page[page.find('id="calls"'):][:1500])
        r = post(client, f"/calls-out/campaigns/{third}/start", {})
        check("starting another without the tick: refused", r.status_code == 400 and "Read your scripts and lists through" in r.text
              and 'name="reviewed"' in client.get(f"/calls-out/campaigns/{third}").text)
        r = post(client, f"/calls-out/campaigns/{first}/resume", {})
        check("resuming without the tick: refused", r.status_code == 400 and "5 people your campaigns reached" in r.text
              and db(urls, "SELECT status FROM campaigns WHERE id = %s", first) == [("paused",)])
        r = post(client, f"/calls-out/campaigns/{first}/resume", {"reviewed": "1"})
        check("with it: resumed, the review noted, the count starts again", r.status_code == 303
              and db(urls, "SELECT status, paused_reason FROM campaigns WHERE id = %s", first) == [("running", "")]
              and db(urls, "SELECT optouts_reviewed_at IS NOT NULL FROM callout_settings WHERE workspace_id = %s", ws) == [(True,)]
              and count() == 0)
        claim(urls, when)
        check("  not paused again by the same 5", db(urls, "SELECT status FROM campaigns WHERE id = %s", first) == [("running",)])
        check("  the other campaign resumes without a tick now, and the third starts",
              post(client, f"/calls-out/campaigns/{second}/resume", {}).status_code == 303
              and post(client, f"/calls-out/campaigns/{third}/start", {}).status_code == 303
              and "Campaigns that were running are paused" not in client.get(f"/calls-out/campaigns/{first}").text)
        opted_out(first, 4)
        db(urls, "UPDATE callout_settings SET optouts_reviewed_at = NULL WHERE workspace_id = %s", ws)
        db(urls, "UPDATE do_not_call SET added_at = now() - interval '11 days' WHERE workspace_id = %s AND number <> %s",
           ws, db(urls, "SELECT to_number FROM outbound_calls o JOIN campaign_contacts k ON k.id = o.contact_id"
                        " WHERE o.campaign_id = %s ORDER BY k.row_n OFFSET 4 LIMIT 1", first)[0][0])
        check("only the last 10 days count", count() == 1, count())


def tests_and_answers(urls) -> None:
    import time as clock

    print("\ntest calls: who has them")
    sender = FakeSender()
    mock = dialer.MockCalls()
    app = create_app(settings(urls.dashboard, CALLS_OUT="1", CAMPAIGNS="1", CAMPAIGN_CALLS="1"), sender=sender,
                     watch_notices=False, test_calls_dialer=mock)
    campaign_tests.GAP_S = 0.0
    hours = calls_out.EARLIEST, calls_out.LATEST
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000097")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE u.phone = '+919800000097'")[0][0]
        db(urls, "UPDATE users SET email = 'tester@example.com' WHERE phone = '+919800000097'")
        emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
        db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918047090097', %s)", ws, emp)
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919876500102', 'team')", ws)
        r = post(client, "/calls-out/campaigns", {"name": "Feedback test", "kind": "feedback", "list_source": "opted_in",
                                                  "declare": "1", "employee_id": str(emp)})
        cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
        upload(client, cid, ("Name,Mobile\n" + "".join(f"T{n},98765{n:05d}\n" for n in range(100, 108))).encode())
        script = {**campaign_script.playbook("feedback").as_json(), "offer": "our installation",
                  "questions": ["How would you rate us from 0 to 10?", "What could we do better?"]}
        db(urls, "UPDATE campaigns SET script = %s WHERE id = %s", json.dumps(script), cid)
        page = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
        check("not switched on: no Test calls card, and a post refused",
              'id="tests"' not in page and post(client, f"/calls-out/campaigns/{cid}/test", {}).status_code == 400)
        name = campaign_tests.switch(urls.admin, "tester@example.com", "-", True)
        check("switched on (as ./deploy.sh campaign-tests does): logged",
              db(urls, "SELECT campaign_tests FROM workspaces WHERE id = %s", ws) == [(True,)] and name
              and db(urls, "SELECT actor, after FROM activity_log WHERE action = 'campaign.tests'") == [("Callvilo", "on")])
        page = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
        check("  the card and its button", 'id="tests"' in page and f"/calls-out/campaigns/{cid}/test" in page
              and "Make test calls" in page)
        check("  Campaigns says only test calls are made yet",
              "Only test calls are made yet." in client.get("/calls-out/campaigns").text)
        calls_out.EARLIEST, calls_out.LATEST = time(23, 59), time(23, 59, 59)
        try:
            r = post(client, f"/calls-out/campaigns/{cid}/test", {})
            check("outside 9 AM to 8:30 PM: refused", r.status_code == 400 and "Test calls go out between" in r.text)
        finally:
            calls_out.EARLIEST, calls_out.LATEST = time(0, 0), time(23, 59, 59)

        print("\ntest calls: a run")
        try:
            r = post(client, f"/calls-out/campaigns/{cid}/test", {})
            check("started: the first 5 (the do-not-call number left out at upload)", r.status_code == 303
                  and r.headers["location"].endswith("?step=practice&tested=5#tests"), (r.status_code, r.text[:300]))
            for _ in range(100):
                if not campaign_tests.running(ws):
                    break
                clock.sleep(0.1)
            rows = db(urls, "SELECT o.to_number, o.status, o.purpose, o.consent_said, o.campaign_id::text FROM outbound_calls o"
                            " JOIN campaign_contacts k ON k.id = o.contact_id WHERE o.campaign_id = %s ORDER BY k.row_n", cid)
            check("  each placed once, one at a time, and closed on its one try (nobody answers a mock)",
                  [r[0] for r in rows] == ["+919876500100", "+919876500101", "+919876500103", "+919876500104", "+919876500105"]
                  and {r[1:] for r in rows} == {("gave_up", "campaign", "Test call from the campaign's page", cid)}
                  and len(mock.placed) == 5, rows)
            check("  logged", db(urls, "SELECT after FROM activity_log WHERE action = 'campaign.tested'") == [("5 to call",)])
            check("  each said as it was: 'No answer', not 'after 3 tries' (a test call has one try)",
                  {r[0] for r in db(urls, "SELECT result FROM outbound_calls WHERE campaign_id = %s", cid)} == {"No answer"})
            page = client.get(f"/calls-out/campaigns/{cid}?step=practice&tested=5").text
            check("  the card: started, each call, a column per question",
                  "Test calls started: 5 people" in page and page.count(">Not answered<") == 5
                  and '<th scope="col" class="col-question">What could we do better?</th>' in page)
            for _ in range(3):
                post(client, f"/calls-out/campaigns/{cid}/test", {})
                for _ in range(100):
                    if not campaign_tests.running(ws):
                        break
                    clock.sleep(0.1)
            post(client, f"/calls-out/campaigns/{cid}/test", {})
            for _ in range(100):
                if not campaign_tests.running(ws):
                    break
                clock.sleep(0.1)
            check("20 in 24 hours, then no more", db(urls, "SELECT count(*) FROM outbound_calls WHERE consent_said LIKE 'Test call%%'")
                  == [(20,)] and len(mock.placed) == 20)

            print("\na campaign call's answers")
            with psycopg.connect(urls.dashboard, autocommit=True) as conn:
                conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws),))
                db(urls, "DELETE FROM outbound_calls WHERE consent_said LIKE 'Test call%%' AND created_at > now() - interval '1 day'"
                         " AND to_number <> '+919876500100'")
                db(urls, "UPDATE outbound_calls SET created_at = now() - interval '2 days'")
                first = db(urls, "SELECT id FROM campaign_contacts WHERE campaign_id = %s ORDER BY row_n LIMIT 1", cid)[0][0]
                oid = conn.execute("SELECT id FROM place_campaign_test(%s, %s, %s)", (ws, cid, first)).fetchone()[0]
            placed = asyncio.run(outbound.answered(urls.agent, str(oid), "u-9"))
            check("the agent notes its questions with the employee's details",
                  [(d.key, d.label) for d in outbound.campaign_details(placed)]
                  == [("campaign_q1", "How would you rate us from 0 to 10?"), ("campaign_q2", "What could we do better?")]
                  and outbound.campaign_details(None) == ())
            t0 = float(int(clock.time()) - 60)
            record = record_from({"id": "CALL-T-1", "caller": "919876500100", "callee": "918047090097", "started": t0,
                                  "ended": t0 + 50, "turns": [{"n": 1, "at": t0 + 5, "transcript": "Eight. Faster replies.",
                                                              "language": "en", "reply": "Thank you."}],
                                  "details": [{"key": "campaign_q1", "value": "8", "check": ""},
                                              {"key": "campaign_q2", "value": "Faster replies", "check": ""}]},
                                 provider="vobiz", greeting="Hello?", language="en", end_reason="agent hung up",
                                 summary="Rated 8; wants faster replies.", outcome="not_interested",
                                 route=Route(ws, employee_id=emp), direction="outbound", outbound_id=str(oid),
                                 outbound_purpose="campaign")
            asyncio.run(call_records.write(urls.agent, record))
            call = db(urls, "SELECT result_call_id FROM outbound_calls WHERE id = %s", oid)[0][0]
            check("'not interested', name unconfirmed: still a lead, with the answers",
                  db(urls, "SELECT fields, outcome FROM leads WHERE call_id = %s", call)
                  == [({"campaign_q1": "8", "campaign_q2": "Faster replies"}, "not_interested")])
            convo = client.get(f"/conversations/{call}").text
            check("  its conversation: each answer under its question, a test call",
                  re.search(r'<dt>(?:<i class="kdot[^"]*"></i>|<svg[^>]*>.*?</svg>)?How would you rate us from 0 to 10\?</dt><dd>8</dd>',
                            convo, re.S)
                  and re.search(r'<dt>(?:<i class="kdot[^"]*"></i>|<svg[^>]*>.*?</svg>)?What could we do better\?</dt><dd>Faster replies</dd>',
                                convo, re.S) and "test call" in convo,
                  convo[convo.find('id="lead"'):][:1200])
            page = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
            check("  the Test calls card: Reached, with the answers in their columns",
                  f'<a href="/conversations/{call}">Reached</a>' in page
                  and '<td class="cell-answer">8</td><td class="cell-answer">Faster replies</td>' in page)
            print("\ntest calls from the terminal (./deploy.sh campaign-tests call)")

            async def terminal(campaign):
                from dashboard.db import Database
                d = Database(urls.dashboard)
                await d.open()
                said = []
                try:
                    placer = campaign_tests.Placer(calls=dialer.MockCalls(), answer_url="https://mock.invalid/vobiz/answer/x",
                                                   dashboard_url="https://mock.invalid", secret=b"s" * 32)
                    code = await campaign_tests.call_now(d, ws, campaign, placer,
                                                         datetime.combine(TODAY, time(22, 30), IST), say=said.append)
                    return code, said
                finally:
                    await d.close()
            before = db(urls, "SELECT count(*) FROM outbound_calls WHERE consent_said LIKE 'Test call%%'")[0][0]
            calls_out.EARLIEST, calls_out.LATEST = time(23, 59), time(23, 59, 59)  # the button's hours shut
            try:
                code, said = asyncio.run(terminal(cid))
            finally:
                calls_out.EARLIEST, calls_out.LATEST = time(0, 0), time(23, 59, 59)
            after = db(urls, "SELECT count(*) FROM outbound_calls WHERE consent_said LIKE 'Test call%%'")[0][0]
            check("at 10:30 PM: the same 5 calls, one at a time, each followed to its end", code == 0
                  and after - before == 5 and said[0] == "  Feedback test: calling 5, one at a time"
                  and said.count("  1. T100 (+91 98••• ••100): ringing") == 1 and sum("Not answered" in x for x in said) == 5,
                  (code, after - before, said))
            check("  logged as Callvilo, from the terminal", db(urls, "SELECT actor, after FROM activity_log WHERE"
                  " action = 'campaign.tested' ORDER BY at DESC LIMIT 1") == [("Callvilo", "5 to call, from the terminal")])
            code, said = asyncio.run(terminal("not-an-id"))
            check("  not a campaign's id: refused", code == 1 and said == ["  that isn't a campaign's id"], said)

            post(client, f"/calls-out/campaigns/{cid}/start", {})
            page = client.get(f"/calls-out/campaigns/{cid}").text
            check("started: the test calls stay out of its counts",
                  '<span class="cw-kpi-n">0</span><span class="cw-kpi-label">Reached' in page and db(urls, "SELECT status FROM campaigns WHERE id = %s", cid)
                  == [("running",)], page[page.find('id="calls"'):][:1000])
            check("switched off: no card", campaign_tests.switch(urls.admin, "tester@example.com", "-", False)
                  and 'id="tests"' not in client.get(f"/calls-out/campaigns/{cid}?step=practice").text)
        finally:
            calls_out.EARLIEST, calls_out.LATEST = hours


def main() -> None:
    pure()
    with throwaway_database() as urls:
        pages(urls)
        credit(urls)
        optouts(urls)
        tests_and_answers(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
