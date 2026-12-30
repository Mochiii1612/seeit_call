# Hand-off notes between the two tracks

Short notes for whoever works on the other part. Newest first.


## 30 Dec 2026: AI Employee 2.0, phase 5 (QA: document approval, going back to a version) → anything touching knowledge_sources, publish or discard

- **Document approval** (migration 0078: `knowledge_sources.approved_at`, `approved_by`; files that already existed are backfilled as approved by 0079: 0078's own UPDATE saw no rows on the server, because knowledge_sources forces row-level security and migrations there run as the owner role, so a data change in a migration must set app.workspace_id per workspace, as 0041 and 0079 do). For an employee that is already live, facts from a file upload with `approved_at` NULL stay off calls (`knowledge_health.unapproved_ids`, used by `employees._composed`, `load` and `instructions.view`, so the tab, the health card and the published version agree). The first publish approves the files uploaded before it. Knowledge tab → Documents lists each file: Reading, Read or Couldn't be read, then Approved or Not approved, with Approve and Take off calls (`POST /employees/{id}/documents`, `employees.approve_document`, activity `document.approved` / `document.unapproved`).
- **Going back to a version:** `employees.discard(..., version=n)` (Versions panel → "Go back to this version") puts that version's snapshot (settings, instructions, facts) into the draft and logs `employee.restored`. It goes live only when published. Business-wide layers (business instructions, profile, offerings, price default) are not part of a snapshot, so the current ones are used.
- **Phone fixes** (end of app.css): several earlier rules had no width limit and overrode the phone rules, which made the employee page wider than the screen. Now, at ≤640 px, the employee head (`.ep-top`, `.ep-meta`) is one column and the outcomes legend goes under the donut. Below 1180 px the overview's side column goes under the main one, and below 1000 px the two charts stack. The recent-calls table's screen-reader labels stay inside its scroll box (`position: relative`). Versions rows stack on a phone (`.ver-table`).
- **QA:** `docs/AI_EMPLOYEE_2_QA.md` maps the 17 acceptance criteria to tests and to a read-only production check. `test_ai_employee_2.py` (in deploy.sh LOCAL_TESTS) is the end-to-end test: two businesses, three employees, publish, the agent loading it, go back, a refused publish, documents, prices, an old-format version, isolation, activity.


## 30 Dec 2026: AI Employee 2.0, phase 4 (business profile and industry templates) → anything touching compose.py's sections, offerings or industries

- **Business page** (`/business`, menu: Workspace → Business profile; `dashboard/business.py`, `templates/business.html`): the business's industry and profile (about, locations, hours, phone, email, website, languages, how it likes callers spoken to), what it offers, and the details each offering records. Owners and managers edit; everyone sees it.
- **One data model for every industry** (migration 0077): `workspaces.industry`, `workspaces.profile` (jsonb), `workspaces.offer_label` and `workspaces.offer_fields` (the business's own list of details, `[{"key","label","price"}]`; empty = its industry's suggestion), and `offerings` (name, category, description, `details` jsonb keyed by those details, status draft/approved, `employee_id` NULL = every employee). A course, a solar system, a property, a department and a job role are all offerings.
- **Industry templates** (`dashboard/industries.py`): per industry, what offerings are called, the suggested details (a price detail marked), example categories and its own fact topics (`topics_for`, used by the Knowledge tab's topic menu; `ALL_TOPICS` is what save_facts accepts). Two industries added to `catalogue.INDUSTRIES`: recruitment, services (their own Unsplash card photos, see CREDITS.md).
- **Prompt:** `# Profile` (after # Company) and `# Offerings` (after # Batches) in `compose.compose`, only when there is something to say; approved offerings only, at most 60; for an employee that never says a price, a detail marked as a price or stating one is left out. Frozen per version as before: a change gives every employee it reaches a change to publish (`employees.updated_at`).
- Tests: `test_business.py` (in deploy.sh LOCAL_TESTS).


## 30 Dec 2026: AI Employee 2.0, phase 3 (the Actions tab) → anything adding an action, a switch or an integration

- **What it is.** A new employee tab, Actions (`?tab=actions`, between Instructions and Call settings), built by `dashboard/actions.py view()` and shown by `templates/_employee_actions.html`. It lists what the employee may do (answer calls, take a message, book on the call, call-backs, reminders, campaign calls, Pipeline calls, WhatsApp replies, passing price questions to the team), what it needs (phone line, credit, WhatsApp, Google Calendar, Google Sheet, team updates) and what went wrong in the last 7 days.
- **No new switches, no migration.** Each action reads the switches that already decide it (employee settings, `callout_settings`, campaigns, `workspaces.pipeline_rules`, its WhatsApp number, the server flags in `actions.Flags`) and the records its runs leave. Nothing is changed on this tab: each row links to the page where it is set.
- **States.** `on`, `off` (switched off by the business), `blocked` (switched on but something is missing: no number, credit below ₹50, paused, not published; the reason is in `why`), `server` (the server flag is off: OUTBOUND / CALLS_OUT / WHATSAPP).
- **Adding an action:** add a `_action(...)` in `view()` with its state, its `why`, its last run and 7-day counts, and a link. Phone numbers in "What went wrong" go through `leads.mask`.
- Tests: `test_actions.py` (in deploy.sh LOCAL_TESTS).


## 29 Dec 2026: AI Employee 2.0, phase 2 (knowledge you can trust) → anything touching facts, compose.py's sections or call questions

- **Price rule.** Each business has a price rule (`workspaces.price_policy`), and an employee can override it (`employees.price_policy`, '' = the business's). The three rules (`voice_agent/prices.py`):
  - `say`: today's behaviour;
  - `ranges`: a starting price or range only;
  - `team`: never a price.
- The rule is a new `# Prices` section in every prompt, after Business/Batches. A test that lists a prompt's sections needs Prices.
- **Which facts are frozen into a version.** A publish uses only facts that reach calls (`dashboard/knowledge_health.on_calls`): switched on, not past `facts.expires_on` (India date), and, under `team`, not stating a price (`prices.is_price_fact`). The Instructions tab's preview uses the same filter.
- **Price questions.** Under `team`, the phone agent notes the caller's first price question of a call as `unanswered_questions.kind = 'price'`. The Knowledge tab shows it for the team to call back. `pipeline.asked_price` now calls `prices.asked_price`.
- **Fact details.** Facts keep their topic (Services, Prices, Hours, Location, Contact, Policies, FAQ, Other), a valid-until day and a "checked" mark (`verified_at`/`verified_by`). Editing a fact's text clears the check.
- **Questions from calls** now show on the Knowledge tab ("Asked on calls"), grouped like Performance does. An answer becomes an FAQ fact with the question's words as keywords; "Not needed" dismisses the question.
- Migration 0076. `test_knowledge.py` is in deploy.sh.


## 29 Dec 2026: AI Employee 2.0, phase 1 (Instructions tab) → anything touching compose.py, a version's prompt or exotel_app's call notes

- Every employee page has an **Instructions** tab (`dashboard/instructions.py`, `_employee_instructions.html`). It holds the business's instructions, shared by all its employees (`workspaces.instructions`, up to 8,000 characters, its own history in `business_instructions`), and the employee's own (`employees.instructions`, up to 15,000; the Pipeline's Train page saves through the same code). It also shows "What X is told": the live or draft prompt cut into its sections, and the notes the agent adds on each call.
- `compose()` adds two sections: `# Company` (the business's text, after Identity, only when there is some) and `# Conduct` (`UNIVERSAL_RULES` in `voice_agent/effective_prompt.py`, every employee, before Guardrails). A test that lists a prompt's sections needs Conduct.
- The per-call note builders (`call_notes`, `turn_instructions`, `reply_reminder`, `facts_and_honesty`, `LENGTH_RULE`) moved from `exotel_app.py` to `voice_agent/effective_prompt.py`. exotel_app imports them, so the old names still work. Change them there: the tab's preview uses the same code.
- `voice_agent/caller_memory.note()` now tells every employee to confirm a remembered name once before using it.
- The routing stamps `employee_versions.loaded_at` the first time it loads a version, and the tab shows "in calls since". Saving the business's text sets `workspaces.instructions_at`, which marks every employee unpublished until its next publish. Prompts stay frozen per version.
- Migration 0075. `test_instructions.py` is in deploy.sh.


## 29 Dec 2026: Live Campaign Monitor QA (phase 7) → anything touching the Pipeline's calling, bookings or team updates

- `test_pipeline_journey.py` (in deploy.sh) runs one person end to end: upload, Start calling, an invalid number, a talked call, WhatsApp delivered then read, a YES tap, counselling, admission, the run completing, team updates. It then checks that Live, Reports, Bookings and the Journey agree, and that running every worker again, two team-update workers at once, a second Start calling and a restart change no count.
- Saving a booking with nothing changed (a second click on the same form) writes nothing: no event, no activity line, no team update.
- A team-update test goes at most once a minute (its key is the minute).
- The Journey's "Called us first" is the earlier of the person's created_at and their first call on the timeline (people sorted after an older call).
- On a phone, the open Pipeline tab and the report's latest days scroll into view (`app.js`, with the employee tabs).

## 29 Dec 2026: Reports and the contact journey (Live Campaign Monitor, phase 6) → anything touching pipeline_call_outcomes or pipeline_bookings

- `dashboard/pipeline_reports.py`, page /pipeline/reports (a "Reports" tab), downloads /pipeline/reports.csv and .xlsx (three sheets: contacts, calls, by day). No migration.
- Everything is counted from `pipeline_call_outcomes` (0072): calls sorted before 29 Dec have no outcome row, so they're not in the reports. The journey falls back to a 30 s+ call on the timeline for "Talked".
- Employee = the run's employee for AI calls, the call's employee for incoming ones. Bookings count when made on or after the range's first day.
- Phone numbers are masked in the page and both downloads. CSV cells go through `leads._cell`; xlsx cells are inline strings, so nothing in a name runs as a formula.
- The Jinja `length` filter is overridden in this app (a call's length). Use `count`.

## 29 Dec 2026: Team updates on WhatsApp (Live Campaign Monitor, phase 5) → anything touching pipeline_team_*

- `dashboard/pipeline_team_updates.py`, migration 0074. Updates go to chosen members' own phones (max 5; the WhatsApp API can't post to groups) as one UTILITY template, `callvilo_team_update`. It is kept OUT of `pipeline_whatsapp.TEMPLATES` on purpose: the tests and the pilot checklist count those eight. It has its own "Send it to Meta for review" button.
- What triggers one: run started / every N done / paused / held by the wallet guard (once a day per run) / completed or stopped; a counselling confirmed, a meeting booked or an admission confirmed; an interested call outcome (unless interest_level says low/medium); a daily summary at `daily_at`. Only what happened after `since` (switch-on) and in the last 2 h is reported.
- Idempotent: the row is inserted (unique workspace, trigger, key, phone) BEFORE sending. A failed send is never retried; the page shows the reason. At most 40 a day to one number.
- Statuses: `whatsapp.py`'s status loop falls through to `pipeline_team_updates.status` when no chat message matches the wamid.
- A team member who replies gets an ordinary inbox chat, which the AI answers like anyone else. They can be added to Settings > "Numbers the AI doesn't answer" if needed.

## 29 Dec 2026: Bookings and admissions (Live Campaign Monitor, phase 4) → anything touching Set meeting, Mark enrolled or meeting_at

- **What:** `dashboard/pipeline_bookings.py`, migration 0073 (`pipeline_bookings`), page `/pipeline/bookings` (a
  Pipeline tab), a section on the person page, tiles on the Live page. Three tracks: counselling (any person),
  meeting (HODs), admission (students), each with the statuses in the 0073 comment. Only the team writes rows;
  calls never do. One open booking a person a track, one admission a person (unique indexes).
- **Tied in both ways:** a meeting booked with a time calls `pipeline.set_meeting` (meeting_at, Meeting booked,
  reminder clock), cancelled clears meeting_at; Set meeting (`act` "meeting") writes the booked meeting via `mirror`.
  An admission confirmed with a batch calls `pipeline.enrol`; Mark enrolled writes the confirmed admission. Both
  helpers were split out of `pipeline.act` (behaviour kept; a batch that isn't the workspace's is now refused).
- **Not counted:** the Bookings page suggests people who look ready (by their list) with an Add button; they are
  never in the figures until added.


## 29 Dec 2026: WhatsApp after a call (Live Campaign Monitor, phase 3) → anything touching sort_call's to-dos or pipeline_rules

- **What:** `dashboard/pipeline_wa_auto.py`, no migration. A switch per call outcome (interested, needs counselling,
  call back, fee question, wants the brochure) on the WhatsApp page ("After each call"), saved in
  `workspaces.pipeline_rules` as `wa_<outcome>: false`. `pipeline.sort_call` takes the AI's WhatsApp to-dos
  (`SENT_ONCE` kinds) out of the decision when it is off for the call's outcome, and the timeline says so. The other
  outcomes are shown as Never / None and can't be switched.
- **`pipeline_calls.save_rules` now merges**: it replaces only the call rules' keys, so the `wa_*` keys survive.
  Anything else writing `pipeline_rules` must do the same.
- **Live page panel:** the AI's WhatsApps to the run's people since the run began (until the list's next run), from
  `whatsapp_messages.status`: pending (open send to-dos + sending), sent (never counted as delivered), delivered
  (read included), read, failed (with Meta's reason). Messages are matched to people by chat phone.


## 29 Dec 2026: Call outcomes (Live Campaign Monitor, phase 2) → anything touching sort_call, the dialler's hang-up or the person page

- **What:** `dashboard/pipeline_outcomes.py`, migration 0072. Every pipeline call and every try that nobody picks up
  gets one row in `pipeline_call_outcomes`: status (talked/short/no_answer/busy/invalid/failed), one of 12 outcomes,
  tags (e.g. fee question), the AI's summary, intent, interest, questions, next action, and the hang-up cause.
- **Where rows come from:** `pipeline.sort_call` (talked calls and the nobody-spoke path), the outbound hang-up route
  in `web.py` (body read with `parse_qsl`; Vobiz cause fields mapped by keyword in `hangup_status`, unknown → No
  answer; invalid number is final, no retry) via the SQL `outbound_hangup_why`, and `dialer.py` when a call can't be
  placed (failed). One row per call id, or per (outbound id, attempt) for tries with no call.
- **Corrections:** the person page's "Calls and outcomes" section; owners and managers can change the outcome
  (`auto_outcome` keeps Callvilo's), which writes a team timeline entry and `pipeline.outcome_corrected` activity.
- **Live page:** results say the outcome, "Not reached" says why (no answer / busy / invalid / failed), and a donut
  shows the latest outcome per person in the run.


## 29 Dec 2026: Live calling (Live Campaign Monitor, phase 1) → anything touching the dialler or pipeline call to-dos

- **What:** `dashboard/pipeline_live.py`, migration 0071. Start calling now makes a **run** (`pipeline_runs`: list,
  state running/paused/stopped/completed, who started it, the AI employee) and tags the first calls it opens
  (`pipeline_tasks.run_id`); the browser goes to `/pipeline/live/<run>`. Pressing Start calling again while the
  list's run is running adds to it; while it is paused it is refused (one live run per list, a unique index).
- **Pause** moves the run's queued `outbound_calls` 100 years ahead (never claimed) and `pipeline_calls.queue_for`
  skips to-dos of a paused run; **Resume** brings them back (now, or after the retry gap of their last try);
  **Stop** cancels the to-dos not being dialled and their queued calls, and puts those people back to waiting
  (`ready_to_call`). A run with no open first call is marked completed when its page is read.
- **The page** counts only from records (to-dos, their latest outbound call, `calls.duration_s`, people's lists,
  `pipeline_events`); its body refreshes every 5 s with `X-Part: live` (static/app.js) and the page reloads when
  the state changes. While `dialer.WalletGuard` holds calls back it says so (`calls_held` template global).


## 26 Dec 2026: the Pipeline, part 5 (MayInKrish pilot): the lists in a Google Sheet → anything touching Google sign-in or the OAuth client

- **What:** `dashboard/pipeline_sheet.py`: the owner (or a manager) connects a Google account on the Pipeline's Overview;
  Callvilo makes one spreadsheet in its Drive (tabs Interested, Deciding, Call again, Enrolled, Closed, Colleges,
  To-do, All calls since 29 Dec) and `pipeline_forever` rewrites it every minute when the lists changed (`pipeline_sheets.rows_hash`), RAW
  (no formulas). Nothing is read back. Migration 0053.
- **Google:** scope `drive.file` only (+ openid email), same OAuth client as sign-in and Calendar, redirect
  `DASHBOARD_URL/pipeline/sheet/callback`: **add it to the client's redirect URIs, enable the Google Sheets API in the
  project, and add the drive.file scope to the consent screen** before anyone connects. While the app is in Testing a
  connection lasts 7 days (then 'broken', "connect again").
- **Phone numbers:** masked (also inside summaries) unless "show full phone numbers" was ticked when connecting
  (`full_numbers_by`, `full_numbers_at`, activity log). The refresh token is sealed like the calendar's (own label).
- **Broken:** token refused or the sheet deleted → `status = 'broken'` with why; not retried until connected again (a
  new sheet if the old one is gone; the same sheet for the same account otherwise).


## 26 Dec 2026: the Pipeline, part 4 (MayInKrish pilot): automatic follow-up calls → anything touching the dialer, outbound_answered or call_records

- **What:** `dashboard/pipeline_calls.py`, run by `pipeline_forever` when OUTBOUND is not off: seven rules make the
  AI's call to-dos (first call for someone the team adds; call again after a call under 30 s; interest follow-up
  24 h after the brochure with no reply; resume reminder 2 days after asking; batch reminder the day before, with a
  WhatsApp reminder; feedback 7 to 14 days after the batch began; HOD meeting reminder the day before, with a
  WhatsApp reminder), each once for what it is about (`pipeline_tasks.ref`), and each switchable
  (`workspaces.pipeline_rules`, page `/pipeline/calls`). Due to-dos are queued with `pipeline_queue_call()` as
  `outbound_calls` with purpose `'pipeline'` (`pipeline_step`, `pipeline_task_id`). Migration 0052.
- **The dialer is unchanged** apart from `claim_due_callbacks`: a Pipeline call needs the Pipeline on and its number
  in `pilot_numbers` (empty = nobody), and is given up after `call_by` (a reminder after its day). Hours, days, tries,
  credit, one call at a time: as for callbacks (a `callout_settings` row is made with the defaults if missing).
  The Calls out page and its counts leave Pipeline calls out (`purpose IN ('callback', 'reminder')`).
- **The agent:** `outbound_answered` also returns `pipeline_step` and `pipeline_person` (kind, college, course and
  batch start, meeting time); `voice_agent/outbound.py` has an opening and a note per step (en, te; others open in
  English). Only first call / call again / interest follow-up may book or write a lead
  (`Outbound.writes_lead` → `CallRecord.outbound_lead`).
- **After the call:** `pipeline.sort_call` finds the queue row by `result_call_id`: nobody spoke → a timeline line
  only; they spoke → the to-do done, then sorted as usual (conversations) or only noted (reminders: a team to-do if
  they want a change, No if they say no). Never reached → `settle_for` closes the to-do (first call / call again /
  follow-up: No response; reminders: a team to-do). A brochure WhatsApp is never sent twice.
- **Person page:** "Set the meeting" for HODs (`pipeline_people.meeting_at`, also kept from a booked call) and
  "Call now" (any step, due at once: for trying the calls on a test phone).

## 26 Dec 2026: the Pipeline, part 3 (MayInKrish pilot): WhatsApp → anything touching whatsapp.py ingest or whatsapp_api

- **What:** `dashboard/pipeline_whatsapp.py`, run by the dashboard's `pipeline_forever` (only when WHATSAPP is not
  off): the AI's WhatsApp to-dos from part 2 are sent as approved templates (`placement_student_brochure`,
  `placement_resume_request`, `placement_college_brochure`; two reminder templates for part 4), YES / NO taps and
  resumes (documents, photos) coming back are handled (`pipeline_due_replies()`), Meta's review read every 10 min.
  Page `/pipeline/whatsapp`: brochures (PDF, in `pipeline_files`: the server's dashboard writes no files), the
  templates and their status, "Send to Meta for review". Migration 0051.
- **Who gets one:** said yes to WhatsApp on the call AND a pilot test number (empty list = nobody) AND no
  no-contact / do-not-call / STOP / no-AI list, 9 AM to 8 PM their time, from the workspace's connected number.
  A failing send: 3 tries, 30 min apart, then a team to-do.
- **Brochure link:** `/b/<workspaces.brochure_token>/students|colleges`, public (Meta fetches it; the template's
  URL button is `…/b/{{1}}`), the sample PDF (`dashboard/simple_pdf.py`) until one is uploaded. Never resumes.
- **whatsapp.py ingest:** keeps media ids for documents and photos (and a document's filename); a chat started by
  phone moves onto the BSUID when they reply; a button tap or a file from someone on a Pipeline's lists gets no AI
  reply and no chat lead (the Pipeline answers it).
- **Unverified against live Meta:** the send shape of the URL button parameter (`sub_type: url`, `index`) and the
  template create body; the first real send to a test phone settles it.

## 26 Dec 2026: the Pipeline, part 2 (MayInKrish pilot): every call sorted → anything that writes calls, leads or do_not_call

- **What:** in a workspace with the Pipeline on, the dashboard's `pipeline_forever` worker (every 10 s,
  `dashboard/pipeline.py`) sorts each new call (`pipeline_due_calls()`, calls since `workspaces.pipeline_since`)
  into one person per number (`pipeline_people`): a list (segment), a timeline (`pipeline_events`, one per call: so
  a call is sorted once) and to-dos (`pipeline_tasks`, the team's or the AI's, at most one open of a kind). Pages
  `/pipeline` (Overview), `/pipeline/people`, `/pipeline/people/<id>`, `/pipeline/todo`; the owner's 9 AM email
  (`daily_once`, claimed in notices_sent). Migration 0050.
- **The rule** (`decide`, pure): under 30 s or a closed/no-credit call → Call again + one AI call back next morning
  (No response if short again after that call back was done); a wrong number; opted out (do_not_call from the call)
  → No + no contact; HOD → HOD yes / Meeting booked / HOD no; student yes → Interested (+ ask resume), unclear →
  Waiting for reply (+ brochure YES/NO), no → No (AI to-dos cancelled); a fee word → a team to-do; no WhatsApp →
  team phone follow-up. Resume received / Enrolled / Meeting booked are never moved back by an unclear or short call.
- **The lifecycle lists** (29 Dec 2026, migration 0065): the lists above were renamed into one lifecycle for students
  (New lead, Contact attempted, Interested, Counselling / decision pending, Resume pending, Resume received,
  Qualified / ready to enrol, Enrolled, Not interested, Lost / inactive, Wrong number) and one for colleges (New
  college contact, Contacted, Interested, Requirement identified, Meeting proposed, Meeting booked, Meeting completed,
  Proposal / discussion, Partnership confirmed, Not interested, Follow-up later). `pipeline.list_for` keeps each person
  on their own side (a trigger does too). Call again, Waiting for reply, Fee enquiry, Callback scheduled and WhatsApp
  pending are flags from open to-dos (`pipeline.flags`). `pipeline_people.contact_type`: student, job seeker, working
  professional, parent, college, existing student, partner college, general. The team moves people with Move to list;
  old `?list=` links still work (`OLD_LISTS`).
- **Sorting by content** (29 Dec 2026, part 2, migration 0066): `said_enough` — a short call with a clear no, a
  meeting agreed or an interest named is sorted by it; only an empty short call is a contact attempt. A college with
  `NEED_FIELDS` noted is Requirement identified; a day agreed on the call is Meeting proposed (Meeting booked only
  when the Google Calendar is connected, or by the team). The resume request sent moves a student to Resume pending
  (back to Interested if Meta later says it failed). `pipeline.onward` keeps automatic steps from moving anyone down
  a list (`RANK`; closed lists excepted); `segment_at`/`segment_by` (trigger + `act`) keep a call that began before
  the team's move from undoing it.
- **More detail from each call** (29 Dec 2026, part 3, migration 0067): the placement template collects 18 details
  (`LIMITS["fields"]` is 20): who they are (with a college contact's designation), current or passing year, skills,
  career goal (core or IT), location and a college's requirements are asked; objections, interest level, next step
  and why a person is needed are `noted` (employee_fields.noted, "Noted, never asked" in the editor): never in the
  Task's details to collect, never "still needed" on the goal checklist, never told back on a later call, but noted
  after the call like the rest. A person's page shows them under "Noted from the calls". An employee hired before
  keeps its own details until they are changed and it is published again.
- **The team's steps and priorities** (29 Dec 2026, part 4, migration 0068): `pipeline_tasks.priority` (high,
  medium, low) and `reason`. `TASK_PRIORITY` gives each team to-do kind its own (a fee question high); a noted
  interest level of hot raises it to high, cold lowers medium to low (`_prioritise`); a noted reason why a person is
  needed becomes a high "Talk to them" to-do (kind `handoff`), or the fee to-do's reason. An overdue to-do is always
  high (`PRIORITY_SQL`); the To-do list, Overview, a person's page, the sheet and the 9 AM email go highest first and
  show the reason. A person's page has the team-only steps as buttons (`TEAM_STEPS`: Qualified and Lost for a
  student; Meeting completed, Proposal, Partnership confirmed and Follow-up later for a college); `MOVE_DONE` cancels
  the to-dos a step makes needless. People filters: flag, who they are, interest (hot, warm, cold). The sheet's tabs
  are now Interested, Deciding, Call again, Enrolled, Closed, Colleges, To-do (with Priority and Why), All calls; a
  sheet made before gets the new tabs added and keeps its old ones, no longer written.
- **Follow-ups tied to lists** (29 Dec 2026, part 5, migration 0069): each automatic step is for one or more lists
  (`pipeline.STEP_LISTS`, the same as SQL `pipeline_step_lists()`, a test checks): the resume reminder only on
  Resume pending, the interest follow-up only on Counselling / decision pending, reminders and feedback only on
  Enrolled / Meeting booked, the call back after a short call only on the early lists. The trigger
  `pipeline_people_steps` cancels the AI's open steps that don't fit when someone moves (any writer: team, call,
  WhatsApp, rule); `decide` never plans one that doesn't fit; `queue_for` drops one as a safety net. The first
  call (someone uploaded may come on Interested), a call back they asked for and the WhatsApp sends are not tied to
  a list. Timings: `workspaces.pipeline_timings`, edited on
  Train the AI (`pipeline.TIMINGS`: call back hour 9 am-7 pm, default 10 am; brochure follow-up 4-168 h, default 24;
  resume reminder 12-336 h, default 48; feedback 3-30 days after the start, default 7); only values that differ
  from the default are kept. The Calls page's rule lines show the workspace's own timings.
- **Part 6** (29 Dec 2026, migration 0070): the team's open to-dos from before part 4 get their kind's priority and
  reason (a test checks 0070 against `TASK_PRIORITY`). Production had nothing else to move: every person was on
  their side, all noted as students, and no open AI step was out of place. QA on the laptop: the Overview, People
  (filters two to a row on a phone), a person's page ("The team's steps"), To-do, Calls and Train, light and dark.
- **The AI's to-dos only wait** until part 3 (WhatsApp) and part 4 (automatic calls) carry them out.
- **Test numbers** (`workspaces.pilot_numbers`, ≤50, Overview): while there are any, only these can be added by hand
  (and, in later parts, messaged or called). The overall summary is put together from the fields (no paid request).
- `./deploy.sh pipeline on` now sets `pipeline_since` when it switches on: calls from before are never sorted.

## 26 Dec 2026: the Pipeline, part 1 (MayInKrish pilot): Train the AI → anything that composes prompts or reads employees

- **What:** a per-workspace Pipeline section (`workspaces.pipeline`, off; `./deploy.sh pipeline on|off`). Part 1 is
  Train the AI (`/pipeline/train`, `dashboard/pipeline_train.py`): the owner's own instructions in one large box
  (`employees.instructions`, at most 15,000 characters; each save in `employee_instructions`) and the workspace's
  courses and batches (`pipeline_batches`). Migration 0049.
- **The prompt:** `compose.compose(..., batches=)` adds `# Business` (the owner's words, after a lead line) and
  `# Batches` right after `# Identity`, only when there are any: every other employee's prompt is unchanged. Their
  words can't open a section (a leading `#` is dropped). Campaign calls swap only `# Task`, so both stay.
- **A new job:** `education_placement` ("Placement training calls", template `placement_inbound`): students and
  college HODs, never a fee, never a promised job. It is not the education industry's enquiry job (coaching is).
- **Discard** puts `instructions` back too (the version snapshot carries it; older snapshots leave it as it is).

## 24 Dec 2026: auto-release of unpaid customer numbers

- **Bought numbers now pay rent every 30 days**, lined up with Vobiz's renewals (`phone_numbers.rent_cycle_days`,
  `vobiz_renews_at`, `release_sent_at`; migrations/0048). Unpaid 6 h before Vobiz renews it, a number is released;
  paid within 24 h, it is taken back. Details: docs/NUMBER_RELEASE.md, "As built".
- **If your code resets `rent_paid_until`** on a bought number, keep it on the 30-day cycle, or the release times
  go wrong. A top-up must still call `charge_number_rent` (it already does in add_credits and Razorpay): that is
  how a released number gets paid and taken back.
- `AUTO_RELEASE` (off | alert | live) in dashboard.env; `./deploy.sh auto-release`. The red countdown in the menu
  (`release_timer` in the shell context, app.html) shows only when it isn't off.

## 15 Dec 2026 (night): WhatsApp AI chat (W2) → anything that reads leads, the nav or dashboard.env

- **What:** customers message a business's WhatsApp number; the AI answers as one of its employees; the
  team can reply, take over and hand back; a chat becomes a lead. Official Meta Cloud API only. Setup and
  design: `docs/WHATSAPP.md`. Off in production (`WHATSAPP=off`) until `./deploy.sh whatsapp live`.
- **Migration 0038:** `whatsapp_numbers`, `whatsapp_chats`, `whatsapp_messages` (RLS like the rest), and
  `leads.wa_chat_id` (one lead per chat, unique). A WhatsApp lead has `call_id` NULL: code that assumes every
  lead has a call must allow for it. `callvilo_dashboard` may now INSERT into `leads`.
- **The worker** runs inside the dashboard (`whatsapp_brain.whatsapp_forever`), not the agent: restarting
  the agent doesn't touch WhatsApp, restarting the dashboard pauses replies for those seconds (none are lost;
  due chats are claimed again).
- **dashboard.env:** `WHATSAPP`, `WHATSAPP_AI`, `META_APP_ID`, `META_APP_SECRET`, `META_CONFIG_ID`,
  `WHATSAPP_VERIFY_TOKEN`, set by `./deploy.sh whatsapp-app` / `whatsapp live|off`. Each number's business
  token is sealed in the database, never in a file.
- **Not charged yet:** AI replies cost us a Sarvam call each; pricing them is the next step.

## 15 Dec 2026 (evening): billing at cost, behind a switch → anything that reads credit_ledger, pricing.json or charges

- **The model** (decided 15 Dec): a top-up keeps 30% as Callvilo's fee, and the rest is credit. A call
  then takes what it cost us, with GST, from that credit. Our margin is the fee. It is off until
  `pricing.json` says `"billing": "at_cost"`; today it is `"per_minute"` (₹5/₹7 a minute, as before).
- **`credit_ledger`** (migration 0037): a new kind, `topup_fee`, always negative, written right after its
  `topup` by `dashboard/add_credits.py`. If you sum a ledger by kind, count `topup_fee` as money that left
  the credit, not as a charge for calls. An at-cost `call_charge` is one total; its note ends ", at cost".
- **Customers see only the total a call took** from their credit (the user's decision, 15 Dec), never its
  parts (line, speech, voice, AI) or providers. Those, and our margin, stay in `call_finance` (admin only).
- **`pricing.json` → `Pricing`:** new fields `billing`, `fee_percent` and `usual_per_minute`; `at_cost` is a
  property. At cost, `per_minute` holds the most a minute has cost (₹4 and ₹6.50). Estimates and reserves
  that use `call_charge()` (campaign reserves, the dialler's minimum) stay cautious with no change.
  `topup_split()` gives a top-up's (credit, fee).
- **Payments, later:** a gateway top-up must write the same pair as `add_credits.add()`: a `topup` for what
  was paid, then a `topup_fee` for `topup_split()`'s fee, one millisecond later.
- **During a call,** at cost, it is wrapped up when the credit left would run out at the most a minute
  costs, but never before a minute (`pricing.credit_seconds`).

## 15 Dec 2026: the wallet check reads Cartesia's credits from Cartesia → anything that reads wallets or dashboard.env

- **What:** `dashboard/cartesia_api.py` sends `GET https://api.cartesia.ai/balance` with an admin key
  (`Authorization: Bearer sk_car_admin_…` and `Cartesia-Version: 2026-08-14`). It uses
  `remaining_credits` and `as_of`, and ignores `remaining_agent_cents`, which is Cartesia's own voice
  agents.
- **The key:** `CARTESIA_ADMIN_API_KEY`, in the server's dashboard.env only. `./deploy.sh
  cartesia-admin-key` asks for it with typing hidden, restarts the dashboard, then reads the balance
  once. It is not the agent's speaking key (`./deploy.sh cartesia-key`).
- **Where it is used:** `wallets.gather(..., cartesia_reader=)`, called by the hourly watcher and by
  `./deploy.sh finance`.
  - Read: Cartesia's figure, never stale.
  - The read fails: the figure entered by hand, with the failure said, and at least stale, so it is alerted.
  - No key: as before.
- **Still entered by hand:** the plan's renewal date (`./deploy.sh provider-balance cartesia <credits>
  <date>`). Cartesia's answer has none.

## 15 Dec 2026 (night, later): test calls from a campaign's page, and a campaign's answers kept with the lead → anything that reads outbound_calls, leads.fields or note_details

- **Test calls (`dashboard/campaign_tests.py`, migration 0035):** the "Make test calls" button on a
  campaign's page makes real calls with that campaign's script.
  - It calls the first 5 people on the list who can be called from the business's number, one at a time.
  - It needs neither OUTBOUND nor CAMPAIGN_CALLS. The button only shows for a workspace switched
    on with `./deploy.sh campaign-tests on|off` (`workspaces.campaign_tests`).
  - Calls go out between `calls_out.EARLIEST` and `LATEST` only, at most 20 a day per business.
  - It refuses a promotional campaign or one with no saved script.
  - It checks our Vobiz wallet first, as the dialler does.
  - `place_campaign_test` puts each call in `outbound_calls` as a campaign row that is already
    'calling', with `consent_said` 'Test call from the campaign's page'. It gets one try, like
    `place_test_call`.
  - The dashboard places the call itself through Vobiz, so it needs the Vobiz keys and
    OUTBOUND_ANSWER_URL; on a laptop a mock dials nobody. The agent answers it like any campaign call.
  - The campaign's own Calls counts and the dialler leave test rows out. Conversations labels them
    "test call".
- **A campaign's answers (`outbound.campaign_details`):** on a campaign call, the agent notes each
  of the script's questions as an extra detail, `campaign_q1`, `campaign_q2` and so on, along with
  the employee's own details.
  - They are saved in `leads.fields`.
  - The conversation page shows each answer under its question, read from the campaign's script.
  - The campaign's tables get a column per question. Contacts only gets these columns once
    someone has answered.
  - A campaign call the person spoke on is always a lead (`is_lead`), even one marked 'not interested'.

## 15 Dec 2026 (late night): Phase 10e, campaigns pause when people ask not to be called → anything that reads campaigns or do_not_call

- **Why:** TRAI bars a sender after 5 complaints in 10 days. We never see complaints made to TRAI.
  The nearest signal we have is people asking us not to call them, so we stop at that count.
- **What counts:** `campaign_optouts(ws, now)` (migration 0034) counts `do_not_call` rows with
  source `'caller'` whose call was a campaign call's result.
  - Only the last 10 days count, and only since the owner last confirmed a review
    (`callout_settings.optouts_reviewed_at`).
  - Inbound callers' opt-outs and numbers the team adds don't count.
- **At 5, the dialler's claim pauses every running campaign of that business** (`paused_reason =
  'optouts'`) and logs each pause as Callvilo. This doesn't depend on CREDITS.
- **To resume, or to start another campaign, while at 5:** the owner ticks that they've read the
  scripts and lists through. That sets `optouts_reviewed_at`, so the count starts again.
- **The campaign page shows:**
  - a warning;
  - the pause reason;
  - the campaign's own "Asked not to be called" count.
- **Not built: the 140-number part.** It waits for Vobiz's answers (user, 15 Dec). Promotional
  campaigns still can't start, and contacts who need a 140 number are still never queued.

## 15 Dec 2026 (night): Phase 10d, a campaign calls only what its credit covers → anything that reads campaigns or activity

- **Each campaign has a reserve:** `campaigns.reserve_paise` (migration 0033) is the most one of its
  calls can cost. That is the script's longest call plus the one-minute grace, at the employee's
  voice rate. For example, a 3-minute script costs ₹20 in a Starter voice and ₹28 in a Premium one.
  - The dashboard sets it on Start and on Resume, and whenever a started campaign's script is saved,
    reset or drafted (`dashboard/campaign_scripts.py` `reserve`).
  - Changing an employee's voice alone doesn't update it. Resume and script saves do.
- **With CREDITS=1:**
  - Start and Resume are refused unless the balance covers one call ("Add credit first: …").
  - The page says how many calls the balance covers, before Start and while running.
  - The dialler places a campaign call only while the balance is at least the reserve.
  - A running campaign with calls waiting that the balance can't cover is paused, with
    `campaigns.paused_reason = 'credit'` (Pause sets `'owner'`). The pause is logged in the
    workspace's activity as actor "Callvilo". The calls keep their tries; the owner resumes after
    adding credit.
- **New policy:** `owner_logs` lets `callvilo_owner` (the functions' owner) insert activity rows in
  any workspace. It can't read or change any. The claim needs it, because it runs in no workspace.
- **With CREDITS off:** nothing changes. Calls aren't charged, so there is no coverage and no pause
  for credit.

## 15 Dec 2026 (evening): Phase 10c, a campaign's calls → the agent and anything that reads outbound_calls

- **A campaign can be started** from its page (owner or manager) when CAMPAIGN_CALLS=1. CAMPAIGN_CALLS
  only works with CAMPAIGNS on, and is off (0) by default in production.
  - Start needs: a live employee with a working number, a saved script, and at least one contact
    who can be called from the ordinary number.
  - Sales, win-back and offer campaigns can't start, because they need a 140-series number.
  - Start queues one `outbound_calls` row per such contact, with purpose `'campaign'` and new
    columns `campaign_id`, `contact_id` and `call_by` (migration 0032). Contacts on the do-not-call
    list and contacts who need a 140 number are never queued.
  - Each row's consent is the owner's word about the list (`campaigns.declared_at`).
- **The dialler places these calls like callbacks**, using the business's calling hours, days, tries
  and gap from Calls out:
  - callbacks and reminders always go first, and it is still one call at a time per business;
  - a paused campaign holds its calls;
  - an enquiry is given up after its 7 days (`call_by`);
  - a stopped or deleted campaign's late retry is cancelled;
  - a campaign with nothing left is marked `finished`.
- **Pause, Resume and Stop** are on the campaign's page. Stop cancels the calls still waiting; a
  call already under way ends normally. A paused campaign's script can be changed, and a new
  employee takes over the calls still waiting.
- **The agent:** `outbound_answered` now also returns `campaign_kind`, `campaign_script`,
  `contact_related_on` and `contact_fields`.
  - A campaign call opens and is noted from the campaign's script and the contact's row of the list.
  - It is cut one minute after the script's longest-call setting.
  - It may book only if the script's goal is a booking.
  - Its record closes the queue row as for any outgoing call.
- **Calls out's own lists leave campaign calls out.** Conversations labels them "a campaign call".
- **Not yet built:**
  - credit coverage for a whole campaign (10d);
  - the 140-number path (10e).
- **Before any real customer is dialled:** the Vobiz answers (9a) and a native-speaker check of the
  openings.

## 15 Dec 2026 (later): the dialler waits for our Vobiz wallet → the admin area

- **With OUTBOUND=live, nobody is dialled while our Vobiz wallet is short.** "Short" means under what
  a number purchase must leave: the ₹50 floor plus our number renewals due in the next 5 days.
  Below ₹0, Vobiz fails outgoing calls.
  - The same applies while the wallet can't be read.
  - The calls wait in the queue, and no tries are used.
  - Dialling resumes by itself within 5 minutes of a top-up.
  - Each look reuses one reading for 5 minutes (`dashboard/dialer.py` `WalletGuard`).
- **The alert:** `outbound alert: outbound calls held: ...` in the journal, emailed to ALERT_EMAIL
  once a sender is on. It comes when dialling is first held, then hourly while it stays held.

## 15 Dec 2026: dashboard edit and delete, plus polish → anything that reads leads

- **Leads can now be deleted** (owner or manager, from a lead's page). Migration 0031 grants `DELETE`
  on `leads` to `callvilo_dashboard`.
  - The call and its transcript stay.
  - A callback still queued for that lead is cancelled first, with result "Its lead was deleted".
  - Anything that keeps a lead id should expect the lead to disappear (`outbound_calls.lead_id`
    becomes null).
- **Leads can be edited:** details, outcome and call-back time. A corrected detail loses its
  "Check this" flag. Logged as `lead.edited` and `lead.deleted`.
- **Campaigns** can be renamed, and retyped while still a draft (`campaign.edited`). A new type or
  list source needs the owner's tick again.
- **Facts** can be deleted (`fact.deleted`).
- **Local demo data:** `dev/demo_data.py` fills a local dashboard with a demo workspace. It refuses
  to run against anything but 127.0.0.1.

## 14 Dec 2026 (evening): Phase 10b, a campaign's script, drafted with AI and practised in the browser → still nothing dials

- Each campaign page has a Script card: who makes the calls, the goal (book, quote, call back, confirm,
  pay date, renew, score, interest), what the calls are about, the line after the AI says who it is,
  up to 5 questions, up to 8 "if they say… it answers", the owner's rules, the longest call and the
  language. It starts from a script per kind (voice_agent/campaign_script.py PLAYBOOKS: no prices,
  no numbers). Beside it: what the first person on the list hears first, and the note the AI gets.
- Always kept, whatever the owner writes: the opening starts with the AI's name, the business and
  that it is an AI; no price, discount or date that isn't in the facts; a no is accepted after one
  try; anyone who doesn't want calls is told they won't get more; END_CALL ends the call.
- "Draft it with AI" (ASSISTANT; one AI action, counted like the hire screens'): writes the opening,
  questions, answers and rules from the goal, the offer and the employee's facts; a line with a number
  that isn't in the facts or the owner's words is left out (dashboard/grounding.py).
- "Practise a call": a browser test call (TEST_CALLS, same 10 free minutes a day) that carries the
  script and the list's first contact. The agent opens it live with the campaign's opening and adds the
  campaign's note to every request (voice_agent/outbound.py, purpose 'campaign'). Listed on the
  campaign page; never in Conversations or Leads.
- migrations/0030_campaign_scripts.sql: campaigns.script, test_calls.campaign and campaign_id,
  test_call_claim returns campaign (dropped and made again). The agent restarts with this deploy.
  Next: 10c (placing the campaign's calls), after Vobiz answers.

## 14 Dec 2026 (afternoon): Phase 10a, Campaigns: lists of people to call, uploaded and checked (CAMPAIGNS, off in production) → nothing dials

- Calls out now has tabs: "Callbacks and reminders" (CALLS_OUT) and "Campaigns" (CAMPAIGNS; `./deploy.sh campaigns on|off`).
- A campaign: a name, what the calls are for (8 kinds: sales, follow up enquiries, reminders, payment due,
  renewal, win-back, feedback, offers), the employee who calls, and who is on the list, with the owner's
  word that they may call them (stored: who and when). Then a .csv or .xlsx of up to 500 contacts
  (.xlsx read with the standard library). Columns found from their contents; the owner can change them.
  Left out: not an Indian mobile number, the same number again, on the do-not-call list.
- Which contacts need a 140-series number (TRAI press release 11/2025): sales, win-back and offers; a list
  that isn't the business's own; enquiries older than 7 days or undated. Shown only: the dialer comes in 10c,
  and the rule is enforced in 10e. Vobiz is to confirm the details (9a).
- migrations/0029_campaigns.sql (campaigns, campaign_contacts; RLS; the dashboard only). Privacy page: a line on
  uploaded lists, kept until the business deletes the campaign. Next: 10b (the script for each kind).

## 14 Dec 2026 (after the first test call): calls no longer cut at 45 s; only agreed times are booked; Outgoing on Conversations

- The outbound test call (./deploy.sh outbound-test) was cut 38 s after it was answered. Vobiz's record:
  "Scheduled Hangup", hangup_source Vobiz. `hangup_on_ring` counts from the start of ringing and ends
  the call then even once answered. The dialer now sends `ring_timeout` (45 s) instead, and a test
  makes sure `hangup_on_ring` is never sent. (`ring_timeout` is in Vobiz's request example but not in
  its parameter list; if it is ignored, an unanswered call rings for Vobiz's default time.)
- The same call's notes said "booked" with 11:00 on the Calendar, though the agent had only asked and
  the line was cut before the caller answered. voice_agent/details.py (AGREED_ONLY, on by default) now
  asks for the caller's words saying yes and the assistant's offer, and keeps "booked" and the time
  only if the transcript has the caller's words after the offer (or the caller naming the time).
- Conversations marks outgoing calls (callback, reminder or test), has an Incoming / Outgoing filter,
  and its CSV has a Direction column; a call's page says why we called.

## 14 Dec 2026 (later): Phase 9d, reminder calls the day before a visit (OUTBOUND off) → nobody is dialled

- **What it is.** A business turns on "Reminder calls" on the Calls out page; this switch is separate
  from callbacks. Before each claim, the dialer runs `queue_reminders` (migrations/0027), which queues
  a reminder (`outbound_calls.purpose = 'reminder'`, with `appointment_at`) for each booked lead that
  meets all of these:
  - its visit is tomorrow, in the business's time zone;
  - it was booked at least a day ahead, after reminders were turned on;
  - it's the number's latest lead (a later call may have changed or cancelled it);
  - it isn't done, and the number isn't on the do-not-call list.
  Reminders use the same hours, tries and dialer as callbacks. One not made before the visit's day is
  given up.
- **On the call** the AI asks whether the time still works, and never books or offers a new time.
  Its record writes **no lead**: the booking stays the lead and stays open. What they answered goes
  on the reminder's row: "Confirmed the visit", "Wants another time: call them" or "Wants to cancel:
  call them". Only a callback that reached them marks its lead done.
- **If your admin area or a payment touches leads:** a booked lead marked done before the day gets
  no reminder (and a waiting one is cancelled).

## 14 Dec 2026: Phase 9c, placing the callbacks (OUTBOUND, off in production) → nobody is dialled yet

- **What it is.** The dashboard's dialer (dashboard/dialer.py) looks every 30 s for queued callbacks that
  are due (`claim_due_callbacks`, migrations/0025). It only picks calls inside the business's hours and
  days, after the gap since the last try, and with tries left. The employee must be live, with an
  active number whose rent is paid, and the business needs credit for 2 minutes. One call at a time
  per business, and `OUTBOUND_MAX_LIVE` (2) in all. Vobiz calls the person; when they answer, the
  agent takes the call like any other. It opens by saying who it is, that it is an AI, and why it is
  calling (voice_agent/outbound.py). The call's record closes the queue row: `done` if they talked
  (the lead they asked on is marked done too), otherwise a try is used.
- **Statuses.** `queued → calling → done | queued again | gave_up`. No answer, or answered with
  nobody speaking, uses a try. After the last try the call is `gave_up`, and so is one not reached
  within 3 days of the time asked. If Vobiz refuses for a reason of ours (wallet, rate, number), the
  try doesn't count, the call is retried in 5 minutes, and an alert goes out.
- **Limits.** At most 3 callbacks to one number in 7 days (the queue trigger), 45 s of ringing, 11
  minutes on the line. Calls are charged to the business's credits like any other call.
- **Switching it on** needs our carrier's written answer on the outbound rules first, then
  `./deploy.sh outbound-url`, then `./deploy.sh outbound live` (which checks the Vobiz keys and
  `CREDITS=1`). `OUTBOUND=mock` exists only on a laptop.
- **If your admin area touches `outbound_calls`:** change it only through the functions; a row stuck
  in `calling` is freed by the dialer after 20 minutes.

## 13 Dec 2026 (night): Phase 9b, the callback queue (CALLS_OUT, off in production) → nothing dials yet

- **What it is.** An owner turns on "AI callbacks" on the new Calls out page. From then on, a caller who
  asks for a call back (a lead whose outcome is `call_back`) joins `outbound_calls` by itself: a trigger
  on `leads` does it (migrations/0024). The row keeps the consent: the caller's own call
  (`consent_call_id`), when it was, and the time they gave. Nothing places these calls yet; that is
  Phase 9c, after our carrier confirms the outbound rules in writing.
- **The do-not-call list** (`do_not_call`, per workspace). A number on it is never queued, and putting
  one on it cancels that number's waiting calls. The agent adds a caller who asked not to be called
  (the post-call notes' `do_not_call`; `DO_NOT_CALL=off` in the agent's env stops asking). The list is
  kept after the call's 90 days, and the privacy page says so.
- **If your admin area or a payment touches leads:** marking a lead done cancels its waiting call
  (trigger `lead_done_cancels`). Don't delete leads to "clear" them: the queue row would lose its lead
  (`lead_id` goes NULL) but stay waiting.

## 13 Dec 2026 (late): Phase 8 (email, number rent, privacy/terms) → payments and the admin area

- **A top-up must take any rent that is due, in the same transaction.** With credits on, a number
  whose rent is still unpaid at 6 PM India time on its rent date stops answering (callers hear the
  busy line). It starts again only when its rent is taken: `charge_number_rent(today, rent, workspace)`
  (migrations/0012) moves `rent_paid_until` on, and a trigger (migrations/0023) clears
  `phone_numbers.rent_stopped_at`. `./deploy.sh add-credits` already calls it after writing the top-up
  row; a Razorpay payment does the same (21 Dec 2026: `credit_razorpay_payment()`, migrations/0045, under
  the same balance lock, with today's India date and `load_pricing().number_rent` as the default rent).
- **Paying online (21 Dec 2026).** The cart's Pay button on Numbers & credits opens Razorpay Standard
  Checkout when `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` are set (`dashboard/payments.py`,
  `test_payments.py`). The amount is priced on the server; a payment is credited only after its
  signature checks out and Razorpay says it is captured, once per order. A payment whose page closed
  before it was confirmed is credited by Razorpay's webhook, `POST /razorpay/webhook` (payment.captured
  and order.paid, signed with `RAZORPAY_WEBHOOK_SECRET`; migrations/0046); one that can't be credited
  (wrong amount, an order paid twice) is a "payments alert" in the journal and to ALERT_EMAIL. The keys:
  `./deploy.sh razorpay-keys` (live keys, the server's dashboard.env) or `./deploy.sh razorpay-keys laptop`
  (test keys, dev/.env); each checks them with Razorpay first, makes the webhook secret and prints what
  to paste into Razorpay's webhook form. Not done yet: invoices and GST on them.
- **Email.** `EMAIL_SENDER=smtp` sends through any provider's SMTP relay (`dashboard/mailer.py`,
  `./deploy.sh email-setup`). A payment receipt can use `make_mailer(settings.email_sender, settings)`.
  To send something once, claim it first with `claim_notice(key)` (and `unclaim_notice(key)` if the
  send fails), as `dashboard/rent_notices.py` does.
- **For your admin area:** `summary_waiting()` lists what waits for us in every workspace (open number
  requests, stopped numbers, unfinished orders); `rent_stopped()` lists the stopped numbers. Both are
  executable by the dashboard role. A stopped number is never released by itself: that stays an admin
  decision (`./deploy.sh numbers-admin release`), since Vobiz charges a release fee.
- **Customer-facing tier names:** Sarvam voices are "Starter", Cartesia ones "Premium"
  (`pricing.TIER_NAMES`); the keys in pricing.json stay `standard` and `premium`.

## 13 Dec 2026: provider wallets (finance step 5) → Phase 5b admin area

- **Wallet check** (`dashboard/wallets.py`, `migrations/0019_provider_wallets.sql`). Every hour the
  dashboard looks at our wallets: Vobiz from its API (read-only), Sarvam and Cartesia from balances
  an admin enters (`./deploy.sh provider-balance`; neither has a balance API), less the usage
  measured since.
  - Each level (warn, urgent, stale, unknown) goes to the journal as `wallet alert: ...` at most
    once a day per provider and level. Email works as for the other alerts.
  - Alerts only: nothing is bought or changed.
- **It replaces the ₹2,000 reserve and the ₹3,000 low mark** (`VOBIZ_WALLET_RESERVE` and
  `VOBIZ_WALLET_LOW` are gone, and so is `./deploy.sh vobiz-wallet`). A number purchase must now
  leave the floor (₹50) plus the renewals of our numbers due in the next 3 days (with GST) in the
  Vobiz wallet. Change the rules with `./deploy.sh wallets floor|warn|urgent|topup|stale|renewal <n>`.
- **The tables** `provider_balances` and `wallet_alerts` are closed to the dashboard role. It
  reaches them only through `wallet_usage()`, `latest_provider_balances()` and
  `claim_wallet_alert()`.
- **For your admin area:** `./deploy.sh finance` now opens with the wallets and a "Number renewals"
  list. That list shows each number in our Vobiz account, its owner, its next renewal and whether
  the wallet covers it. A page can call `finance.wallet_report()`.

## 12 Dec 2026 (night): finance → payments and the Phase 5b admin area

- **Minimum top-up: ₹100.** It is `min_topup_paise` (10000) in `voice_agent/assets/pricing.json`,
  read as `load_pricing().min_topup`. Please refuse a customer payment below it, and read the value
  from there rather than repeating the number.
- **Customers never see our costs or margins.** They see only what they were charged: ₹5 a minute,
  or ₹7 for a premium voice. The Conversation, Conversations and Performance pages now show charges
  (`credit_ledger` `call_charge` rows), not our cost. Please keep costs out of anything a customer
  can open, including receipts and invoices.
- **New table `call_finance`** (`migrations/0017_call_finance.sql`): one row per call, with:
  - revenue (what was charged) and the list price;
  - why a call was not charged;
  - our cost by provider (Vobiz, Sarvam, Cartesia, Groq), including 18% GST, since we are not
    GST-registered.

  The agent writes it with the call. The dashboard role is granted nothing on it. Read it as a
  superuser, or ask us for a read-only grant for your admin role.
- **The finance page belongs in your admin area, later.** For now it is a terminal report,
  `./deploy.sh finance` (`dashboard/finance.py`). It will show:
  - revenue, cost per provider and margin, including margin per minute;
  - loss-making calls and their reasons;
  - profit per workspace;
  - provider wallets;
  - a monthly reconciliation against provider invoices.

  A page in your area can call the same functions.
- **Loss guard** (`migrations/0018_loss_alerts.sql`). A charged call that cost us more than it was
  charged is alerted once. The alert goes to the dashboard's journal as `finance alert: ...`, and is
  emailed to `ALERT_EMAIL` once an email sender is on. The dashboard reaches these calls only through
  `claim_loss_alerts()`, never the table itself. `./deploy.sh finance losses [days]` lists the
  calls with the reasons.

## 12 Dec 2026 (later): numbers, the final flow → Phase 5b (admin area) and payments

The plan changed: **our Vobiz master account owns every number**. There are no sub-accounts and no
customer KYC for now. `vobiz_subaccounts` (0015) stays empty, and the note below is out of date
where it mentions them.

- **Buying** is in `dashboard/number_buy.py` and `migrations/0016_number_purchase.sql`.
  - A workspace buys one number, for incoming calls, with its credits. Credits come from top-ups
    (Razorpay is the payments track: please keep `credit_ledger` as the only source of the
    balance).
  - The purchase is taken with `place_number_order()`, given back with `refund_number_order()`,
    and the number is put on the employee with `complete_number_order()`. All three run under
    the same per-workspace balance lock as the rent run (`pg_advisory_xact_lock(hashtext('balance:' || ws))`).
    If a top-up writes the ledger, please take the same lock.
  - New ledger kind: `number_purchase` (setup plus first month). Refunds are `refund` rows that
    carry `number_order_id`.
- **Order states** (`number_orders.status`): `paid` → `buying` → `bought` → `assigned`, or
  `refunded`. `held` means it needs us, and `held_reason` is `wallet` or `unclear`.
- **Wallet reserve** (replaced on 13 Dec, see above). Before buying, our Vobiz wallet must hold Vobiz's
  setup + monthly fee + 18% GST, plus the ₹50 floor and our numbers' renewals due in the next 3 days.
  Below that the order is held (`wallet`).
- **The admin views for your area** are in `dashboard/numbers_admin.py list`, available today as
  `./deploy.sh numbers-admin`. It shows:
  - the Vobiz wallet, and how much of it is free above what a purchase must leave;
  - every number with its workspace, employee and rent, plus Vobiz's own view of it (including its
    release fee: ₹0 on our existing number, ₹700 on every number in Vobiz's inventory on 12 Dec);
  - numbers on Vobiz that Callvilo doesn't have;
  - orders that need attention.

  Re-checking, refunding and releasing are there too. A page in your SSH-tunnel area can call
  the same functions.
- **Alerts** go to the dashboard's journal as `numbers alert: ...`, and also by email to
  `ALERT_EMAIL` (formerly `NUMBER_ALERT_EMAIL`) once an email sender is on. They cover a low wallet, a held order, a number
  that is bought but not on the Application, and rent unpaid past `grace_days`.

## 12 Dec 2026: Phase 5c (numbers and KYC) → Phase 5b (admin area)

**There are no admin pages on app.callvilo.tech.** We are not adding an `ADMIN_EMAILS` list or any
admin route to the customer dashboard. Admin views for numbers and KYC belong in the admin area
you are building for Phase 5b, the one reached through an SSH tunnel.

### What exists after step 1

- **Tables (migration `0015_numbers.sql`).**
  - `vobiz_subaccounts` has one row per workspace: the Vobiz *customer_use* sub-account's Auth ID
    (`SA_…`), `kyc_status`, `calls_blocked` and `kyc_checked_at`.
  - `number_orders` has one row per number a workspace asks for: the quoted price, Vobiz's fees
    (both in paise), `status`, `error` and the employee it is for.
  - Nothing writes to either table yet. The dashboard role can only `SELECT`, and row-level security
    limits it to its own workspace. An admin view needs to read across workspaces, so it should
    connect as its own role, not as `callvilo_dashboard`.
- **No sub-account tokens are stored anywhere.** We drive Vobiz with the master Auth ID and token
  only. These live in `/opt/callvilo/dashboard.env` as `VOBIZ_AUTH_ID` and `VOBIZ_AUTH_TOKEN`, and
  `./deploy.sh vobiz-key` writes them. Please don't add a column for a sub-account's token.
- **Vobiz client: `dashboard/vobiz_api.py`.**
  - `MockVobiz` handles everything: inventory, sub-accounts, KYC status, purchase, assignment to an
    Application, and release.
  - `LiveInventory` only reads Vobiz's inventory. It has no method that changes anything.
  - Two switches choose between them: `VOBIZ_INVENTORY` (mock or live) and `VOBIZ_API` (mock only
    for now).
- **Pricing: `number_price` in `voice_agent/assets/pricing.json`.** It is either a flat price
  (default ₹749 a month, ₹0 setup) or Vobiz's fee plus a margin. `dashboard/numbers.py` calculates
  it with `quote()`.
- **Admin listing in a terminal, until your area has a page:** `./deploy.sh vobiz-numbers [digits]`
  prints the numbers for sale exactly as the dashboard sees them, including Vobiz's fees and our
  price.

### What your admin area will probably want later (from step 2 on)

- Every workspace's sub-account and its KYC status, with a way to re-check one.
- Orders that are stuck or failed (`number_orders.status` / `error`), and refunds.
- Numbers on Vobiz that are not in `phone_numbers`, and the reverse (a reconciliation view).

Tell us the role or connection your admin area uses, so later migrations can grant it what it
needs. We will add a note here whenever a table you might read changes.
