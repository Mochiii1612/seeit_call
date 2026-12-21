"""Campaign scripts (Phase 10b): what a campaign's calls say and aim for.

  - every kind's starting script: a known goal, short, no number or price of its own, no marker;
  - the owner's form, checked: a goal, what the calls are about, an opening, each concern with an
    answer, a call length and a language the employee speaks; the call-ending marker and angle
    brackets taken out of anything typed; a saved script read back the same, and clamped;
  - the opening: always who is calling and that it is an AI first, in English, Hindi or Telugu, then
    the owner's line with {name}, {offer} and {business} filled in (other braces said as they are);
  - the note: the goal, the questions, the concerns, the fixed rules (no made-up price, a no is
    accepted), the diary only when the call may book, and END_CALL;
  - the agent's side: a campaign call (voice_agent/outbound.py) opens, notes and books by its script;
    a practice call's row read into one, and a bad one read as an ordinary test call;
  - an AI draft checked against the facts: a line with a number they don't have is left out;
  - over HTTP: the Script card (the starting script, then the saved one), saving and its refusals
    (what was typed kept), back to the starting script, the employee chosen with it, drafting with
    the stand-in assistant and with none, viewers, a running campaign, another workspace.

The browser practice call itself, through the agent, is in test_test_calls.py. No network, no paid
request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_campaign_scripts.py
"""

import sys
import warnings

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import campaign_scripts  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from voice_agent import campaign_script as cs  # noqa: E402
from voice_agent import outbound, test_calls  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"  {detail!r}"[:600]))
    failures += 0 if ok else 1


FORM = {"close": "book", "offer": "rooftop solar for homes", "opening": "You asked about {offer}. Is now a good time?",
        "question_0": "Is it for your home?", "question_3": "  When would you want it?  ",
        "if_0": "Too costly", "say_0": "The team can explain the options.", "rule_0": "Never promise a subsidy.",
        "max_minutes": "3", "language": "en"}


def starting_scripts() -> None:
    print("every kind's starting script")
    from dashboard.campaigns import KINDS
    check("one for each of the 8 kinds", set(cs.PLAYBOOKS) == set(KINDS))
    for kind in cs.PLAYBOOKS:
        s = cs.playbook(kind)
        words = " ".join([s.opening, *s.questions, *(a + " " + b for a, b in s.objections), *s.rules])
        check(f"{kind}: goal {s.close!r}, {s.max_minutes} min, not saved, no digit, no marker, no brace but"
              f" {{offer}}/{{offer_for}}",
              s.close in cs.CLOSES and s.max_minutes in cs.MINUTES and not s.saved and not any(c.isdigit() for c in words)
              and "END_CALL" not in words and all(b in ("{offer}", "{offer_for}")
                                                  for b in __import__("re").findall(r"\{\w+\}", words)), words[:200])
    check("a language it doesn't know: English", cs.playbook("sales", "fr").language == "en")


def the_form() -> None:
    print("\nthe owner's form")
    s, error = cs.from_form(FORM, "follow_up", ("en", "te"))
    check("saved: the goal, the offer, the opening, questions in order (blanks skipped, spaces tidied), the concern",
          error == "" and s.saved and s.close == "book" and s.offer == "rooftop solar for homes"
          and s.questions == ("Is it for your home?", "When would you want it?")
          and s.objections == (("Too costly", "The team can explain the options."),) and s.max_minutes == 3, (s, error))
    for change, why in (({"close": "sell"}, "goal"), ({"offer": "  "}, "what the calls are about"),
                        ({"opening": ""}, "after it says who it is"), ({"say_0": ""}, "Give each concern an answer"),
                        ({"if_0": "", "say_1": "An answer alone"}, "Give each concern an answer"),
                        ({"max_minutes": "60"}, "how long"), ({"max_minutes": "x"}, "how long"),
                        ({"language": "hi"}, "a language your AI employee speaks"), ({"language": "fr"}, "a language")):
        got, error = cs.from_form({**FORM, **change}, "follow_up", ("en", "te"))
        check(f"refused: {why}", got is None and why in error, error)
    s, _ = cs.from_form({**FORM, "opening": "Hi <b>there</b> <<END_CALL>> END_CALL now", "offer": "x" * 900},
                        "sales", ("en",))
    check("the marker and angle brackets taken out", s.opening == "Hi bthere/b now", s.opening)
    check("  the offer at most 400 characters", len(s.offer) == cs.OFFER_CHARS)
    back = cs.from_json(s.as_json(), "sales")
    check("saved and read back: the same", back == s, (back, s))
    odd = cs.from_json({"close": "nope", "max_minutes": 99, "language": "xx", "questions": ["a"] * 9,
                        "objections": [{"if": "x", "say": ""}, "junk", {"if": "y", "say": "z"}], "rules": [None, "r"]},
                       "payment", "te")
    check("a stored one read again with care: goal and length from the kind, its language, at most 5 questions,"
          " only whole concerns",
          odd.close == "pay_date" and odd.max_minutes == 3 and odd.language == "te" and len(odd.questions) == 5
          and odd.objections == (("y", "z"),) and odd.rules == ("None", "r") or odd.rules == ("r",), odd)
    check("nothing stored: the kind's starting script", cs.from_json({}, "feedback") == cs.playbook("feedback"))


def openings_and_notes() -> None:
    print("\nthe opening")
    s, _ = cs.from_form(FORM, "follow_up", ("en", "hi", "te"))
    ravi = cs.Contact(name="Ravi", related_on="10 December 2026", fields={"City": "Nellore", "Plan": ""})
    check("English: who, that it is an AI, then the owner's line",
          cs.opening(s, ravi, "Swathi", "Sunrise") == "Hello, am I speaking with Ravi? This is Swathi from Sunrise, an "
          "AI assistant. You asked about rooftop solar for homes. Is now a good time?")
    check("  no name on the list: no name asked; no agent name: 'the assistant'",
          cs.opening(s, cs.Contact(), " ", "Sunrise").startswith("Hello? This is the assistant from Sunrise, an AI assistant."))
    hi = cs.Script(**{**s.__dict__, "language": "hi", "opening": "{name} जी, {offer} के बारे में। {city} {business}"})
    check("Hindi: the disclosure in Hindi; {name}, {offer}, {business} filled, {city} said as it is",
          cs.opening(hi, ravi, "स्वाति", "Sunrise") == "नमस्ते, क्या मेरी बात Ravi जी से हो रही है? मैं Sunrise से स्वाति, "
          "एक AI असिस्टेंट। Ravi जी, rooftop solar for homes के बारे में। {city} Sunrise")
    te = cs.Script(**{**s.__dict__, "language": "te"})
    check("Telugu: the disclosure in Telugu", cs.opening(te, ravi, "Swathi", "Sunrise").startswith(
        "నమస్కారం, Ravi గారితో మాట్లాడుతున్నానా? నేను Sunrise నుండి Swathi, ఒక AI అసిస్టెంట్."))
    fb = cs.Script(**{**cs.playbook("feedback").__dict__, "language": "te"})
    check("Telugu with the kind's English line still: the whole opening in Telugu",
          cs.opening(fb, ravi, "Swathi", "Sunrise") == "నమస్కారం, Ravi గారితో మాట్లాడుతున్నానా? నేను Sunrise నుండి Swathi, "
          "ఒక AI అసిస్టెంట్. మాతో మీ అనుభవం ఎలా ఉందో అడగడానికి కాల్ చేస్తున్నాను. ఒక్క నిమిషం పడుతుంది. ఇప్పుడు మాట్లాడవచ్చా?")
    hi_follow = cs.Script(**{**s.__dict__, "language": "hi", "opening": cs.PLAYBOOKS["follow_up"]["opening"]})
    check("  Hindi too, {offer} filled as written",
          cs.opening(hi_follow, ravi, "स्वाति", "Sunrise").endswith(
              "आपने हाल ही में हमसे rooftop solar for homes के बारे में पूछा था। क्या अभी बात करने का सही समय है?"))
    check("  the owner's own English line: a short Telugu line instead, not the English",
          cs.opening(te, ravi, "Swathi", "Sunrise").endswith("మీతో ఒక చిన్న విషయం మాట్లాడాలి. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"))
    te_note = cs.note(te, ravi, "Sunrise", books=False)
    check("    and the note says why isn't said yet, with the owner's line to say in their language",
          "but not yet why you are calling" in te_note and '"You asked about rooftop solar for homes. Is now a good time?"'
          in te_note and "and why you are calling, and asked" not in te_note, te_note[:500])
    own = cs.Script(**{**s.__dict__, "language": "te", "opening": "మీరు {offer} గురించి అడిగారు."})
    check("  a line written in Telugu: said as written", cs.opening(own, ravi, "Swathi", "Sunrise").endswith(
        "మీరు rooftop solar for homes గురించి అడిగారు.") and "and why you are calling" in cs.note(own, ravi, "Sunrise", books=False))
    check("  each kind has its line in Hindi and Telugu, in that script",
          all(set(cs.OPENINGS[lang]) == set(cs.PLAYBOOKS) for lang in ("hi", "te"))
          and all(cs._LETTERS[lang].search(line) for lang in ("hi", "te") for line in cs.OPENINGS[lang].values()))
    check("a list's name said only if it looks like one", (cs.spoken_name("  Ravi   Kumar "), cs.spoken_name("98765"),
          cs.spoken_name("Ravi 2"), cs.spoken_name("<script>")) == ("Ravi Kumar", "", "", ""))

    print("\nthe note")
    booking = cs.note(s, ravi, "Sunrise", books=True)
    check("who, what the list says (empty columns left out), what it is about, the goal",
          "You are calling Ravi. What the list says about them: last dealt with Sunrise on 10 December 2026; City: "
          "Nellore." in booking and "Plan" not in booking and "What the call is about: rooftop solar for homes"
          in booking and "Your goal: book a visit, demo or appointment." in booking, booking[:400])
    check("  the questions, numbered; the concern and its answer; the owner's rule; the length; END_CALL",
          "1. Is it for your home?\n  2. When would you want it?" in booking
          and '- "Too costly": The team can explain the options.' in booking and "- Never promise a subsidy." in booking
          and "under 3 minutes" in booking and booking.count("<<END_CALL>>") == 2)
    check("  the fixed rules: no made-up price, a no accepted, no more calls if they don't want them",
          "Never make up a price, discount, offer" in booking and "If they say no, accept it" in booking
          and "they will not be called again" in booking)
    check("  free times from the diary only when the call may book", "offer two free times from the diary" in booking
          and "offer two free times" not in cs.note(s, ravi, "Sunrise", books=False))
    check("whether a campaign books: only when its goal is a booking",
          cs.books(s) and not cs.books(cs.playbook("payment")) and not cs.books(cs.playbook("feedback")))


def variables() -> None:
    """Insert variable (21 Dec 2026): the dashboard offers exactly the words the agent fills in, and only
    where it fills them. This is the check that the two can't drift apart."""
    print("\nInsert variable: only what the agent really fills in")
    ravi = cs.Contact(name="Ravi")
    base, _ = cs.from_form(FORM, "follow_up", ("en", "te"))

    def filled(word: str) -> bool:
        script = cs.Script(**{**base.__dict__, "opening": f"A {{{word}}} Z"})
        return f"{{{word}}}" not in cs.opening(script, ravi, "Swathi", "Sunrise")

    offered = [key for key, _, _ in campaign_scripts.VARIABLES]
    candidates = ["name", "business", "offer", "offer_for", "phone", "company", "campaign_name", "campaign", "ai_employee_name",
                  "agent", "employee", "email", "city", "date", "contact"]
    check("the words the agent fills in the opening are exactly the ones offered: " + ", ".join(offered),
          sorted(w for w in candidates if filled(w)) == sorted(offered), [w for w in candidates if filled(w)])
    check("  the ones asked for but not supported (phone, company, campaign name, employee name) are said as they stand",
          not any(filled(w) for w in ("phone", "company", "campaign_name", "ai_employee_name")))
    double = cs.opening(cs.Script(**{**base.__dict__, "opening": "Hi {{name}}"}), ravi, "Swathi", "Sunrise")
    check("  and double braces aren't a form of it: {{name}} would be said as {Ravi}, so it is never offered",
          "{Ravi}" in double and "{{name}}" not in double, double)
    spoken = cs.opening(cs.Script(**{**base.__dict__, "opening": "{name}|{business}|{offer}|{offer_for}"}), ravi, "Swathi", "Sunrise")
    check("  each filled as described: the name, the business, the offer, ' for ' and the offer",
          spoken.endswith("Ravi|Sunrise|rooftop solar for homes| for rooftop solar for homes"), spoken)
    for key, text, where in campaign_scripts.VARIABLES:
        check(f"  {{{key}}}: described, and offered for {' and '.join(where)}", bool(text.strip()) and set(where) <= {"opening", "offer"} and "opening" in where)
    in_offer = cs.Script(**{**base.__dict__, "offer": "solar for {name} from {business}"})
    note = cs.note(in_offer, ravi, "Sunrise", books=False)
    check("  in the offer, {name} and {business} are filled in what the agent is told", "solar for Ravi from Sunrise" in note, note[-300:])
    check("  and only the ones that make sense there ({offer} would hold itself) are offered for it",
          [k for k, _, w in campaign_scripts.VARIABLES if "offer" in w] == ["name", "business"])


def the_agent() -> None:
    print("\nthe agent's side")
    s, _ = cs.from_form(FORM, "follow_up", ("en",))
    call = outbound.Outbound(id="", workspace_id=1, employee_id=2, to_number="", purpose="campaign", consent_at=None,
                             name="Ravi", language="en", script=s, contact=cs.Contact(name="Ravi"))
    check("a campaign call: opened by its script, in its language", outbound.opening(call, "Swathi", "Sunrise", "te")
          == (cs.opening(s, cs.Contact(name="Ravi"), "Swathi", "Sunrise"), "en"))
    check("  noted by its script, with the diary as the call has it",
          outbound.note(call, "Sunrise", books=True) == cs.note(s, cs.Contact(name="Ravi"), "Sunrise", books=True))
    prompt = ("# Identity\nYou are Swathi.\n\n# Task\n1. Ask their bill.\n2. Ask their roof.\n\n# Situations\n"
              "- Be kind.\n\n# Guardrails\n- I can't book it on this call.\n")
    own = outbound.campaign_prompt(prompt, call, books=False)
    check("a campaign call: the employee's own Task gives way to the campaign's; the rest stays",
          "Ask their bill" not in own and outbound.CAMPAIGN_TASK in own and own.count("# Task") == 1
          and "# Identity\nYou are Swathi." in own and "- Be kind." in own and "I can't book it" in own
          and own.index("# Task") < own.index("# Situations") and outbound.CAMPAIGN_BOOKS not in own, own)
    check("  a booking campaign: it may book, whatever the employee's guardrails say",
          outbound.CAMPAIGN_BOOKS in outbound.campaign_prompt(prompt, call, books=True))
    check("  a prompt without a Task: the campaign's added at the end",
          outbound.campaign_prompt("You are Swathi.", call, books=False).endswith(outbound.CAMPAIGN_TASK + "\n"))
    callback = outbound.Outbound("", 1, 2, "", "callback", None)
    check("  any other call: the prompt as it is", outbound.campaign_prompt(prompt, callback, books=True) == prompt
          and outbound.campaign_prompt(prompt, None, books=True) == prompt)
    check("its goal checklist tracks its questions; other calls keep the employee's details (None)",
          [d.label for d in outbound.campaign_checklist(call)] == list(s.questions)
          and outbound.campaign_checklist(callback) is None and outbound.campaign_checklist(None) is None)
    no_book = outbound.Outbound(**{**call.__dict__, "script": cs.playbook("payment")})
    check("  books only when its goal is a booking; a callback books; a reminder never",
          call.books and not no_book.books
          and outbound.Outbound("", 1, 2, "", "callback", None).books
          and not outbound.Outbound("", 1, 2, "", "reminder", None).books)
    row = {"id": "x", "workspace_id": 1, "employee_id": 2,
           "campaign": {"kind": "follow_up", "script": s.as_json(),
                        "contact": {"name": "Ravi 99", "related_on": "1 Dec", "fields": {"City": "Kavali"}}}}
    got = test_calls.practice(row)
    check("a practice call's row: a campaign call, the name not said if it isn't one",
          got is not None and got.campaign and got.script == s and got.contact.name == ""
          and got.contact.fields == {"City": "Kavali"} and got.language == "en", got)
    check("  an ordinary test call, or a campaign part that can't be read: none",
          test_calls.practice({**row, "campaign": None}) is None
          and test_calls.practice({**row, "campaign": {"script": "x"}}) is None)


def grounding() -> None:
    print("\nan AI draft, checked against the facts")
    start = cs.playbook("sales")
    found = {"opening": "Get 40% off {offer} this week!", "questions": ["Is your bill over Rs 3000?", "Do you own the roof?"],
             "objections": [{"if": "Too costly", "say": "Systems start at Rs 1,20,000."},
                            {"if": "Busy", "say": "When can I call back?"}],
             "rules": ["Never promise a 25 year warranty.", "Never pressure."]}
    checked, dropped = campaign_scripts.grounded(found, start, ["A 3 kW system costs Rs 1,20,000.", "rooftop solar"])
    check("numbers not in the facts left out (the opening back to the starting one); numbers that are, kept",
          checked["opening"] == start.opening and checked["questions"] == ["Do you own the roof?"]
          and [o["if"] for o in checked["objections"]] == ["Too costly", "Busy"]
          and checked["rules"] == ["Never pressure."] and dropped == 3, (checked, dropped))


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else None


def pages() -> None:
    sender = FakeSender()
    with throwaway_database() as urls:
        def app(**extra):
            return create_app(settings(urls.dashboard, **{"CAMPAIGNS": "1", "ASSISTANT": "fake", **extra}),
                              sender=sender, watch_notices=False)

        with TestClient(app(), follow_redirects=False) as client:
            sign_in(client, sender, "9800000091")
            ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000091'")[0][0]
            emp = db(urls, "INSERT INTO employees (workspace_id, name, status, business_name, languages)"
                           " VALUES (%s, 'Swathi', 'live', 'Sunrise Solar', '{te,en}') RETURNING id", ws)[0][0]
            other = db(urls, "INSERT INTO employees (workspace_id, name, status, languages) VALUES (%s, 'Divya', 'live',"
                             " '{en}') RETURNING id", ws)[0][0]
            db(urls, "INSERT INTO facts (workspace_id, employee_id, text) VALUES (%s, %s, 'A 3 kW system costs"
                     " Rs 1,90,000 before subsidy.')", ws, emp)
            r = post(client, "/calls-out/campaigns", {"name": "Old enquiries", "kind": "follow_up", "declare": "1",
                                                      "list_source": "enquiries"})
            cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]

            print("\nthe Script step")
            page = client.get(f"/calls-out/campaigns/{cid}?step=script").text
            setup = client.get(f"/calls-out/campaigns/{cid}?step=setup").text
            practice = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
            check("no employee yet: the starting script, the employee chosen under Setup, no practice call",
                  "This is the starting script for follow up enquiries" in page
                  and 'name="employee_id" required' in setup and "Choose an AI employee" in setup
                  and "Choose the AI employee who calls first" in practice and "data-test-call" not in practice
                  and "You enquired with us recently about our services." in page)
            check("  what they hear first: the disclosure, then the line", "Hello? This is your AI employee" not in page
                  and "an AI assistant. You enquired with us recently" in page)
            check("  Draft it with AI offered (the assistant is on)", "Draft it with AI" in page)

            print("\nsaving")
            form = {**FORM, "employee_id": str(emp), "action": "save"}
            r = post(client, f"/calls-out/campaigns/{cid}/script", {**form, "offer": ""})
            check("no offer: refused, what was typed kept", r.status_code == 400 and "Say what the calls are about" in r.text
                  and "Never promise a subsidy." in r.text and "Is it for your home?" in r.text)
            r = post(client, f"/calls-out/campaigns/{cid}/script", {**form, "employee_id": str(__import__("uuid").uuid4())})
            check("someone else's employee: refused", r.status_code == 400 and "Choose the AI employee" in r.text)
            r = post(client, f"/calls-out/campaigns/{cid}/script", form)
            stored = db(urls, "SELECT script, employee_id FROM campaigns WHERE id = %s", cid)[0]
            check("saved, with the employee who makes the calls", r.status_code == 303
                  and r.headers["location"].endswith("?step=script&done=script#script") and stored[1] == emp
                  and stored[0]["offer"] == "rooftop solar for homes" and stored[0]["close"] == "book", stored)
            check("  logged", ("campaign.script",) in db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s", ws))
            page = client.get(f"/calls-out/campaigns/{cid}?step=script&done=script").text
            check("the page: the saved script, the opening with Swathi and Sunrise Solar, the note behind a link",
                  "Script saved." in page and "This is Swathi from Sunrise Solar, an AI assistant. You asked about rooftop"
                  " solar for homes." in page and "What Swathi is told on each call" in page
                  and "Start from the follow up enquiries template" in page and "This is the starting script" not in page)
            check("  only the employee's languages offered", '<option value="te"' in page and '<option value="hi"' not in page)
            opening_menu = page[page.find('data-insert-variable="opening"'):][:2500]
            offer_menu = page[page.find('data-insert-variable="offer"'):][:1500]
            check("Insert variable: a button on the opening and on the offer, with the supported words and what each does",
                  all(f'data-var="{{{k}}}"' in opening_menu for k in ("name", "business", "offer", "offer_for"))
                  and "The person&#39;s name from your list" in opening_menu
                  and 'data-var="{name}"' in offer_menu and 'data-var="{business}"' in offer_menu and 'data-var="{offer}"' not in offer_menu)
            check("  nothing unsupported is offered", not any(w in page for w in ('data-var="{phone}"', 'data-var="{company}"',
                                                                                 'data-var="{campaign_name}"', 'data-var="{ai_employee_name}"', "{{name}}")))
            with_vars = {**form, "opening": "Hi {name}, this is {business} about {offer}{offer_for}. Is now a good time?",
                         "offer": "rooftop solar, so {name} can cut the bill"}
            r = post(client, f"/calls-out/campaigns/{cid}/script", with_vars)
            reopened = client.get(f"/calls-out/campaigns/{cid}?step=script").text
            stored = db(urls, "SELECT script->>'opening', script->>'offer' FROM campaigns WHERE id = %s", cid)[0]
            check("saved with variables in it: kept exactly as typed, stored and shown again",
                  r.status_code == 303 and stored == ("Hi {name}, this is {business} about {offer}{offer_for}. Is now a good time?",
                                                      "rooftop solar, so {name} can cut the bill")
                  and "Hi {name}, this is {business} about {offer}{offer_for}. Is now a good time?" in reopened
                  and "rooftop solar, so {name} can cut the bill" in reopened)
            post(client, f"/calls-out/campaigns/{cid}/script", form)
            r = post(client, f"/calls-out/campaigns/{cid}/script", {**form, "employee_id": str(other), "language": "te"})
            check("another employee who doesn't speak its language: refused", r.status_code == 400
                  and "a language your AI employee speaks" in r.text
                  and db(urls, "SELECT employee_id FROM campaigns WHERE id = %s", cid) == [(emp,)])

            print("\ndrafting with AI (the stand-in assistant)")
            r = post(client, f"/calls-out/campaigns/{cid}/script", {**form, "action": "draft", "words": "Mention the free"
                                                                    " site visit"})
            stored = db(urls, "SELECT script FROM campaigns WHERE id = %s", cid)[0][0]
            check("drafted and saved: the owner's words, the first fact as an answer; offer and goal kept",
                  r.status_code == 303 and stored["questions"][0] == "Mention the free site visit"
                  and stored["objections"][0] == {"if": "Tell me more", "say": "A 3 kW system costs Rs 1,90,000 before"
                                                                               " subsidy."}
                  and stored["offer"] == "rooftop solar for homes" and stored["close"] == "book", stored)
            check("  counted as an AI action, and logged", db(urls, "SELECT count(*) FROM usage_log WHERE workspace_id = %s",
                                                               ws)[0][0] >= 1
                  and ("campaign.drafted",) in db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s", ws))
            r = post(client, f"/calls-out/campaigns/{cid}/script", {"action": "reset"})
            check("back to the starting script", r.status_code == 303
                  and db(urls, "SELECT script FROM campaigns WHERE id = %s", cid) == [({},)]
                  and "This is the starting script" in client.get(f"/calls-out/campaigns/{cid}?step=script").text)
            r = post(client, f"/calls-out/campaigns/{cid}/script", {**form, "action": "continue"})
            check("Continue: saved, then on to Practice", r.status_code == 303
                  and r.headers["location"].endswith("?step=practice")
                  and db(urls, "SELECT script->>'offer' FROM campaigns WHERE id = %s", cid) == [("rooftop solar for homes",)])
            post(client, f"/calls-out/campaigns/{cid}/script", {"action": "reset"})

        with TestClient(app(ASSISTANT="off"), follow_redirects=False) as off:
            off.cookies.update(dict(client.cookies))
            page = off.get(f"/calls-out/campaigns/{cid}?step=script").text
            r = post(off, f"/calls-out/campaigns/{cid}/script", {**form, "action": "draft"})
            check("with the assistant off: no draft offered, and a draft posted says why", "Draft it with AI" not in page
                  and r.status_code == 400 and "needs the assistant" in r.text)

            print("\nwho may change it")
            post(off, f"/calls-out/campaigns/{cid}/script", form)
            db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
            page = off.get(f"/calls-out/campaigns/{cid}?step=script").text
            check("a viewer: no Insert variable (nothing to insert into)", "data-insert-variable" not in page)
            check("a viewer: the script to read, no form", "rooftop solar for homes" in page
                  and 'id="campaign-script"' not in page and "Only the owner or a manager can change the script." in page)
            check("  and refused if they post", post(off, f"/calls-out/campaigns/{cid}/script", form).status_code == 403
                  and post(off, f"/calls-out/campaigns/{cid}/practice", {}).status_code in (404, 409))
            db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
            db(urls, "UPDATE campaigns SET status = 'running' WHERE id = %s", cid)
            check("a running campaign: no form, and a save refused", 'id="campaign-script"' not in
                  off.get(f"/calls-out/campaigns/{cid}?step=script").text
                  and "Pause the campaign" in post(off, f"/calls-out/campaigns/{cid}/script", form).text)
            db(urls, "UPDATE campaigns SET status = 'draft' WHERE id = %s", cid)

            with TestClient(app(), follow_redirects=False) as outsider:
                sign_in(outsider, sender, "9800000092")
                r = post(outsider, f"/calls-out/campaigns/{cid}/script", {**form, "offer": "hijacked"})
                check("another workspace: refused, the script untouched", r.status_code in (400, 404)
                      and db(urls, "SELECT script->>'offer' FROM campaigns WHERE id = %s", cid)
                      == [("rooftop solar for homes",)], r.status_code)


def main() -> None:
    starting_scripts()
    the_form()
    openings_and_notes()
    variables()
    the_agent()
    grounding()
    pages()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
