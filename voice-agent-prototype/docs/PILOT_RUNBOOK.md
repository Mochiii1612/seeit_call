# MayInKrish pilot runbook (Pipeline part 6)

The pilot runs the whole Pipeline on our own main Vobiz number and our own WhatsApp number, with 10-20 test numbers
only. Nobody outside the test list is messaged or called: `pipeline_queue_call` and the dialer both check
`workspaces.pilot_numbers`, and WhatsApp sends only to test numbers that said yes on the call.

The Pipeline Overview (`/pipeline`) shows a **Pilot checklist** that reads the live state. It stays open while
anything is still to do, and folds once all of it is ready.

## 1. Set up (once)

| Step | Who | How |
|---|---|---|
| MayInKrish sign-in, which makes its workspace | client or us | Sign in at app.callvilo.tech with its own phone or email |
| Pipeline on | us | `./deploy.sh pipeline on` (asks the owner's email) |
| Test numbers (10-20) | owner | Pipeline > Overview > Test numbers |
| AI employee | owner | Hire > Placement training calls; voice female (Cartesia Divya or Bulbul) |
| Instructions + batches | owner | Pipeline > Train the AI: the big box, the batches (SAMPLE until real), Publish |
| Main number onto the employee | us, after OK | `./deploy.sh assign-number` (moves it off Karthik in Parthiv's workspace) |
| Credit | owner | Billing > Add credit (calls wait at ₹0) |
| WhatsApp number | us | New Indian number in WhatsApp Manager on Callvilo's WABA, then `./deploy.sh whatsapp-connect` |
| Meta messages | owner | Pipeline > WhatsApp > Send to Meta for review (about 1 day; the checklist counts the approvals) |
| Brochures | owner | Pipeline > WhatsApp > upload the student and college PDFs (a sample is sent until then) |
| Google Sheet (optional) | owner | Google Cloud: redirect URI `https://app.callvilo.tech/pipeline/sheet/callback`, Sheets API on, `drive.file` scope; then Overview > Connect Google Sheet |
| Calling hours | owner | Calls out > settings: 10:00-19:00 Mon-Sat by default; keep general callbacks and reminders off |

## 2. Test calls (in this order)

From a test phone, call the main number. After each call, wait about 10 s (the sorter runs every 10 s), then
check the person's page, the to-dos and the sheet.

| # | Call | Expect |
|---|---|---|
| 1 | Student, Telugu, 45 s+, interested, says yes to WhatsApp | List *Counselling / decision pending* (flag Waiting for reply once sent); brochure with YES / NO on WhatsApp (9 AM-8 PM) |
| 2 | Tap **YES** on that WhatsApp | *Resume pending*; brochure PDF + resume request |
| 3 | Send a PDF or photo as the resume | *Resume received*; team to-do "Review resume"; file on the person page |
| 4 | Student, English, hang up under 30 s without saying anything useful | *Contact attempted* (flag Call again); one AI call next day in calling hours |
| 5 | Student, clear no (even under 30 s) | *Not interested*; nothing more sent or called |
| 6 | Student asks the fee | AI never talks about fees: the team will call; flag Fee enquiry, team to-do |
| 7 | HOD, yes to campus training, agrees a meeting day | *Meeting proposed* (team confirms: *Meeting booked*; booked straight into a connected Google Calendar: *Meeting booked*); college brochure; reminder call + WhatsApp the day before a booked meeting |
| 8 | Team adds a test number by hand (People > Add person) | First AI call in calling hours |
| 9 | Brochure sent, no reply for 24 h | Interest follow-up call (once) |
| 10 | Mark a student Enrolled with a batch | Batch reminder the day before; feedback call 7 days after the start |

To skip the waits, use **Call now** on the person page. It still respects the test list and the calling hours.

Also check the 9 AM summary email to the owner the next morning.

## 3. Stop

- One person: their page > **Stop all contact** (do-not-call; queued calls are cancelled).
- One kind of call: Pipeline > Calls > switch the rule off.
- All AI calls: `./deploy.sh outbound off` (every workspace; queued calls wait).
- The whole Pipeline: `./deploy.sh pipeline off`.

## 4. Before real students

- Replace the SAMPLE batches and brochures with real ones.
- Get the client's written "fee only if placed" wording and put it in the instructions.
- Get a 140-series number, or recorded consent, before calling anyone off the test list (TRAI).
- Have a native speaker check the Telugu openings in `voice_agent/outbound.py` (PIPELINE_OPENING).
