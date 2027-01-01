#!/usr/bin/env bash
# The phone agent on the Hostinger VPS: https://callvilo.tech (200.97.176.183, Mumbai), and the
# customer dashboard beside it: https://app.callvilo.tech. Run from this machine.
#
#   ./deploy.sh setup    first time: copy code and .env, install everything on the server
#   ./deploy.sh push     after changing code: offline tests here, copy it, update packages,
#                        migrate the database, restart only the services whose files changed
#   ./deploy.sh setup-dashboard  once, after the push that first brings the dashboard: Postgres,
#                        its roles and passwords, the callvilo-dashboard service
#   ./deploy.sh google-signin  the dashboard's "Continue with Google" client: asks here for its
#                        ID and secret (hidden as you type), writes them into the server's
#                        /opt/callvilo/dashboard.env over SSH, restarts the dashboard only
#   ./deploy.sh otp-allowlist  sign-in codes for chosen numbers only, before an SMS provider:
#                        asks here for the numbers, sets OTP_SENDER=allowlist and OTP_ALLOWLIST
#                        in the server's /opt/callvilo/dashboard.env, restarts the dashboard only
#   ./deploy.sh codes    the sign-in codes the allowlist sender wrote in the last 15 minutes
#   ./deploy.sh sarvam-key  the dashboard's own Sarvam API key (for the assistant and greeting
#                        clips): asks here (hidden), writes it into the server's
#                        /opt/callvilo/dashboard.env over SSH, restarts the dashboard only
#   ./deploy.sh agent-sarvam-key  the phone agent's Sarvam API key (its speech recognition, voice
#                        and LLM): asks here (hidden), changes only the SARVAM_API_KEY line of the
#                        server's /opt/trana/app/.env (never ./deploy.sh env), offers to change this
#                        machine's .env too, then restarts the agent once no call is live
#   ./deploy.sh cartesia-key  the Cartesia API key, for employees with a Cartesia voice (Divya):
#                        asks here (hidden), sets only the CARTESIA_API_KEY line of the agent's
#                        /opt/trana/app/.env and of /opt/callvilo/dashboard.env (which records their
#                        greetings), restarts the dashboard, then the agent once no call is live
#   ./deploy.sh assistant on|off  the hire flow's assistant on Sarvam (paid) or off; dashboard only
#   ./deploy.sh greeting-clips on|off  record each employee's greeting with Bulbul when it goes
#                        live (paid) or not; dashboard only
#   ./deploy.sh daily-limit <n>  AI actions (assistant requests and greetings, paid) one workspace
#                        may make a day once it has topped up its credits (50 if never set)
#   ./deploy.sh daily-limit-unpaid <n>  the same, before its first top-up (15 if never set)
#   ./deploy.sh setup-calls  once, after the push that brings Phase 2: recordings readable by the
#                        dashboard, and the CALLS_TO_PG / ROUTING switches (off) in agent-db.env
#   ./deploy.sh import-employee <id>  once: the employee in the server's /opt/trana/data/employees/<id>/
#                        into Postgres as a workspace owned by a Google address, on its number (both
#                        asked here, never on a command line or in a file)
#   ./deploy.sh assign-number  puts a phone number on a workspace's live dashboard employee: asks
#                        here for the owner's address, lists their employees, asks which one and
#                        the number; refuses if the number is attached elsewhere. Calls reach it
#                        once routing is on. Changes the database only; restarts nothing
#   ./deploy.sh add-credits  a manual top-up: asks for the owner's address, lists their workspaces and
#                        balances, asks which, the amount in rupees and a note; writes a 'topup' row and
#                        an Activity line, then takes any number rent that was due. Restarts nothing
#   ./deploy.sh credits on|off  charge calls to credits, play the busy line when a workspace has none,
#                        take number rent daily (CREDITS=1; needs calls-to-pg and routing on);
#                        restarts the agent when quiet
#   ./deploy.sh vobiz-key  the Vobiz master account's Auth ID (MA_…) and Auth Token, for the numbers
#                        page's live inventory: asks here (both hidden), sets only those two lines of
#                        the server's /opt/callvilo/dashboard.env, restarts the dashboard only
#   ./deploy.sh cartesia-admin-key  a Cartesia admin key (sk_car_admin_…), so the wallet check reads our
#                        credits from Cartesia: asks here (hidden), sets only that line of the server's
#                        /opt/callvilo/dashboard.env, restarts the dashboard only, then reads it once
#   ./deploy.sh whatsapp-app  our Meta app for WhatsApp: its App ID, App secret (hidden) and Embedded Signup
#                        configuration ID, and a webhook verify word (made here once); sets only those lines of
#                        /opt/callvilo/dashboard.env, restarts the dashboard only, and prints what to paste in
#                        Meta's App Dashboard (the webhook URL and the verify word)
#   ./deploy.sh razorpay-keys [laptop]  online payment for credits (dashboard/payments.py): asks here for the
#                        Razorpay key id, key secret (hidden) and makes a webhook secret; checks the keys with
#                        Razorpay (free, read-only) before saving. Live keys go in the server's
#                        /opt/callvilo/dashboard.env (dashboard restarted only); with "laptop", test keys go in
#                        this machine's dev/.env, which dev/run_dashboard.sh reads. Prints the webhook to set up
#   ./deploy.sh whatsapp live|off  WhatsApp AI chat (dashboard/whatsapp*.py): live talks to Meta's Cloud API and
#                        answers customers with Sarvam's model (paid per reply); needs whatsapp-app and sarvam-key
#   ./deploy.sh whatsapp-connect  connects a WhatsApp number to a workspace by hand (Meta's test number, or one
#                        we set up): asks for the owner's address, which employee answers, the number's two ids
#                        and its access token (hidden); checks the token with Meta (free, nothing sent)
#   ./deploy.sh vobiz-app  the Vobiz Application ID bought numbers will be put on: asks here, sets only
#                        VOBIZ_APP_ID in /opt/callvilo/dashboard.env, restarts the dashboard only
#   ./deploy.sh vobiz-inventory live|mock  the Vobiz reader: numbers for sale, our numbers and our wallet
#                        from Vobiz itself (GET only) or sample ones; dashboard only
#   ./deploy.sh vobiz-api live|mock  the Vobiz writer: live buys numbers from our Vobiz wallet, attaches
#                        and releases them (needs vobiz-inventory live and vobiz-app); dashboard only
#   ./deploy.sh wallets floor|warn|urgent|topup|stale|renewal <n>  the provider wallet check
#                        (dashboard/wallets.py): floor ₹50 (urgent under it; a number purchase must leave
#                        it plus the renewals due), warn under 7 days left, urgent under 3, top-ups aimed
#                        at 30 days, a hand-entered balance stale after 30 days, Vobiz renewals due within
#                        5 days must be covered. Sets WALLET_* in dashboard.env; dashboard only
#   ./deploy.sh provider-balance sarvam <rupees> | cartesia <credits> <YYYY-MM-DD>  what our Sarvam
#                        wallet holds, or our Cartesia credits and the plan's renewal date, as seen on
#                        their own dashboards now (neither has a balance API); restarts nothing
#   ./deploy.sh numbers on|off  owners and managers see the Get a number page (/numbers) and can buy a
#                        number with credits once buying is on; dashboard only
#   ./deploy.sh hire-v2 on|off  hiring starts with "describe your business": the employee is drafted
#                        and every fact checked against the owner's words and website; dashboard only
#   ./deploy.sh test-calls on|off  "Try it" on the review page and an employee's Overview: owners and
#                        managers talk to the employee's draft from the browser, through the agent
#                        (paid by us: 3 minutes a call, 10 a day per workspace); dashboard only
#   ./deploy.sh email-setup  the dashboard's email sender: asks here for the provider's SMTP host, port,
#                        login and password (hidden), the From address and ALERT_EMAIL (who gets our alerts
#                        and the daily summary); sets only those lines and EMAIL_SENDER=smtp in
#                        /opt/callvilo/dashboard.env, restarts the dashboard only. Sends nothing by itself
#   ./deploy.sh email-test  one test email to ALERT_EMAIL, through the dashboard's sender
#   ./deploy.sh legal    who runs Callvilo, as /privacy and /terms name it: asks here for the registered
#                        name, address, contact email, grievance officer and the courts' city (Enter keeps
#                        the value there now; "-" clears it); sets only those LEGAL_* lines, restarts the
#                        dashboard only
#   ./deploy.sh email off  EMAIL_SENDER=disabled: nothing is emailed (alerts stay in the journal)
#   ./deploy.sh numbers-admin [list|requests|recheck|refund|release]  every number and its workspace, the
#                        Vobiz wallet, orders that need us; the open requests for a number; recheck/refund
#                        an order, release a number (asks)
#   ./deploy.sh number-requests on|off  an employee with no number gets "Ask us to connect a number":
#                        kept, and a "numbers alert:" in the dashboard's journal; dashboard only
#   ./deploy.sh calls-out on|off  the Calls out page: AI callbacks for callers who asked for one, their
#                        hours, the do-not-call list; dashboard only
#   ./deploy.sh campaigns on|off  the Campaigns tab of Calls out: lists of contacts to call, uploaded
#                        and checked, and their scripts; dashboard only
#   ./deploy.sh campaign-tests on|off  for one workspace (asks the owner's email): the "Make test calls" button
#                        on its campaigns' pages, real calls to the first 5 on a list, paid by us, not charged
#   ./deploy.sh campaign-tests call  the same calls now, from here, at any hour (asks the campaign's page
#                        address, then asks first): only for testers who agreed to be called now
#   ./deploy.sh pipeline on|off  for one workspace (asks the owner's email): its Pipeline section (Train the AI:
#                        the owner's own instructions and the batches the AI offers); dashboard only
#   ./deploy.sh campaign-calls on|off  a campaign can be started, and its calls queued for the dialer
#                        (Phase 10c-e; needs campaigns on; asks first). With outbound live they go to
#                        real people; dashboard only
#   ./deploy.sh outbound-url  sets the dashboard's OUTBOUND_ANSWER_URL from the agent's own .env
#                        (https://callvilo.tech/vobiz/answer/<VOBIZ_STREAM_SECRET>), on the server: the
#                        secret never passes through here. Restarts the dashboard
#   ./deploy.sh outbound live|off  the dialer (Phase 9c): live places the queued callbacks through Vobiz,
#                        to real people (asks first; needs outbound-url, the Vobiz keys and credits on);
#                        off leaves them waiting. Dashboard only
#   ./deploy.sh auto-release off|alert|live  a customer's unpaid number (dashboard/auto_release.py): alert is a dry run
#                             (countdown, emails, "would release" alerts, nothing sent to Vobiz); live releases it 6 h
#                             before Vobiz renews it (cancelled if paid within 24 h). Needs CREDITS=1; live needs VOBIZ_API=live
#   ./deploy.sh outbound-test  ONE real test callback, to a number you type (your own phone), from one of
#                        our numbers: asks first; needs outbound-url and the Vobiz keys, not OUTBOUND or
#                        credits. Follows the call and says how it ended (dashboard/outbound_test.py)
#   ./deploy.sh finance [report|wallets|backfill|losses [days]]  admin only: what calls earned and cost
#                        us (call_finance). report (the default): our provider wallets and number
#                        renewals (Vobiz read, GET only), then revenue, cost by provider, margin for
#                        today, 7 and 30 days, losses, profit per workspace; wallets: only the first part;
#                        backfill works out the rows of calls from before it; losses lists calls that
#                        lost money, and why; restarts nothing
#   ./deploy.sh vobiz-numbers [digits]  the numbers for sale, as the dashboard sees them, in this
#                        terminal (mock or live, whichever is set); read-only
#   ./deploy.sh calls-to-pg on|off  write each call to Postgres for the dashboard (and the summary,
#                        outcome and 90-day retention that go with it); restarts the agent when quiet
#   ./deploy.sh routing on|off  pick who answers by the dialled number, EMPLOYEE as the fallback;
#                        restarts the agent when quiet
#   ./deploy.sh keyterms on|off  send each employee's "Areas you serve" to Sarvam as keyterms, so
#                        callers' areas are heard as spelled (STT_KEYTERMS); restarts the agent when quiet
#   ./deploy.sh noisy-line on|off  barge-in learns the line's background, and a "hello?" over a
#                        reply not yet heard lets it play (NOISY_LINE; on unless off); restarts the agent when quiet
#   ./deploy.sh booking on|off  offer callers only the times free on the owner's Google Calendar
#                        (BOOKING=1; needs routing on and the calendar connected in Settings); restarts
#                        the agent when quiet
#   ./deploy.sh facts-whole on|off  give the model all of an employee's facts while they are under
#                        16,000 characters, whatever the caller's language (FACTS_WHOLE; on unless off)
#   ./deploy.sh repeat-guard on|off  never say the caller something they have heard word for word
#                        (REPEAT_ANSWERS; on unless off)
#   ./deploy.sh stt-finals on|off  leave out a keyterm Sarvam added, and keep a final over a partial
#                        only a word longer (STT_FINALS; on unless off)
#   ./deploy.sh caller-memory on|off  tell the model what a returning caller said before (CALLER_MEMORY;
#                        on unless off; needs routing on)
#   ./deploy.sh checklist on|off  tell the model each turn which details are known and still needed,
#                        worked out in the background (GOAL_CHECKLIST; on unless off; about Rs 0.50 a call)
#   ./deploy.sh runtime-report on|off  the agent tells the dashboard what it runs, once a minute, off the call
#                        path (RUNTIME_REPORT; off unless on; needs AGENT_DATABASE_URL). Shown on the employee
#                        page's Runtime tab. Restarts the agent when quiet.
#   ./deploy.sh runtime-tab on|off  the employee page's Runtime tab (RUNTIME_TAB; dashboard only, restarted alone)
#   ./deploy.sh tools-tab on|off  the Inventory view of the Tools & Actions tab (TOOLS_TAB; dashboard only, restarted alone)
#   ./deploy.sh action-tracking on|off  the agent records what each call's actions did, after the call's record has
#                        committed (ACTION_TRACKING; off unless on; needs CALLS_TO_PG). Nothing else changes; off
#                        collects and writes nothing. Restarts the agent when quiet.
#   ./deploy.sh task-observe on|off  the dashboard's and the agent's background loops note each pass they finish, so it is known whether
#                        each is alive and whether its passes succeed (TASK_OBSERVE in both env files; off unless on; it only
#                        watches). Restarts the dashboard at once and the agent when quiet.
#   ./deploy.sh task-runs on|off|status  record the attempts the dashboard's background workers finish (a call placed, an email sent, an
#                        event added) for the business they were for, kept 90 days (TASK_RUNS in dashboard.env; off unless on; it only
#                        records). on|off restart the dashboard alone; status is read-only: the flag and the last day's attempts.
#   ./deploy.sh workers  what they have noted: each loop's state (running, failing, stale, stopped), how long ago it last finished a
#                        pass and last finished one without an error, and how many failed in a row (the last reporter's). Read-only; run on the server's database.
#   ./deploy.sh search-validation on|off  refuse a web search request that is not what its schema says (SEARCH_VALIDATION;
#                        on unless off: a temporary way back to the old reading). Restarts the agent when quiet.
#                        These five restart the agent when quiet.
#   ./deploy.sh silence <ms>|default  how long a caller must be quiet before their turn ends
#                        (STT_SILENCE_MS, 300-1500; default 700); restarts the agent when quiet
#   ./deploy.sh max-call <minutes>|default|off  the longest a call may run (MAX_CALL_MINUTES, 1-120;
#                        default 10): a minute before, replies wrap up politely and the call ends;
#                        restarts the agent when quiet
#   ./deploy.sh latency [since]  how long callers waited for replies, stage by stage, from the
#                        agent's log (default the last 7 days; e.g. "2026-12-09 14:00" or -2h);
#                        read-only, prints no transcripts
#   ./deploy.sh call-costs [write]  what each call in the ops history cost (voice_agent/call_cost.py,
#                        rates in voice_agent/assets/rates.json), calls from before costing estimated
#                        from the agent's log; read-only, unless "write" stores those estimates so
#                        /ops shows them. Prints no numbers or transcripts
#   ./deploy.sh env      after changing .env: copy it, restart the agent
#   ./deploy.sh status   services, certificates, and the public health checks
#   ./deploy.sh logs     follow the call log
#   ./deploy.sh url      the URL for Exotel's Voicebot applet
#   ./deploy.sh files    exactly the files push would copy (no network)
#   ./deploy.sh preview  what push would change on the server, and what it would restart: a dry
#                        run, nothing is changed
#
#   push copies only the files git tracks here, plus EXTRA_FILES: never this machine's call
#   history, logs, recordings, venv or .env, nor any file git does not track.
#
#   push restarts a service only when its own files changed (owners() says which files are
#   whose): a dashboard-only change never restarts the agent or drops a call. It compares a
#   hash of each service's files with the one recorded on the server at its last restart.
#
#   push and env wait until no call is live before restarting the agent or reloading Caddy
#   (at most 15 min); the dashboard restarts at once. Add --force (./deploy.sh push --force) to
#   restart at once, dropping any call in progress.
#
# SSH goes through the "trana-vps" entry in ~/.ssh/config (key ~/.ssh/trana_vps).
# .env travels over SSH only, is never part of the code copy, and on the server is
# readable by root and the service user alone.
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")" && pwd)"
HOST=trana-vps
IP=200.97.176.183
DOMAIN=callvilo.tech    # production address; the IP stays reachable for debugging
APP_DOMAIN="app.$DOMAIN"  # the customer dashboard
APP=/opt/trana/app
DEPLOYED=/opt/trana/deployed  # on the server: <service>.sha256, the files each one last restarted with
# The tests that need no network, microphone or API key (server_setup.sh runs the same set).
OFFLINE_TESTS=(test_exit_intent test_language test_resample test_sanitize test_conversation
               test_silence test_tts_sarvam test_ops_store test_facts test_employee
               test_mulaw test_vobiz test_style test_clock test_location test_search
               test_no_trana_homes test_playback test_groq_429 test_barge_in test_barge_in_stuck
               test_prompt_cache test_templates test_retrieval test_ingest test_details
               test_reply_end test_llm_provider test_call_cost test_latency test_questions test_failures
               test_cartesia_voice test_no_credit_call test_booking test_caller_memory test_general_job
               test_max_call test_spoken_times test_closed_call test_industry_templates test_loopback_no_paid)
# Run here only, before copying: they need this git checkout, which the server does not have.
# The dashboard's need the laptop's Postgres (docker compose -f dev/compose.yaml up -d --wait).
LOCAL_TESTS=(test_deploy_files test_dashboard_db test_dashboard_auth test_dashboard_google test_dashboard_leads test_dashboard_hire
             test_dashboard_performance
             test_employee_import test_call_records test_routing test_two_calls test_assign_number test_credits
             test_dashboard_calendar test_numbers test_number_buy test_finance test_wallets
             test_grounding test_hire_v2 test_hire_doc test_employee_page test_test_calls test_number_requests test_rent_notices test_legal_pages test_calls_out test_outbound test_reminders
             test_campaigns test_campaign_scripts test_campaign_calls test_campaign_results test_campaign_contact test_privacy_exports test_whatsapp test_supabase test_recording_store
             test_payments test_auto_release test_pipeline test_pipeline_people test_pipeline_whatsapp test_pipeline_calls test_pipeline_sheet test_pipeline_pilot test_pipeline_ui test_pipeline_upload test_pipeline_live test_pipeline_outcomes test_pipeline_wa_auto test_pipeline_bookings test_pipeline_team_updates test_pipeline_reports test_pipeline_journey test_instructions test_knowledge test_actions test_business test_ai_employee_2 test_runtime_report test_runtime_tab test_runtime_security test_capabilities test_tools_tab test_action_runs_db test_action_tracking_agent test_search_validation test_writer_tracking_guard test_task_observe test_task_observe_agent test_worker_state_db test_worker_state_instances test_task_runs_db test_task_runs_recorder test_task_runs_dialer test_task_runs_email test_task_runs_calendar test_task_runs_calendar_connect test_task_history test_task_view test_call_deletion test_call_deletion_external test_testdb_concurrency test_dialer_safety test_dialer_lock_release test_automation_centre_s1 test_automation_admits test_queue_starvation test_dialer_claim test_migration_rollback_cycle test_public_function_hardening)
DRAIN_MAX_S=900   # how long push and env wait for live calls to end

# What push copies: the files git tracks in this directory, as they are on disk (the files
# the offline tests just ran on), plus EXTRA_FILES. Never a file git does not track.
# Untracked files push must copy anyway, as paths relative to this directory. None today:
# data/facts.json is tracked, and push installs it as the server's fact store only when the
# server has none (/opt/trana/data/facts.json, which dashboard edits go to).
EXTRA_FILES=()
# Never copied, even if git tracked them by mistake, and never deleted on the server, where
# the agent keeps its own (its call history is /opt/trana/data/calls.db, outside the code).
# A name ending in / is a directory and a name without / matches at any depth; a path with
# a / in it is from the top of this directory.
NEVER_COPY=('.env' '.env.*' 'venv/' 'recordings/' 'logs/' '__pycache__/' '*.pyc' '.vscode/' 'data/calls.db*')

FORCE=0
case "${1:-}" in
  owners|fingerprints) ;;  # take paths, for the tests
  # Take an argument of their own (on|off, a number, an employee id); each checks it itself.
  calls-to-pg|routing|keyterms|noisy-line|booking|facts-whole|repeat-guard|stt-finals|caller-memory|checklist|runtime-report|runtime-tab|tools-tab|action-tracking|search-validation|task-observe|task-runs|silence|max-call|latency|import-employee|assistant|greeting-clips|daily-limit|daily-limit-unpaid|call-costs|credits|vobiz-inventory|vobiz-api|numbers|hire-v2|test-calls|number-requests|calls-out|campaigns|campaign-calls|campaign-tests|pipeline|outbound|auto-release|vobiz-numbers|numbers-admin|email|whatsapp|razorpay-keys)
     [ -z "${3:-}" ] || { echo "unexpected ${3}: ./deploy.sh $1 takes one argument" >&2; exit 1; } ;;
  # Take two of their own (wallets floor 50, finance losses 7).
  wallets|finance)
     [ -z "${4:-}" ] || { echo "unexpected ${4}: ./deploy.sh $1 takes two arguments" >&2; exit 1; } ;;
  # Three (provider-balance cartesia 80000 2027-01-09).
  provider-balance)
     [ -z "${5:-}" ] || { echo "unexpected ${5}: ./deploy.sh $1 takes three arguments at most" >&2; exit 1; } ;;
  *) if [ "${2:-}" = "--force" ]; then
       FORCE=1
     elif [ -n "${2:-}" ]; then
       echo "unknown option ${2}; the only one is --force" >&2; exit 1
     fi ;;
esac

never_copy() {
  local path="$1" pattern
  for pattern in "${NEVER_COPY[@]}"; do
    case "$pattern" in
      */) [[ "/$path" == *"/$pattern"* ]] && return 0 ;;   # a directory, at any depth
      */*) [[ "$path" == $pattern ]] && return 0 ;;        # a path from the top
      *) [[ "${path##*/}" == $pattern ]] && return 0 ;;    # a file name, at any depth
    esac
  done
  return 1
}

code_files() {
  # The files push copies, one per line, relative to $PROJECT: tracked ones that are on disk
  # (a file deleted but not yet committed is not), and EXTRA_FILES.
  local path
  { git -C "$PROJECT" ls-files -z --cached -- .; printf '%s\0' ${EXTRA_FILES[@]+"${EXTRA_FILES[@]}"}; } |
    while IFS= read -r -d '' path; do
      if [ -n "$path" ] && [ -f "$PROJECT/$path" ] && ! never_copy "$path"; then printf '%s\n' "$path"; fi
    done | LC_ALL=C sort -u
}

untracked_files() {
  # Files here that git neither tracks nor ignores: the tests ran with them, the server would
  # not get them.
  git -C "$PROJECT" ls-files --others --exclude-standard -- .
}

refuse_untracked() {
  local untracked
  untracked="$(untracked_files)" || return 1
  [ -z "$untracked" ] && return 0
  echo "  files git does not track, which push would not copy (git add them, or move them out):" >&2
  sed 's/^/    /' <<< "$untracked" >&2
  return 1
}

stage_code() {
  # A copy of exactly what push sends, in a new temporary directory (its path is printed).
  # mktemp makes it 700, and rsync gives the server's code directory the mode of the copy's
  # top: on 7 Dec 2026 that made /opt/trana/app 700, the agent (user trana) could not enter
  # it and was down for 80 s. So the copy is 755, and server_rsync sets 755 on directories.
  local stage
  stage="$(mktemp -d)" && chmod 755 "$stage" || return 1
  if ! code_files | rsync -a --files-from=- "$PROJECT/" "$stage/"; then rm -rf "$stage"; return 1; fi
  printf '%s\n' "$stage"
}

write_build() {
  # The revision a push is made from, as a BUILD file in the staged copy $1, for the agent's runtime report
  # (voice_agent/runtime_report.py build_id): the short git hash, "-dirty" if tracked files differ from it.
  # Only a push writes it (stage_code and `files` list exactly the tracked files). It is not in either service's
  # fingerprint (owners), so a new revision alone restarts nothing; the agent reads it when it starts.
  local stage="$1"
  { git -C "$PROJECT" rev-parse --short=10 HEAD 2>/dev/null || echo unknown; } | tr -d '\n' > "$stage/BUILD"
  git -C "$PROJECT" diff --quiet HEAD -- . 2>/dev/null || printf -- '-dirty' >> "$stage/BUILD"
  chmod 644 "$stage/BUILD"
}

server_rsync() {
  # Copies $1 (a staged copy) to $2 (the server's code directory), deleting what is no longer
  # in it, except the NEVER_COPY paths: they are excluded, so the server's own .env, venv,
  # recordings, logs and any call history in its code directory are left alone. Extra rsync
  # options follow.
  local stage="$1" target="$2" pattern; shift 2
  local protect=()
  for pattern in "${NEVER_COPY[@]}"; do
    case "$pattern" in
      */) protect+=(--exclude="$pattern") ;;    # a directory, at any depth
      */*) protect+=(--exclude="/$pattern") ;;  # a path from the top
      *) protect+=(--exclude="$pattern") ;;     # a file name, at any depth
    esac
  done
  rsync -az --delete --no-owner --no-group --chmod=D755,Fgo-w "${protect[@]}" "$@" "$stage/" "$target/"
}

owners() {
  # Which services a file of the code belongs to, so push restarts only those: agent,
  # dashboard, caddy, or none (tests, docs and tooling the running services never load).
  # Anything not named is the agent's: an unknown file restarts it rather than being missed.
  case "$1" in
    dashboard_app.py|dashboard/*|deploy/callvilo-dashboard.service) echo dashboard ;;
    voice_agent/assets/rates.json|voice_agent/assets/pricing.json) echo none ;;  # both services read them again when they change
    voice_agent/*|deploy/requirements-server.txt) echo "agent dashboard" ;;
    deploy/Caddyfile) echo caddy ;;
    test_*.py|call_fakes.py|*.md|docs/*|dev/*|deploy.sh|deploy/server_setup.sh|deploy/dashboard_setup.sh \
      |deploy/calls_setup.sh \
      |deploy/db_roles.sql|.gitignore|.env.example|requirements.txt|BUILD) echo none ;;  # BUILD: written by push, read at start-up
    site/*|deploy/install_site.sh) echo none ;;  # the landing page: static, installed by every push
    site-src/*) echo none ;;  # the landing page's source: built into site/ on the laptop
    *) echo agent ;;
  esac
}

fingerprint() {
  # One hash of service $2's files in directory $1, names and contents: it changes when any of
  # them is added, removed or edited, and only then.
  local dir="$1" service="$2" path
  (cd "$dir" && find . -type f | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r path; do
     case " $(owners "$path") " in *" $service "*) printf '%s\0' "$path" ;; esac
   done | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1)
}

server_fingerprint() {
  ssh "$HOST" "cat $DEPLOYED/$1.sha256 2>/dev/null || true"
}

record_fingerprint() {
  ssh "$HOST" "install -d -m 755 $DEPLOYED && printf '%s\n' $2 > $DEPLOYED/$1.sha256"
}

restart_plan() {
  # "<service> <new hash>" for each service whose files differ from what it last restarted with.
  local stage="$1" service new
  for service in agent dashboard; do
    new="$(fingerprint "$stage" "$service")"
    [ "$new" = "$(server_fingerprint "$service")" ] || echo "$service $new"
  done
}

dashboard_ready() {
  # Postgres and the dashboard's settings exist on the server (./deploy.sh setup-dashboard).
  ssh "$HOST" "systemctl is-active --quiet postgresql && [ -f /opt/callvilo/dashboard.env ]"
}

push_code() {
  # Called as `push_code || ...`, where set -e is off, so every step is checked here.
  local stage status=0
  refuse_untracked || return 1
  stage="$(stage_code)" || return 1
  echo "  copying $(find "$stage" -type f | wc -l) files (./deploy.sh files lists them)"
  write_build "$stage"
  ssh "$HOST" "mkdir -p $APP" && server_rsync "$stage" "$HOST:$APP" || status=$?
  rm -rf "$stage"
  return $status
}

push_env() {
  # Written to a temp file and moved into place, so the agent never sees a half-written .env.
  ssh "$HOST" "umask 077 && cat > $APP/.env.new && chown root:\$(id -g trana 2>/dev/null || echo 0) $APP/.env.new \
    && chmod 640 $APP/.env.new && mv $APP/.env.new $APP/.env" < "$PROJECT/.env"
}

run_tests() {
  # On this machine, before anything is copied: a failure stops the push with the server
  # untouched. The server's Python can be newer than this one; setup runs the set there too.
  [ -x "$PROJECT/venv/bin/python" ] || { echo "no venv/ in $PROJECT; create it first (see README)" >&2; return 1; }
  echo "offline tests ($("$PROJECT/venv/bin/python" --version 2>&1)):"
  local t out
  for t in "${OFFLINE_TESTS[@]}" "${LOCAL_TESTS[@]}"; do
    if out="$(cd "$PROJECT" && venv/bin/python "$t.py" 2>&1)"; then
      echo "  ok    $t"
    else
      echo "  FAIL  $t: nothing was copied or restarted"; printf '%s\n' "$out" | tail -20; return 1
    fi
  done
}

wait_for_quiet() {
  # Restarting the agent drops every call in progress, and so does reloading Caddy: a config
  # reload closes the websockets it proxies. So both wait until /ops/live says no call is live.
  if [ "$FORCE" = 1 ]; then echo "  --force: restarting without checking for live calls"; return 0; fi
  local waited=0 reply n
  while :; do
    reply="$(ssh "$HOST" 'curl -sf -m 3 http://127.0.0.1:8080/ops/live \
      || { curl -sf -m 3 http://127.0.0.1:8080/health >/dev/null && echo OLD || echo DOWN; }')"
    case "$reply" in
      DOWN) echo "  the agent is not answering on the server, so no call can be live"; return 0 ;;
      OLD)  echo "  the running agent is older than the live-call count, so it cannot say whether"
            echo "  anyone is on a call. Rerun with --force when the line is quiet (needed once)."
            return 1 ;;
    esac
    n="$(printf '%s' "$reply" | sed -n 's/.*"active_calls": *\([0-9][0-9]*\).*/\1/p')"
    if [ -z "$n" ]; then
      echo "  unexpected answer from /ops/live; not restarting (--force overrides)"; return 1
    fi
    if [ "$n" -eq 0 ]; then echo "  no live calls"; return 0; fi
    if [ "$waited" -ge "$DRAIN_MAX_S" ]; then
      echo "  still $n live call(s) after $((DRAIN_MAX_S / 60)) min, so nothing was restarted."
      echo "  Run the same command again later, or add --force."
      return 1
    fi
    echo "  $n live call(s); waiting for them to end before restarting ($((waited / 60)) min so far)"
    sleep 15
    waited=$((waited + 15))
  done
}

secret() { grep '^EXOTEL_STREAM_SECRET=' "$PROJECT/.env" | cut -d= -f2-; }

env_line_script() {
  # A script that sets one line, $2=<value>, of the env file $1, the value read from its stdin:
  # never on a command line (ps) or in any file but that one. Every other line stays as it was,
  # in its place; the file keeps its owner and mode and is replaced in one move, so the agent
  # never reads half of it. It prints SAME when the file already has that value, else CHANGED.
  printf 'f=%q; name=%q\n' "$1" "$2"
  cat <<'EOF'
set -e
IFS= read -r value
[ -f "$f" ] || { echo "  $f is not there; nothing changed" >&2; exit 1; }
found=0; same=0; umask 077
{ while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$name="*) [ "$line" != "$name=$value" ] || same=1
                 [ $found = 1 ] || printf '%s=%s\n' "$name" "$value"; found=1 ;;
      *) printf '%s\n' "$line" ;;
    esac
  done < "$f"
  [ $found = 1 ] || printf '%s=%s\n' "$name" "$value"; } > "$f.new"
if [ $same = 1 ]; then rm -f "$f.new"; echo SAME; exit 0; fi
chown --reference="$f" "$f.new" 2>/dev/null || true; chmod --reference="$f" "$f.new"; mv "$f.new" "$f"
echo CHANGED
EOF
}

DASHBOARD_ENV=/opt/callvilo/dashboard.env

set_dashboard_env() {
  # Sets one line, $1=<stdin>, of the server's dashboard.env (env_line_script): every other line stays.
  # Prints SAME or CHANGED.
  ssh "$HOST" "$(env_line_script "$DASHBOARD_ENV" "$1")"
}

outbound_url_script() {
  # The server-side script of ./deploy.sh outbound-url: reads the agent's VOBIZ_STREAM_SECRET from its
  # .env and sets OUTBOUND_ANSWER_URL=https://callvilo.tech/vobiz/answer/<secret> in dashboard.env
  # through env_line_script, the value on its stdin. Prints SAME or CHANGED.
  printf 'app_env=%q\nline_script=%q\n' "$APP/.env" "$(env_line_script "$DASHBOARD_ENV" OUTBOUND_ANSWER_URL)"
  cat <<'EOF'
s="$(sed -n 's/^VOBIZ_STREAM_SECRET=//p' "$app_env" | head -1 | tr -d "\"'")"
[ -n "$s" ] || { echo "  the agent has no VOBIZ_STREAM_SECRET; nothing changed" >&2; exit 1; }
printf 'https://callvilo.tech/vobiz/answer/%s\n' "$s" | bash -c "$line_script"
EOF
}

set_laptop_env() {
  # Sets one line, $1=<stdin>, of this machine's dev/.env (env_line_script, as on the server): every other
  # line stays. Prints SAME or CHANGED.
  bash -c "$(env_line_script "$PROJECT/dev/.env" "$1")"
}

restart_dashboard() {
  # Restarts the dashboard only (never a call), then shows its numbers line.
  ssh "$HOST" "systemctl restart callvilo-dashboard; sleep 3; \
    journalctl -u callvilo-dashboard --since '-10s' -o cat | grep -E 'numbers: |ConfigError|Error' | tail -2"
}

case "${1:-status}" in
  setup)
    push_code || { echo "  Nothing was copied." >&2; exit 1; }
    push_env
    ssh "$HOST" "bash $APP/deploy/server_setup.sh"
    echo; "$0" status
    ;;
  push)
    refuse_untracked || { echo "  Nothing was copied or restarted." >&2; exit 1; }
    run_tests
    stage="$(stage_code)" || { echo "  Nothing was copied or restarted." >&2; exit 1; }
    plan="$(restart_plan "$stage")"
    echo "  copying $(find "$stage" -type f | wc -l) files (./deploy.sh files lists them)"
    write_build "$stage"
    if ! { ssh "$HOST" "mkdir -p $APP" && server_rsync "$stage" "$HOST:$APP"; }; then
      rm -rf "$stage"; echo "  The copy failed; nothing was restarted." >&2; exit 1
    fi
    rm -rf "$stage"
    # Everything that cannot drop a call: packages, the data directory, the unit files, and a
    # check of the new Caddyfile before it replaces the live one.
    ssh "$HOST" "cd $APP && venv/bin/pip install -q -r deploy/requirements-server.txt \
      && install -d -o trana -g trana -m 750 /opt/trana/data \
      && { [ -f /opt/trana/data/facts.json ] || install -o trana -g trana -m 640 data/facts.json /opt/trana/data/facts.json; } \
      && install -m 644 deploy/trana-agent.service /etc/systemd/system/trana-agent.service \
      && install -m 644 deploy/callvilo-dashboard.service /etc/systemd/system/callvilo-dashboard.service \
      && systemctl daemon-reload \
      && bash deploy/install_site.sh \
      && { caddy validate --config deploy/Caddyfile >/dev/null 2>&1 \
           || { echo '  deploy/Caddyfile is invalid; nothing was reloaded or restarted' >&2; exit 1; }; } \
      && chown -R caddy:caddy /var/log/caddy"
    caddy_changed=0
    ssh "$HOST" "cmp -s $APP/deploy/Caddyfile /etc/caddy/Caddyfile" || caddy_changed=1
    restart_agent="$(sed -n 's/^agent //p' <<< "$plan")"
    restart_dashboard="$(sed -n 's/^dashboard //p' <<< "$plan")"
    echo "  restart: agent ${restart_agent:+yes (its files changed)}${restart_agent:-no (unchanged)}," \
         "dashboard ${restart_dashboard:+yes}${restart_dashboard:-no (unchanged)}," \
         "Caddy reload $([ "$caddy_changed" = 1 ] && echo yes || echo no)"

    # The dashboard: migrate first (a migration only adds, so the running agent is unaffected),
    # then restart it if its files changed. It holds no call, so it does not wait. lock_timeout 5 s (1 Jan 2027): a migration that cannot get its
    # lock in 5 s stops with 55P03 and nothing half-applied (each migration is its own transaction), instead of waiting and queueing every query behind it.
    if dashboard_ready; then
      ssh "$HOST" "cd $APP && sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c lock_timeout=5s' MIGRATE_DATABASE_URL=postgresql:///callvilo \
        venv/bin/python -m dashboard.migrate" || { echo "  Migration failed: nothing was restarted." >&2; exit 1; }
      if [ -n "$restart_dashboard" ]; then
        ssh "$HOST" "systemctl restart callvilo-dashboard" && record_fingerprint dashboard "$restart_dashboard"
      fi
    else
      echo "  the dashboard is not set up on the server yet: run ./deploy.sh setup-dashboard"
    fi

    # The agent and Caddy: only when they changed, and only once no call is live.
    if [ -n "$restart_agent" ] || [ "$caddy_changed" = 1 ]; then
      if ! wait_for_quiet; then
        echo "  The new code is copied but the agent and Caddy are not restarted yet."; exit 1
      fi
      if [ "$caddy_changed" = 1 ]; then
        ssh "$HOST" "install -m 644 $APP/deploy/Caddyfile /etc/caddy/Caddyfile && systemctl reload caddy"
      fi
      if [ -n "$restart_agent" ]; then
        ssh "$HOST" "systemctl restart trana-agent && sleep 2" && record_fingerprint agent "$restart_agent"
      fi
    fi
    "$0" status
    ;;
  setup-dashboard)
    ssh "$HOST" "[ -f $APP/deploy/dashboard_setup.sh ]" \
      || { echo "  push the code first (./deploy.sh push); setup-dashboard runs the copy on the server" >&2; exit 1; }
    ssh "$HOST" "bash $APP/deploy/dashboard_setup.sh"
    stage="$(stage_code)" && record_fingerprint dashboard "$(fingerprint "$stage" dashboard)"; rm -rf "$stage"
    echo; "$0" status
    ;;
  google-signin)
    # Never on a command line (printf is a shell builtin), never echoed, never in a file here.
    ssh "$HOST" "[ -f /opt/callvilo/dashboard.env ]" \
      || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Google client ID: " google_id
    read -r -s -p "  Google client secret (hidden): " google_secret; echo
    [[ "$google_id" =~ ^[0-9]+-[0-9a-z]+\.apps\.googleusercontent\.com$ ]] \
      || { echo "  that is not a Google OAuth client ID (…apps.googleusercontent.com); nothing changed" >&2; exit 1; }
    [[ "$google_secret" =~ ^[A-Za-z0-9_-]{20,100}$ ]] \
      || { echo "  that does not look like a client secret; nothing changed" >&2; exit 1; }
    printf 'GOOGLE_CLIENT_ID=%s\nGOOGLE_CLIENT_SECRET=%s\n' "$google_id" "$google_secret" | ssh "$HOST" '
      set -e; f=/opt/callvilo/dashboard.env; umask 077
      { grep -v "^GOOGLE_CLIENT_" "$f" || true; cat; } > "$f.new"
      chown root:callvilo "$f.new"; chmod 640 "$f.new"; mv "$f.new" "$f"
      systemctl restart callvilo-dashboard'
    unset google_secret
    echo "  saved in /opt/callvilo/dashboard.env; the dashboard restarted (the agent did not)"
    "$0" status
    ;;
  otp-allowlist)
    ssh "$HOST" "[ -f /opt/callvilo/dashboard.env ]" \
      || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Mobile numbers that may get a sign-in code (comma-separated): " numbers
    allowlist=""
    IFS=',' read -r -a entries <<< "$numbers"
    for entry in "${entries[@]}"; do
      digits="$(tr -cd '0-9' <<< "$entry")"
      [[ "$digits" =~ ^(91|0)?([6-9][0-9]{9})$ ]] \
        || { echo "  not an Indian mobile number: $entry; nothing changed" >&2; exit 1; }
      allowlist="${allowlist:+$allowlist,}+91${BASH_REMATCH[2]}"
    done
    [ -n "$allowlist" ] || { echo "  no numbers given; nothing changed" >&2; exit 1; }
    printf 'OTP_SENDER=allowlist\nOTP_ALLOWLIST=%s\n' "$allowlist" | ssh "$HOST" '
      set -e; f=/opt/callvilo/dashboard.env; umask 077
      { grep -v -e "^OTP_SENDER=" -e "^OTP_ALLOWLIST=" "$f" || true; cat; } > "$f.new"
      chown root:callvilo "$f.new"; chmod 640 "$f.new"; mv "$f.new" "$f"
      systemctl restart callvilo-dashboard'
    echo "  codes go to $allowlist only, in the dashboard's journal (./deploy.sh codes); the agent did not restart"
    "$0" status
    ;;
  sarvam-key)
    # Never on a command line (printf is a shell builtin), never echoed, never in a file here.
    ssh "$HOST" "[ -f /opt/callvilo/dashboard.env ]" \
      || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -s -p "  The dashboard's Sarvam API key (hidden): " sarvam_key; echo
    [[ "$sarvam_key" =~ ^[A-Za-z0-9_.-]{16,200}$ ]] \
      || { echo "  that does not look like a Sarvam API key; nothing changed" >&2; exit 1; }
    printf 'SARVAM_API_KEY=%s\n' "$sarvam_key" | ssh "$HOST" '
      set -e; f=/opt/callvilo/dashboard.env; umask 077
      { grep -v "^SARVAM_API_KEY=" "$f" || true; cat; } > "$f.new"
      chown root:callvilo "$f.new"; chmod 640 "$f.new"; mv "$f.new" "$f"
      systemctl restart callvilo-dashboard'
    unset sarvam_key
    echo "  saved in /opt/callvilo/dashboard.env; the dashboard restarted (the agent did not)"
    ;;
  agent-sarvam-key)
    # 9 Dec 2026: the agent's key ran out of credit and every call failed (voice_agent/failures.py).
    # Only the SARVAM_API_KEY line changes; ./deploy.sh env would copy this machine's whole .env.
    ssh "$HOST" "[ -f $APP/.env ]" || { echo "  the server has no $APP/.env; nothing changed" >&2; exit 1; }
    read -r -s -p "  The phone agent's new Sarvam API key (hidden): " sarvam_key; echo
    [[ "$sarvam_key" =~ ^[A-Za-z0-9_.-]{16,200}$ ]] \
      || { echo "  that does not look like a Sarvam API key; nothing changed" >&2; exit 1; }
    result="$(printf '%s\n' "$sarvam_key" | ssh "$HOST" "$(env_line_script "$APP/.env" SARVAM_API_KEY)")" \
      || { echo "  could not change the server's .env; nothing changed" >&2; exit 1; }
    if [ "$result" = SAME ]; then
      echo "  the server's .env already has this key, so it is unchanged. If it is the key that ran"
      echo "  out of credit, make a new one in Sarvam's dashboard and run this again."
    else
      echo "  SARVAM_API_KEY changed in the server's $APP/.env; no other line was touched"
    fi
    # This machine's .env: ./deploy.sh env copies it whole, and would bring the old key back.
    if [ -f "$PROJECT/.env" ]; then
      read -r -p "  Put the same key in this machine's .env too? [Y/n] " also
      if [[ ! "$also" =~ ^[Nn] ]]; then
        if here="$(printf '%s\n' "$sarvam_key" | bash -c "$(env_line_script "$PROJECT/.env" SARVAM_API_KEY)")"; then
          echo "  this machine's .env: $([ "$here" = SAME ] && echo "already had it" || echo "changed")"
        else
          echo "  could not change this machine's .env: change its SARVAM_API_KEY line by hand" >&2
        fi
      else
        echo "  this machine's .env keeps the old key: don't run ./deploy.sh env until it has the new one"
      fi
    fi
    unset sarvam_key
    if ! wait_for_quiet; then
      echo "  Not restarted yet, so the agent still uses the old key: run the same command again"
      echo "  (it will say the key is already there) when the line is quiet, or add --force."
      exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 4 && journalctl -u trana-agent --since '-15s' -o cat \
      | grep -E 'employee:|LLM:|postgres:|call-back clip|ERROR' | tail -6"
    echo "  the agent restarted with the new key (the dashboard did not: its own key is ./deploy.sh sarvam-key)"
    "$0" status
    ;;
  cartesia-key)
    # 9 Dec 2026: the Cartesia voice Divya (voice_agent/tts.py CARTESIA_VOICES). The agent speaks
    # with the key in its .env; the dashboard records greetings with the one in dashboard.env.
    ssh "$HOST" "[ -f $APP/.env ]" || { echo "  the server has no $APP/.env; nothing changed" >&2; exit 1; }
    read -r -s -p "  The Cartesia API key (hidden): " cartesia_key; echo
    [[ "$cartesia_key" =~ ^[A-Za-z0-9_.-]{16,200}$ ]] \
      || { echo "  that does not look like a Cartesia API key; nothing changed" >&2; exit 1; }
    result="$(printf '%s\n' "$cartesia_key" | ssh "$HOST" "$(env_line_script "$APP/.env" CARTESIA_API_KEY)")" \
      || { echo "  could not change the server's .env; nothing changed" >&2; exit 1; }
    echo "  the agent's $APP/.env: CARTESIA_API_KEY $([ "$result" = SAME ] && echo "already had this key" || echo "changed"); no other line was touched"
    if ssh "$HOST" "[ -f /opt/callvilo/dashboard.env ]"; then
      dash="$(printf '%s\n' "$cartesia_key" | ssh "$HOST" "$(env_line_script /opt/callvilo/dashboard.env CARTESIA_API_KEY)")" \
        || { echo "  could not change /opt/callvilo/dashboard.env (the agent's .env has the key)" >&2; exit 1; }
      if [ "$dash" = SAME ]; then
        echo "  /opt/callvilo/dashboard.env already had this key"
      else
        ssh "$HOST" "systemctl restart callvilo-dashboard"
        echo "  /opt/callvilo/dashboard.env: CARTESIA_API_KEY changed; the dashboard restarted"
      fi
    else
      echo "  no dashboard on the server (/opt/callvilo/dashboard.env): greetings in a Cartesia voice can't be recorded there"
    fi
    unset cartesia_key
    if [ "$result" = SAME ]; then
      echo "  the agent already had this key, so it was not restarted"
    elif ! wait_for_quiet; then
      echo "  Not restarted yet, so the agent still uses the old key: run the same command again"
      echo "  when the line is quiet, or add --force."
      exit 1
    else
      ssh "$HOST" "systemctl restart trana-agent && sleep 4 && journalctl -u trana-agent --since '-15s' -o cat \
        | grep -E 'employee:|LLM:|postgres:|ERROR' | tail -4"
      echo "  the agent restarted with the key"
    fi
    "$0" status
    ;;
  assistant|greeting-clips|daily-limit|daily-limit-unpaid)
    if [ "$1" = daily-limit ] || [ "$1" = daily-limit-unpaid ]; then
      [[ "${2:-}" =~ ^[0-9]{1,5}$ ]] && [ "$2" -ge 1 ] && [ "$2" -le 10000 ] \
        || { echo "  usage: ./deploy.sh $1 <1-10000>" >&2; exit 1; }
      key="$([ "$1" = daily-limit ] && echo ASSISTANT_DAILY_LIMIT || echo ASSISTANT_DAILY_LIMIT_UNPAID)"; value="$2"
    else
      case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh $1 on|off" >&2; exit 1 ;; esac
      key="$([ "$1" = assistant ] && echo ASSISTANT || echo GREETING_CLIPS)"
      value="$([ "$2" = on ] && echo sarvam || echo off)"
      if [ "$2" = on ]; then
        ssh "$HOST" "grep -q '^SARVAM_API_KEY=.' /opt/callvilo/dashboard.env" \
          || { echo "  the dashboard has no Sarvam key: run ./deploy.sh sarvam-key first" >&2; exit 1; }
      fi
    fi
    ssh "$HOST" "set -e; f=/opt/callvilo/dashboard.env; umask 077; \
      { grep -v '^$key=' \$f || true; echo '$key=$value'; } > \$f.new; \
      chown root:callvilo \$f.new; chmod 640 \$f.new; mv \$f.new \$f; \
      systemctl restart callvilo-dashboard; sleep 3; \
      journalctl -u callvilo-dashboard --since '-10s' -o cat | grep -F 'dashboard: ' | tail -1"
    echo "  $key=$value saved; the dashboard restarted (the agent did not)"
    ;;
  vobiz-key)
    # Phase 5c: the master keys, for VOBIZ_INVENTORY=live (and, in later steps, sub-accounts and
    # purchases). Typed here, hidden, sent over SSH on stdin: never on a command line (ps), in this
    # machine's .env, in shell history or in any file but the server's dashboard.env.
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -s -p "  Vobiz Auth ID (MA_..., hidden): " vobiz_id; echo
    read -r -s -p "  Vobiz Auth Token (hidden): " vobiz_token; echo
    [[ "$vobiz_id" =~ ^MA_[A-Za-z0-9]{4,64}$ ]] \
      || { echo "  that is not a Vobiz master Auth ID (MA_ and letters or digits); nothing changed" >&2; exit 1; }
    [[ "$vobiz_token" =~ ^[A-Za-z0-9_.-]{16,200}$ ]] \
      || { echo "  that does not look like a Vobiz Auth Token; nothing changed" >&2; exit 1; }
    id_result="$(printf '%s\n' "$vobiz_id" | set_dashboard_env VOBIZ_AUTH_ID)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    token_result="$(printf '%s\n' "$vobiz_token" | set_dashboard_env VOBIZ_AUTH_TOKEN)" \
      || { echo "  the Auth ID was saved but the token could not be: run this again" >&2; exit 1; }
    unset vobiz_token
    echo "  $DASHBOARD_ENV: Auth ID ${vobiz_id:0:5}...${vobiz_id: -3} $([ "$id_result" = SAME ] && echo "(already there)" || echo "saved"),"\
         "token $([ "$token_result" = SAME ] && echo "(already there)" || echo "saved"); no other line was touched"
    if [ "$id_result" = SAME ] && [ "$token_result" = SAME ]; then
      echo "  nothing changed, so the dashboard was not restarted"
    else
      restart_dashboard
      echo "  the dashboard restarted (the agent did not). The keys are used only once ./deploy.sh vobiz-inventory live"
    fi
    ;;
  cartesia-admin-key)
    # The wallet check's Cartesia credits (dashboard/cartesia_api.py). Typed here, hidden, sent over SSH on
    # stdin: never on a command line (ps), in this machine's .env, in shell history or in any file but the
    # server's dashboard.env. The agent's own Cartesia key (./deploy.sh cartesia-key) is a different one.
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -s -p "  Cartesia admin API key (sk_car_admin_..., hidden; paste, then Enter): " cartesia_admin; echo
    cartesia_admin="${cartesia_admin//[$'\r\t ']/}"            # pasted spaces, tabs or a Windows line end
    cartesia_admin="${cartesia_admin#[\"\']}"; cartesia_admin="${cartesia_admin%[\"\']}"   # one pair of quotes
    if ! [[ "$cartesia_admin" =~ ^sk_car_admin_[A-Za-z0-9_.~+/=-]{8,200}$ ]]; then
      # Says why, never the key: only its length and whether it has the known start.
      if [ -z "$cartesia_admin" ]; then
        why="nothing was entered (a paste shows nothing here: paste once, then press Enter)"
      elif [[ "$cartesia_admin" == sk_car_admin_* ]]; then
        why="it starts right but has ${#cartesia_admin} characters, or a character other than letters, digits and _ - . ~ + / ="
      elif [[ "$cartesia_admin" == sk_car_* ]]; then
        why="that is a normal Cartesia API key (sk_car_...); the admin key comes from play.cartesia.ai/keys/admin"
      else
        why="it does not start with sk_car_admin_ (${#cartesia_admin} characters were entered)"
      fi
      echo "  not saved: $why; nothing changed" >&2; exit 1
    fi
    admin_result="$(printf '%s\n' "$cartesia_admin" | set_dashboard_env CARTESIA_ADMIN_API_KEY)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    unset cartesia_admin
    if [ "$admin_result" = SAME ]; then
      echo "  $DASHBOARD_ENV: the key was already there; the dashboard was not restarted"
    else
      echo "  $DASHBOARD_ENV: CARTESIA_ADMIN_API_KEY saved; no other line was touched"
      restart_dashboard
      echo "  the dashboard restarted (the agent did not)"
    fi
    echo "  reading the balance once (free, read-only):"
    ssh "$HOST" "systemd-run --quiet --pipe --wait --collect --uid=callvilo --gid=callvilo \
      -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 \
      $APP/venv/bin/python -m dashboard.cartesia_api"
    ;;
  whatsapp-app)
    # Our Meta app (dashboard/config.py, WHATSAPP): typed here, the secret hidden, sent over SSH on stdin: never
    # on a command line, in this machine's .env, in shell history or in any file but the server's dashboard.env.
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Meta App ID (developers.facebook.com > your app > App settings > Basic): " meta_app_id
    meta_app_id="${meta_app_id//[$'\r\t ']/}"
    [[ "$meta_app_id" =~ ^[0-9]{5,30}$ ]] || { echo "  an App ID is digits only; nothing changed" >&2; exit 1; }
    read -r -s -p "  App secret (same page, Show; hidden here: paste, then Enter): " meta_secret; echo
    meta_secret="${meta_secret//[$'\r\t ']/}"; meta_secret="${meta_secret#[\"\']}"; meta_secret="${meta_secret%[\"\']}"
    if ! [[ "$meta_secret" =~ ^[A-Za-z0-9]{16,100}$ ]]; then
      if [ -z "$meta_secret" ]; then why="nothing was entered (a paste shows nothing here: paste once, then press Enter)"
      else why="${#meta_secret} characters were entered, or a character other than letters and digits"; fi
      echo "  not saved: $why; nothing changed" >&2; exit 1
    fi
    read -r -p "  Embedded Signup configuration ID (Facebook Login for Business > Configurations; Enter to skip): " meta_config
    meta_config="${meta_config//[$'\r\t ']/}"
    [ -z "$meta_config" ] || [[ "$meta_config" =~ ^[0-9]{5,30}$ ]] \
      || { echo "  a configuration ID is digits only; nothing changed" >&2; exit 1; }
    # Only whether a verify word is there is read (grep -q); a new one is made only when there is none.
    if ssh "$HOST" "grep -q '^WHATSAPP_VERIFY_TOKEN=.' $DASHBOARD_ENV"; then
      read -r -p "  The webhook already has a verify word. Make a new one (Meta's webhook must then be saved again)? [y/N] " fresh
    else
      fresh=y
    fi
    verify=""
    if [[ "$fresh" =~ ^[Yy]$ ]]; then
      verify="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    fi
    for pair in "META_APP_ID=$meta_app_id" "META_APP_SECRET=$meta_secret" ${meta_config:+"META_CONFIG_ID=$meta_config"} \
                ${verify:+"WHATSAPP_VERIFY_TOKEN=$verify"}; do
      printf '%s\n' "${pair#*=}" | set_dashboard_env "${pair%%=*}" >/dev/null \
        || { echo "  could not change $DASHBOARD_ENV (${pair%%=*}); stopped" >&2; exit 1; }
    done
    unset meta_secret
    restart_dashboard
    echo "  saved in $DASHBOARD_ENV; the dashboard restarted (the agent did not)."
    echo "  In Meta's App Dashboard > WhatsApp > Configuration > Webhook:"
    echo "    Callback URL:  https://app.callvilo.tech/whatsapp/webhook"
    if [ -n "$verify" ]; then
      echo "    Verify token:  $verify"
    else
      echo "    Verify token:  the one saved before (unchanged)"
    fi
    echo "  then subscribe the fields: messages, account_update, smb_message_echoes, history, smb_app_state_sync."
    echo "  Meta checks the URL only while WHATSAPP is live or mock (./deploy.sh whatsapp live)."
    ;;
  razorpay-keys)
    # Razorpay (dashboard/payments.py, config.py). Typed here, the secrets hidden, sent on stdin: never on a
    # command line (ps), in shell history or in any file but the one they go in: the server's dashboard.env
    # (live keys), or with "laptop" this machine's dev/.env (test keys; gitignored, read by
    # dev/run_dashboard.sh). Nothing is saved unless Razorpay accepts the keys.
    where="${2:-server}"
    case "$where" in
      server) mode=live; env_file="$DASHBOARD_ENV"
              ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; } ;;
      laptop) mode=test; env_file="$PROJECT/dev/.env"
              git -C "$PROJECT" check-ignore -q dev/.env \
                || { echo "  dev/.env is not gitignored: keys would be committed; nothing changed" >&2; exit 1; }
              [ -f "$env_file" ] || (umask 077; : > "$env_file") ;;
      *) echo "usage: ./deploy.sh razorpay-keys [laptop]  (live keys on the server; test keys in this machine's dev/.env)" >&2; exit 1 ;;
    esac
    echo "  Razorpay dashboard ($([ $mode = live ] && echo "Live" || echo "Test") mode) > Account & Settings > API keys"
    read -r -p "  Key id (rzp_${mode}_...): " rzp_id
    rzp_id="${rzp_id//[$'\r\t ']/}"; rzp_id="${rzp_id#[\"\']}"; rzp_id="${rzp_id%[\"\']}"
    if ! [[ "$rzp_id" =~ ^rzp_${mode}_[A-Za-z0-9]{6,40}$ ]]; then
      if [[ "$rzp_id" =~ ^rzp_(test|live)_ ]]; then
        why="that is a ${BASH_REMATCH[1]} key; $([ $mode = live ] \
          && echo "the server takes live keys only (test payments would add real credits): use ./deploy.sh razorpay-keys laptop" \
          || echo "this machine takes test keys only (a live key takes real money): use ./deploy.sh razorpay-keys")"
      else
        why="a key id starts with rzp_${mode}_"
      fi
      echo "  not saved: $why; nothing changed" >&2; exit 1
    fi
    read -r -s -p "  Key secret (hidden: paste, then Enter): " rzp_secret; echo
    rzp_secret="${rzp_secret//[$'\r\t ']/}"; rzp_secret="${rzp_secret#[\"\']}"; rzp_secret="${rzp_secret%[\"\']}"
    if ! [[ "$rzp_secret" =~ ^[A-Za-z0-9]{16,64}$ ]]; then
      if [ -z "$rzp_secret" ]; then why="nothing was entered (a paste shows nothing here: paste once, then press Enter)"
      else why="${#rzp_secret} characters were entered, or a character other than letters and digits"; fi
      echo "  not saved: $why; nothing changed" >&2; exit 1
    fi
    # GET /v1/orders?count=1: free, changes nothing. The keys go to curl on stdin (-K -), not its command line.
    # Live keys are checked from the server (over SSH, still on stdin): a live key's IP whitelist should hold
    # only the server, and Razorpay answers "Access Denied" (400) to a call from anywhere else, e.g. this laptop.
    # Razorpay's answer is kept only to show its own error description (never the keys) when it says no.
    rzp_check="curl -sS -w '\n%{http_code}' --max-time 15 -K - 'https://api.razorpay.com/v1/orders?count=1'"
    if [ $mode = live ]; then
      rzp_out="$(printf 'user = "%s:%s"\n' "$rzp_id" "$rzp_secret" | ssh "$HOST" "$rzp_check" 2>/dev/null)" || true
    else
      rzp_out="$(printf 'user = "%s:%s"\n' "$rzp_id" "$rzp_secret" | bash -c "$rzp_check" 2>/dev/null)" || true
    fi
    code="${rzp_out##*$'\n'}"; [[ "$code" =~ ^[0-9]{3}$ ]] || code=000
    rzp_said="$(printf '%s' "${rzp_out%$'\n'*}" | python3 -c 'import json,sys
try: print(str(json.load(sys.stdin).get("error", {}).get("description", ""))[:200])
except Exception: pass' 2>/dev/null)"
    unset rzp_out
    case "$code" in
      200) echo "  Razorpay accepted the keys" ;;
      401) unset rzp_secret; echo "  Razorpay refused these keys (the secret doesn't go with that key id?)${rzp_said:+: Razorpay says \"$rzp_said\"}; nothing changed" >&2; exit 1 ;;
      *)   unset rzp_secret; echo "  couldn't check the keys with Razorpay (HTTP $code)${rzp_said:+: Razorpay says \"$rzp_said\"}; nothing changed" >&2
           [ "$rzp_said" = "Access Denied" ] && echo "  (Razorpay > API keys: the key's IP whitelist must include $([ $mode = live ] && echo "the server, 200.97.176.183" || echo "this machine's public IP"))" >&2
           exit 1 ;;
    esac
    # Only whether a webhook secret is there is read (grep -q); a new one is made only when there is none, or asked for.
    if { [ $mode = live ] && ssh "$HOST" "grep -q '^RAZORPAY_WEBHOOK_SECRET=.' $DASHBOARD_ENV"; } \
       || { [ $mode = test ] && grep -q '^RAZORPAY_WEBHOOK_SECRET=.' "$env_file"; }; then
      read -r -p "  There is a webhook secret already. Make a new one (Razorpay's webhook must then be saved again)? [y/N] " fresh
    else
      fresh=y
    fi
    hook=""
    if [[ "$fresh" =~ ^[Yy]$ ]]; then
      hook="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    fi
    for pair in "RAZORPAY_KEY_ID=$rzp_id" "RAZORPAY_KEY_SECRET=$rzp_secret" ${hook:+"RAZORPAY_WEBHOOK_SECRET=$hook"}; do
      if [ $mode = live ]; then
        printf '%s\n' "${pair#*=}" | set_dashboard_env "${pair%%=*}" >/dev/null
      else
        printf '%s\n' "${pair#*=}" | set_laptop_env "${pair%%=*}" >/dev/null
      fi || { echo "  could not change $env_file (${pair%%=*}); stopped: run this again" >&2; exit 1; }
    done
    unset rzp_secret pair
    echo "  saved in $env_file: key id ${rzp_id:0:9}...${rzp_id: -3}, key secret$([ -n "$hook" ] && echo ", webhook secret"); no other line was touched"
    if [ $mode = live ]; then
      restart_dashboard
      echo "  the dashboard restarted (the agent did not). Pay is on for every workspace with one price a minute."
      url="https://app.callvilo.tech/razorpay/webhook"
    else
      echo "  restart dev/run_dashboard.sh to use them. Pay with Razorpay's test cards and UPI ids: no real money."
      url="https://<a tunnel to 127.0.0.1:8090, e.g. ngrok or cloudflared>/razorpay/webhook"
    fi
    echo "  In Razorpay ($mode mode) > Account & Settings > Webhooks > Add new webhook:"
    echo "    Webhook URL:     $url"
    if [ -n "$hook" ]; then
      echo "    Secret:          $hook"
      echo "                     (shown only now; it is in $env_file)"
    else
      echo "    Secret:          the one saved before (unchanged)"
    fi
    echo "    Active events:   payment.captured, order.paid"
    unset hook
    ;;
  whatsapp)
    case "${2:-}" in live|off) ;; *) echo "  usage: ./deploy.sh whatsapp live|off" >&2; exit 1 ;; esac
    if [ "$2" = live ]; then
      # Only whether the lines are there is read (grep -q), never a value.
      ssh "$HOST" "grep -q '^META_APP_ID=.' $DASHBOARD_ENV && grep -q '^META_APP_SECRET=.' $DASHBOARD_ENV \
        && grep -q '^WHATSAPP_VERIFY_TOKEN=.' $DASHBOARD_ENV" \
        || { echo "  the dashboard has no Meta app yet: run ./deploy.sh whatsapp-app first; nothing changed" >&2; exit 1; }
      ssh "$HOST" "grep -q '^SARVAM_API_KEY=.' $DASHBOARD_ENV" \
        || { echo "  the dashboard has no Sarvam key for the replies: run ./deploy.sh sarvam-key first; nothing changed" >&2; exit 1; }
      echo "  Live: customers who message a connected number get replies from Sarvam's model (paid by us per reply;"
      echo "  businesses aren't charged for them yet). Each number's AI replies stay off until its owner turns them on."
      read -r -p "  Switch on? [y/N] " sure
      [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
    fi
    result="$(printf '%s\n' "$2" | set_dashboard_env WHATSAPP)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    restart_dashboard
    ssh "$HOST" "journalctl -u callvilo-dashboard --since '-10s' -o cat | grep -E 'whatsapp: ' | tail -1"
    echo "  WHATSAPP=$2 $([ "$result" = SAME ] && echo "(it already was)" || echo "saved"); the dashboard restarted (the agent did not)"
    ;;
  whatsapp-connect)
    # Typed here, the token hidden, sent over SSH on stdin: never on a command line (ps), in shell history or a file.
    dashboard_ready || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    run_admin="cd $APP && systemd-run --quiet --pipe --wait --collect --uid=postgres -p EnvironmentFile=$DASHBOARD_ENV \
      -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 $APP/venv/bin/python -m dashboard.whatsapp_admin"
    read -r -p "  Workspace owner's email: " owner_email
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    echo "  Their employees:"
    printf '%s\n' "$owner_email" | ssh "$HOST" "$run_admin list" || exit 1
    read -r -p "  Which employee answers (its name, or the start of its id): " employee
    read -r -p "  Phone number ID (App Dashboard > WhatsApp > API Setup): " wa_phone_id
    read -r -p "  WhatsApp Business Account ID (same page): " wa_waba_id
    read -r -s -p "  Access token (hidden; paste, then Enter): " wa_token; echo
    wa_token="${wa_token//[$'\r\t ']/}"; wa_token="${wa_token#[\"\']}"; wa_token="${wa_token%[\"\']}"
    [ -n "$employee" ] || { echo "  no employee given; nothing changed" >&2; exit 1; }
    [[ "$wa_phone_id" =~ ^[0-9]{5,30}$ && "$wa_waba_id" =~ ^[0-9]{5,30}$ ]] \
      || { echo "  the two ids are digits only; nothing changed" >&2; exit 1; }
    printf '%s\n%s\n%s\n%s\n%s\n' "$owner_email" "$employee" "$wa_phone_id" "$wa_waba_id" "$wa_token" \
      | ssh "$HOST" "$run_admin connect"
    unset wa_token
    ;;
  vobiz-app)
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Vobiz Application ID: " app_id
    [[ "$app_id" =~ ^[A-Za-z0-9_-]{4,80}$ ]] \
      || { echo "  that does not look like a Vobiz Application ID (letters, digits, _ and -); nothing changed" >&2; exit 1; }
    result="$(printf '%s\n' "$app_id" | set_dashboard_env VOBIZ_APP_ID)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    if [ "$result" = SAME ]; then
      echo "  VOBIZ_APP_ID already had this value; nothing restarted"
    else
      restart_dashboard
      echo "  VOBIZ_APP_ID saved in $DASHBOARD_ENV; the dashboard restarted (the agent did not). Not used until purchases are built"
    fi
    ;;
  vobiz-inventory|vobiz-api|numbers|hire-v2|test-calls|number-requests|calls-out|campaigns|campaign-calls|runtime-tab|tools-tab)
    if [ "$1" = numbers ] || [ "$1" = hire-v2 ] || [ "$1" = test-calls ] || [ "$1" = number-requests ] \
       || [ "$1" = calls-out ] || [ "$1" = campaigns ] || [ "$1" = campaign-calls ] || [ "$1" = runtime-tab ] || [ "$1" = tools-tab ]; then
      case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh $1 on|off" >&2; exit 1 ;; esac
      case "$1" in numbers) key=NUMBERS ;; hire-v2) key=HIRE_V2 ;; test-calls) key=TEST_CALLS ;;
        calls-out) key=CALLS_OUT ;; campaigns) key=CAMPAIGNS ;; campaign-calls) key=CAMPAIGN_CALLS ;;
        runtime-tab) key=RUNTIME_TAB ;;
        tools-tab) key=TOOLS_TAB ;;
        *) key=NUMBER_REQUESTS ;; esac
      value="$([ "$2" = on ] && echo 1 || echo 0)"
      if [ "$1" = campaign-calls ] && [ "$2" = on ]; then
        # Only flags are read here (grep -q), never a value.
        ssh "$HOST" "grep -q '^CAMPAIGNS=1' $DASHBOARD_ENV" \
          || { echo "  campaigns are off: run ./deploy.sh campaigns on first; nothing changed" >&2; exit 1; }
        if ssh "$HOST" "grep -q '^OUTBOUND=live' $DASHBOARD_ENV"; then
          echo "  OUTBOUND is live: a started campaign's calls go to real people, from the business's number."
        else
          echo "  OUTBOUND is not live: campaigns can be started, but the dialer places none of their calls."
        fi
        read -r -p "  Owners and managers can then start campaigns (promotional ones still can't). Switch on? [y/N] " sure
        [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
      fi
    elif [ "$1" = vobiz-api ]; then
      case "${2:-}" in live|mock) ;; *) echo "  usage: ./deploy.sh vobiz-api live|mock" >&2; exit 1 ;; esac
      key=VOBIZ_API; value="$2"
      if [ "$2" = live ]; then
        ssh "$HOST" "grep -q '^VOBIZ_INVENTORY=live' $DASHBOARD_ENV && grep -q '^VOBIZ_APP_ID=.' $DASHBOARD_ENV" \
          || { echo "  needs ./deploy.sh vobiz-inventory live and ./deploy.sh vobiz-app first; nothing changed" >&2; exit 1; }
        read -r -p "  Live: numbers are then bought from our Vobiz wallet when a customer buys one. Switch on? [y/N] " sure
        [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
      fi
    else
      case "${2:-}" in live|mock) ;; *) echo "  usage: ./deploy.sh vobiz-inventory live|mock" >&2; exit 1 ;; esac
      key=VOBIZ_INVENTORY; value="$2"
      if [ "$2" = live ]; then
        ssh "$HOST" "grep -q '^VOBIZ_AUTH_ID=MA_' $DASHBOARD_ENV && grep -q '^VOBIZ_AUTH_TOKEN=.' $DASHBOARD_ENV" \
          || { echo "  the dashboard has no Vobiz keys: run ./deploy.sh vobiz-key first; nothing changed" >&2; exit 1; }
      fi
    fi
    result="$(printf '%s\n' "$value" | set_dashboard_env "$key")" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    restart_dashboard
    echo "  $key=$value $([ "$result" = SAME ] && echo "(it already was)" || echo "saved"); the dashboard restarted (the agent did not)"
    ;;
  wallets)
    # name, lowest, highest: the same as dashboard/config.py's WALLET_SETTINGS
    case "${2:-}" in
      floor) key=WALLET_FLOOR_RUPEES; lo=0; hi=1000000 ;;
      warn) key=WALLET_WARN_DAYS; lo=1; hi=365 ;;
      urgent) key=WALLET_URGENT_DAYS; lo=0; hi=365 ;;
      topup) key=WALLET_TOPUP_DAYS; lo=1; hi=365 ;;
      stale) key=WALLET_STALE_DAYS; lo=1; hi=365 ;;
      renewal) key=WALLET_RENEWAL_DAYS; lo=0; hi=60 ;;
      *) echo "  usage: ./deploy.sh wallets floor|warn|urgent|topup|stale|renewal <whole number>" >&2; exit 1 ;;
    esac
    [[ "${3:-}" =~ ^[0-9]{1,7}$ ]] && [ "$((10#$3))" -ge "$lo" ] && [ "$((10#$3))" -le "$hi" ] \
      || { echo "  usage: ./deploy.sh wallets $2 <whole number from $lo to $hi>; nothing changed" >&2; exit 1; }
    value="$((10#$3))"
    result="$(printf '%s\n' "$value" | set_dashboard_env "$key")" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    if [ "$result" = SAME ]; then
      echo "  $key=$value already; nothing restarted"
    else
      restart_dashboard
      echo "  $key=$value saved; the dashboard restarted (the agent did not)"
    fi
    ;;
  email-setup)
    # Typed here and sent over SSH on stdin, one line at a time (set_dashboard_env): the password never
    # on a command line (ps), in shell history, or in any file but the server's dashboard.env.
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    echo "  Any provider's SMTP relay (Amazon SES, Brevo, Zoho, ...). Its From address must be one it has verified."
    read -r -p "  SMTP host (e.g. smtp.example.com): " smtp_host
    read -r -p "  SMTP port, 587 (STARTTLS) or 465 (TLS) [587]: " smtp_port; smtp_port="${smtp_port:-587}"
    read -r -p "  SMTP login (user name): " smtp_user
    read -r -s -p "  SMTP password or key (hidden): " smtp_password; echo
    read -r -p "  From address (e.g. alerts@callvilo.tech): " email_from
    read -r -p "  ALERT_EMAIL, who gets our alerts and the daily summary: " alert_email
    [[ "$smtp_host" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]] \
      || { echo "  not a host name; nothing changed" >&2; exit 1; }
    [[ "$smtp_port" =~ ^(587|465)$ ]] || { echo "  the port must be 587 or 465; nothing changed" >&2; exit 1; }
    [[ "$smtp_user" =~ ^[^[:space:]\"\'\\\`\$]{1,200}$ ]] || { echo "  that login has a space or quote in it; nothing changed" >&2; exit 1; }
    # systemd reads dashboard.env: no spaces, quotes, backslashes or $ (provider keys have none).
    [[ "$smtp_password" =~ ^[^[:space:]\"\'\\\`\$]{8,300}$ ]] \
      || { echo "  the password must be 8+ characters with no spaces, quotes, backslashes or \$; nothing changed" >&2; exit 1; }
    for a in "$email_from" "$alert_email"; do
      [[ "$a" =~ ^[^@[:space:]\<\>\"\',\;]+@[^@[:space:]\<\>\"\',\;]+\.[A-Za-z]{2,}$ ]] \
        || { echo "  not an email address: $a; nothing changed" >&2; exit 1; }
    done
    changed=0
    for pair in "SMTP_HOST:$smtp_host" "SMTP_PORT:$smtp_port" "SMTP_USER:$smtp_user" "SMTP_PASSWORD:$smtp_password" \
                "EMAIL_FROM:$email_from" "ALERT_EMAIL:$alert_email" "EMAIL_SENDER:smtp"; do
      result="$(printf '%s\n' "${pair#*:}" | set_dashboard_env "${pair%%:*}")" \
        || { echo "  could not set ${pair%%:*} in $DASHBOARD_ENV; run this again" >&2; exit 1; }
      [ "$result" = SAME ] || changed=1
    done
    unset smtp_password pair
    if [ $changed = 0 ]; then
      echo "  nothing changed, so the dashboard was not restarted"
    else
      restart_dashboard
      ssh "$HOST" "journalctl -u callvilo-dashboard --since '-15s' -o cat | grep -E 'notices:|ConfigError' | tail -2"
      echo "  saved; the dashboard restarted (the agent did not). Check it with ./deploy.sh email-test"
    fi
    ;;
  legal)
    ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    echo "  For the Privacy policy and Terms (app.callvilo.tech/privacy, /terms). Enter keeps what is there; - clears it."
    changed=0
    for pair in "LEGAL_NAME:Registered name of the business (e.g. Example Pvt Ltd)" "LEGAL_ADDRESS:Registered address, one line" \
                "CONTACT_EMAIL:Email for privacy questions" "GRIEVANCE_OFFICER:Grievance officer's name" \
                "LEGAL_CITY:City whose courts the Terms name"; do
      key="${pair%%:*}"
      read -r -p "  ${pair#*:}: " value
      [ -z "$value" ] && continue
      [ "$value" = "-" ] && value=""
      [[ "$value" =~ ^[^\"\'\\\<\>\$\`]{0,300}$ ]] || { echo "  no quotes, backslashes, < > \$ or \` please; $key unchanged" >&2; continue; }
      if [ "$key" = CONTACT_EMAIL ] && [ -n "$value" ]; then
        [[ "$value" =~ ^[^@[:space:]\<\>\"\',\;]+@[^@[:space:]\<\>\"\',\;]+\.[A-Za-z]{2,}$ ]] \
          || { echo "  not an email address; $key unchanged" >&2; continue; }
      fi
      result="$(printf '%s\n' "$value" | set_dashboard_env "$key")" \
        || { echo "  could not set $key in $DASHBOARD_ENV; run this again" >&2; exit 1; }
      [ "$result" = SAME ] || changed=1
    done
    if [ $changed = 0 ]; then
      echo "  nothing changed, so the dashboard was not restarted"
    else
      restart_dashboard
      echo "  saved; the dashboard restarted (the agent did not). See https://app.callvilo.tech/privacy"
    fi
    ;;
  email-test)
    ssh "$HOST" "systemd-run --quiet --pipe --wait --collect --uid=callvilo --gid=callvilo \
      -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 \
      $APP/venv/bin/python -m dashboard.email_test"
    ;;
  outbound-url)
    # Built on the server (outbound_url_script): the secret never comes here or onto a command line.
    result="$(ssh "$HOST" "$(outbound_url_script)")" \
      || { echo "  could not set OUTBOUND_ANSWER_URL; nothing changed" >&2; exit 1; }
    if [ "$result" = SAME ]; then
      echo "  OUTBOUND_ANSWER_URL already had this value; nothing restarted"
    else
      restart_dashboard
      echo "  OUTBOUND_ANSWER_URL saved in $DASHBOARD_ENV (the agent's answer URL, secret not shown); the dashboard restarted"
    fi
    ;;
  outbound-test)
    # ssh -n: a check must not swallow the answers piped in for the questions below (28 Dec 2026)
    ssh -n "$HOST" "grep -q '^OUTBOUND_ANSWER_URL=https://' $DASHBOARD_ENV && grep -q '^VOBIZ_AUTH_ID=MA_' $DASHBOARD_ENV" \
      || { echo "  needs ./deploy.sh outbound-url and ./deploy.sh vobiz-key first; nothing done" >&2; exit 1; }
    read -r -p "  Call from (one of our numbers, as +91...): " from_number
    [[ "$from_number" =~ ^\+[1-9][0-9]{7,14}$ ]] || { echo "  not one of our numbers (+91...); nothing done" >&2; exit 1; }
    read -r -p "  Call to (your own mobile): " to_number
    [[ "$to_number" =~ ^[+0-9\ -]{10,17}$ ]] || { echo "  not a phone number; nothing done" >&2; exit 1; }
    read -r -p "  Place ONE real call now, from $from_number to $to_number (paid; the AI calls as a callback)? [y/N] " sure
    [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing done"; exit 0; }
    printf '%s\n%s\n' "$from_number" "$to_number" | ssh "$HOST" "systemd-run --quiet --pipe --wait --collect \
      --uid=callvilo --gid=callvilo -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP \
      -E PYTHONDONTWRITEBYTECODE=1 $APP/venv/bin/python -m dashboard.outbound_test"
    ;;
  outbound)
    case "${2:-}" in live|off) ;; *) echo "  usage: ./deploy.sh outbound live|off" >&2; exit 1 ;; esac
    if [ "$2" = live ]; then
      ssh "$HOST" "grep -q '^OUTBOUND_ANSWER_URL=https://' $DASHBOARD_ENV && grep -q '^VOBIZ_AUTH_ID=MA_' $DASHBOARD_ENV \
        && grep -q '^VOBIZ_AUTH_TOKEN=.' $DASHBOARD_ENV && grep -q '^CREDITS=1' $DASHBOARD_ENV" \
        || { echo "  needs ./deploy.sh outbound-url, ./deploy.sh vobiz-key and ./deploy.sh credits on first; nothing changed" >&2; exit 1; }
      read -r -p "  Live: the AI then calls back real people who asked for it, from our Vobiz numbers, charged to their business. Switch on? [y/N] " sure
      [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
    fi
    result="$(printf '%s\n' "$2" | set_dashboard_env OUTBOUND)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    restart_dashboard
    echo "  OUTBOUND=$2 $([ "$result" = SAME ] && echo "(it already was)" || echo "saved"); the dashboard restarted (the agent did not)"
    ;;
  auto-release)
    # A customer's unpaid number (dashboard/auto_release.py, docs/NUMBER_RELEASE.md). alert: a dry run (the
    # countdown, the emails, "would release" alerts; nothing goes to Vobiz). live: really released.
    case "${2:-}" in off|alert|live) ;; *) echo "  usage: ./deploy.sh auto-release off|alert|live" >&2; exit 1 ;; esac
    if [ "$2" != off ]; then
      ssh "$HOST" "grep -q '^CREDITS=1' $DASHBOARD_ENV" \
        || { echo "  needs CREDITS=1 in $DASHBOARD_ENV (calls charged) first; nothing changed" >&2; exit 1; }
    fi
    if [ "$2" = live ]; then
      ssh "$HOST" "grep -q '^VOBIZ_API=live' $DASHBOARD_ENV" \
        || { echo "  needs ./deploy.sh vobiz-api live first; nothing changed" >&2; exit 1; }
      read -r -p "  Live: a customer's number unpaid 6 h before Vobiz renews it is RELEASED (Vobiz fee ₹700; refunded if they pay within 24 h). Switch on? [y/N] " sure
      [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
    fi
    result="$(printf '%s\n' "$2" | set_dashboard_env AUTO_RELEASE)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    restart_dashboard
    ssh "$HOST" "journalctl -u callvilo-dashboard --since '-10s' -o cat | grep -E 'auto-release: ' | tail -1"
    echo "  AUTO_RELEASE=$2 $([ "$result" = SAME ] && echo "(it already was)" || echo "saved"); the dashboard restarted (the agent did not)"
    ;;
  email)
    [ "${2:-}" = off ] || { echo "  usage: ./deploy.sh email off   (./deploy.sh email-setup turns it on)" >&2; exit 1; }
    result="$(printf 'disabled\n' | set_dashboard_env EMAIL_SENDER)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    [ "$result" = SAME ] && { echo "  EMAIL_SENDER was already disabled; nothing restarted"; exit 0; }
    restart_dashboard
    echo "  EMAIL_SENDER=disabled: nothing is emailed; alerts stay in the dashboard's journal"
    ;;
  numbers-admin)
    sub="${2:-list}"
    lines=""
    case "$sub" in
      list|requests) ;;
      recheck|refund)
        "$0" numbers-admin list
        read -r -p "  Order to $sub (the start of its id, 8+ characters): " ref
        [[ "$ref" =~ ^[0-9a-fA-F-]{8,36}$ ]] || { echo "  not an order id; nothing changed" >&2; exit 1; }
        if [ "$sub" = refund ]; then
          read -r -p "  Refund order $ref's credits (only if the number is not in our Vobiz account)? [y/N] " sure
          [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
        fi
        lines="$ref" ;;
      release)
        "$0" numbers-admin list
        read -r -p "  Number to release (e.g. +91 80470 90000): " number
        [[ "$number" =~ ^[+0-9\ -]{8,20}$ ]] || { echo "  not a phone number; nothing changed" >&2; exit 1; }
        echo "  Releasing gives it back to Vobiz: its workspace loses it, and Vobiz charges a release fee"
        echo "  (it stays cancellable at Vobiz for 24 h)."
        read -r -p "  Type RELEASE to release $number: " sure
        [ "$sure" = RELEASE ] || { echo "  nothing changed"; exit 0; }
        lines="$(printf '%s\nyes' "$number")" ;;
      *) echo "  usage: ./deploy.sh numbers-admin [list|requests|recheck|refund|release]" >&2; exit 1 ;;
    esac
    # As postgres (it reads every workspace), with the dashboard's settings; the order or number on stdin.
    printf '%s\n' "$lines" | ssh "$HOST" "systemd-run --quiet --pipe --wait --collect --uid=postgres --gid=postgres \
      -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 \
      $APP/venv/bin/python -m dashboard.numbers_admin $sub"
    ;;
  finance|provider-balance)
    if [ "$1" = provider-balance ]; then
      case "${2:-}" in
        sarvam) [[ "${3:-}" =~ ^[0-9]{1,8}(\.[0-9]{1,2})?$ ]] && [ -z "${4:-}" ] \
                  || { echo "  usage: ./deploy.sh provider-balance sarvam <rupees>; nothing saved" >&2; exit 1; } ;;
        cartesia) [[ "${3:-}" =~ ^[0-9]{1,9}$ && "${4:-}" =~ ^20[0-9]{2}-[01][0-9]-[0-3][0-9]$ ]] \
                  || { echo "  usage: ./deploy.sh provider-balance cartesia <credits> <renewal YYYY-MM-DD>; nothing saved" >&2; exit 1; } ;;
        *) echo "  usage: ./deploy.sh provider-balance sarvam <rupees> | cartesia <credits> <YYYY-MM-DD>" >&2; exit 1 ;;
      esac
      sub="balance $2 $3 ${4:-}"
    else
      sub="${2:-report}"
      case "$sub" in
        report|wallets|backfill) ;;
        losses) [[ "${3:-30}" =~ ^[0-9]{1,3}$ ]] || { echo "  usage: ./deploy.sh finance losses [days]" >&2; exit 1; }
                sub="losses ${3:-30}" ;;
        *) echo "  usage: ./deploy.sh finance [report|wallets|backfill|losses [days]]" >&2; exit 1 ;;
      esac
    fi
    # As postgres: call_finance is closed to the dashboard and the agent may only add to it. With the
    # dashboard's settings, for Vobiz (GET only: our balance and our numbers) and the wallet rules.
    ssh "$HOST" "systemd-run --quiet --pipe --wait --collect --uid=postgres --gid=postgres \
      -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 \
      $APP/venv/bin/python -m dashboard.finance $sub"
    ;;
  vobiz-numbers)
    [[ "${2:-}" =~ ^[0-9]{0,12}$ ]] || { echo "  usage: ./deploy.sh vobiz-numbers [digits]" >&2; exit 1; }
    # As the dashboard's own user, with its settings: the same list the page would show. Read-only.
    ssh "$HOST" "systemd-run --quiet --pipe --wait --collect --uid=callvilo --gid=callvilo \
      -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP -E PYTHONDONTWRITEBYTECODE=1 \
      $APP/venv/bin/python -m dashboard.numbers inventory '${2:-}'"
    ;;
  setup-calls)
    ssh "$HOST" "[ -f $APP/deploy/calls_setup.sh ]" \
      || { echo "  push the code first (./deploy.sh push); setup-calls runs the copy on the server" >&2; exit 1; }
    ssh "$HOST" "bash $APP/deploy/calls_setup.sh"
    ;;
  import-employee)
    # The owner's address and the number are typed here and sent over SSH on stdin: never on a
    # command line (ps), in shell history or in a file. The employee's files stay on the server.
    id="${2:-}"
    [[ "$id" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "  usage: ./deploy.sh import-employee <employee id>" >&2; exit 1; }
    read -r -p "  Owner's Google address: " owner_email
    read -r -p "  The number it answers (as dialled): " number
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    [[ "$number" =~ ^[+0-9\ -]{8,20}$ ]] || { echo "  not a phone number; nothing changed" >&2; exit 1; }
    printf '%s\n%s\n' "$owner_email" "$number" | ssh "$HOST" "cd $APP && read -r email && read -r number && \
      EMPLOYEES_DIR=/opt/trana/data/employees PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.import_employee export '$id' \
      | sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.import_employee load \
          --owner-email \"\$email\" --number \"\$number\""
    ;;
  assign-number)
    # Typed here, sent over SSH on stdin: never on a command line (ps), in shell history or a file.
    dashboard_ready || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Workspace owner's email: " owner_email
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    echo "  Their employees:"
    printf '%s\n' "$owner_email" | ssh "$HOST" "cd $APP && sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 \
      venv/bin/python -m dashboard.assign_number list" || exit 1
    read -r -p "  Which employee (its name, or the start of its id): " employee
    read -r -p "  The number it answers (as dialled, e.g. +91 80000 00000): " number
    [ -n "$employee" ] || { echo "  no employee given; nothing changed" >&2; exit 1; }
    [[ "$number" =~ ^[+0-9\ -]{8,20}$ ]] || { echo "  not a phone number; nothing changed" >&2; exit 1; }
    printf '%s\n%s\n%s\n' "$owner_email" "$employee" "$number" | ssh "$HOST" "cd $APP && sudo -u postgres env \
      PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.assign_number assign"
    ;;
  pipeline)
    # One workspace's Pipeline section (dashboard/pipeline_train.py). Typed here, sent over SSH on stdin.
    case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh pipeline on|off" >&2; exit 1 ;; esac
    dashboard_ready || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Workspace owner's email: " owner_email
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    echo "  Their workspaces:"
    printf '%s\n' "$owner_email" | ssh "$HOST" "cd $APP && sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 \
      venv/bin/python -m dashboard.add_credits list" || exit 1
    read -r -p "  Which workspace (its name; Enter if there is only one): " workspace
    printf '%s\n%s\n%s\n' "$owner_email" "${workspace:--}" "$2" | ssh "$HOST" "cd $APP && sudo -u postgres env \
      PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.pipeline_train"
    ;;
  campaign-tests)
    # One workspace's test-call button (dashboard/campaign_tests.py). Typed here, sent over SSH on stdin.
    case "${2:-}" in on|off|call) ;; *) echo "  usage: ./deploy.sh campaign-tests on|off|call" >&2; exit 1 ;; esac
    dashboard_ready || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    if [ "$2" = call ]; then
      read -r -p "  The campaign's page address (or its id): " page
      campaign_id="$(grep -oE '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' <<<"$page" | head -1)"
      [ -n "$campaign_id" ] || { echo "  no campaign id in that; nothing done" >&2; exit 1; }
      found="$(ssh "$HOST" "sudo -u postgres psql -d callvilo -tA -F '|' -c \"SELECT c.workspace_id, w.name, c.name, \
        w.campaign_tests, (SELECT count(*) FROM campaign_contacts k WHERE k.campaign_id = c.id AND k.skipped = '') \
        FROM campaigns c JOIN workspaces w ON w.id = c.workspace_id WHERE c.id = '$campaign_id'\"")"
      [ -n "$found" ] || { echo "  no such campaign; nothing done" >&2; exit 1; }
      IFS='|' read -r ws_id ws_name c_name tests_on n_contacts <<<"$found"
      [ "$tests_on" = t ] || { echo "  test calls are off for $ws_name (./deploy.sh campaign-tests on); nothing done" >&2; exit 1; }
      echo "  $c_name, in $ws_name: $n_contacts on the list; the first 5 who can be called from its number are called."
      echo "  At any hour: only for people who agreed to be called now (your own testers), never customers."
      read -r -p "  Place up to 5 real calls now, one at a time (paid by us)? [y/N] " sure
      [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing done"; exit 0; }
      printf '%s\n%s\n' "$ws_id" "$campaign_id" | ssh "$HOST" "systemd-run --quiet --pipe --wait --collect \
        --uid=callvilo --gid=callvilo -p EnvironmentFile=$DASHBOARD_ENV -p WorkingDirectory=$APP \
        -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONUNBUFFERED=1 $APP/venv/bin/python -m dashboard.campaign_tests call"
      exit $?
    fi
    read -r -p "  Workspace owner's email: " owner_email
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    echo "  Their workspaces:"
    printf '%s\n' "$owner_email" | ssh "$HOST" "cd $APP && sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 \
      venv/bin/python -m dashboard.add_credits list" || exit 1
    read -r -p "  Which workspace (its name; Enter if there is only one): " workspace
    if [ "$2" = on ]; then
      read -r -p "  Test calls are real calls we pay for, not charged to them. Switch on for ${workspace:-their workspace}? [y/N] " sure
      [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
    fi
    printf '%s\n%s\n%s\n' "$owner_email" "${workspace:--}" "$2" | ssh "$HOST" "cd $APP && sudo -u postgres env \
      PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.campaign_tests"
    ;;
  add-credits)
    # A manual top-up, until there is a payment gateway (dashboard/add_credits.py). Typed here,
    # sent over SSH on stdin: never on a command line (ps), in shell history or a file.
    dashboard_ready || { echo "  set the dashboard up first (./deploy.sh setup-dashboard)" >&2; exit 1; }
    read -r -p "  Workspace owner's email: " owner_email
    [[ "$owner_email" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || { echo "  not an email address; nothing changed" >&2; exit 1; }
    echo "  Their workspaces:"
    printf '%s\n' "$owner_email" | ssh "$HOST" "cd $APP && sudo -u postgres env PYTHONDONTWRITEBYTECODE=1 \
      venv/bin/python -m dashboard.add_credits list" || exit 1
    read -r -p "  Which workspace (its name; Enter if there is only one): " workspace
    read -r -p "  Amount paid in rupees (e.g. 500 or 499.50; with billing at cost the Callvilo fee comes out of it): " amount
    read -r -p "  Note (what the money was, e.g. a UPI reference): " note
    [[ "$amount" =~ ^₹?[0-9][0-9,]*(\.[0-9]{1,2})?$ ]] || { echo "  not an amount; nothing changed" >&2; exit 1; }
    [ -n "$note" ] || { echo "  a note is needed; nothing changed" >&2; exit 1; }
    read -r -p "  Add ₹$amount to ${workspace:-their workspace}? [y/N] " sure
    [[ "$sure" =~ ^[Yy]$ ]] || { echo "  nothing changed"; exit 0; }
    printf '%s\n%s\n%s\n%s\n' "$owner_email" "${workspace:--}" "$amount" "$note" | ssh "$HOST" "cd $APP && sudo -u postgres env \
      PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m dashboard.add_credits add"
    ;;
  credits)
    # CREDITS=1 in the agent's agent-db.env: calls are charged, a workspace with no credit gets
    # the busy line, and number rent is taken daily (voice_agent/agent_db.py). Off: as before.
    case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh credits on|off" >&2; exit 1 ;; esac
    line="CREDITS=$([ "$2" = on ] && echo 1 || echo 0)"
    ssh "$HOST" "[ -f /opt/trana/data/agent-db.env ]" || { echo "  run ./deploy.sh setup-calls first" >&2; exit 1; }
    ssh "$HOST" "set -e; f=/opt/trana/data/agent-db.env; umask 077; \
      { grep -v '^CREDITS=' \$f || true; echo '$line'; } > \$f.new; chown root:trana \$f.new; chmod 640 \$f.new; mv \$f.new \$f"
    echo "  $line saved; the agent picks it up when it restarts"
    if ! wait_for_quiet; then
      echo "  Not restarted yet: run the same command again when the line is quiet."; exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 3 && journalctl -u trana-agent --since '-10s' -o cat | grep -E 'credits:|postgres:' | tail -2"
    ;;
  calls-to-pg|routing|keyterms|noisy-line|booking|facts-whole|repeat-guard|stt-finals|caller-memory|checklist|runtime-report|action-tracking|search-validation|silence|max-call)
    if [ "$1" = silence ]; then
      if [ "${2:-}" != default ] && ! { [[ "${2:-}" =~ ^[0-9]+$ ]] && [ "$2" -ge 300 ] && [ "$2" -le 1500 ]; }; then
        echo "  usage: ./deploy.sh silence <300-1500 ms>|default" >&2; exit 1
      fi
    elif [ "$1" = max-call ]; then
      if [ "${2:-}" != default ] && [ "${2:-}" != off ] && ! { [[ "${2:-}" =~ ^[0-9]{1,3}$ ]] && [ "$((10#$2))" -ge 1 ] && [ "$((10#$2))" -le 120 ]; }; then
        echo "  usage: ./deploy.sh max-call <1-120 minutes>|default|off" >&2; exit 1
      fi
    else
      case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh $1 on|off" >&2; exit 1 ;; esac
    fi
    if [ "$1" = silence ]; then key=STT_SILENCE_MS; line="$([ "$2" = default ] || echo "STT_SILENCE_MS=$2")"
    elif [ "$1" = max-call ]; then key=MAX_CALL_MINUTES
      line="$([ "$2" = default ] || echo "MAX_CALL_MINUTES=$([ "$2" = off ] && echo 0 || echo "$((10#$2))")")"
    elif [ "$1" = calls-to-pg ]; then line="CALLS_TO_PG=$([ "$2" = on ] && echo 1 || echo 0)"; key=CALLS_TO_PG
    elif [ "$1" = keyterms ]; then line="STT_KEYTERMS=$([ "$2" = on ] && echo 1 || echo 0)"; key=STT_KEYTERMS
    elif [ "$1" = noisy-line ]; then line="NOISY_LINE=$([ "$2" = on ] && echo on || echo off)"; key=NOISY_LINE
    elif [ "$1" = booking ]; then line="BOOKING=$([ "$2" = on ] && echo 1 || echo 0)"; key=BOOKING
    elif [ "$1" = facts-whole ]; then line="FACTS_WHOLE=$2"; key=FACTS_WHOLE
    elif [ "$1" = repeat-guard ]; then line="REPEAT_ANSWERS=$2"; key=REPEAT_ANSWERS
    elif [ "$1" = stt-finals ]; then line="STT_FINALS=$2"; key=STT_FINALS
    elif [ "$1" = caller-memory ]; then line="CALLER_MEMORY=$2"; key=CALLER_MEMORY
    elif [ "$1" = checklist ]; then line="GOAL_CHECKLIST=$2"; key=GOAL_CHECKLIST
    elif [ "$1" = runtime-report ]; then line="RUNTIME_REPORT=$([ "$2" = on ] && echo 1 || echo 0)"; key=RUNTIME_REPORT
    elif [ "$1" = action-tracking ]; then line="ACTION_TRACKING=$([ "$2" = on ] && echo 1 || echo 0)"; key=ACTION_TRACKING
    elif [ "$1" = search-validation ]; then line="SEARCH_VALIDATION=$([ "$2" = on ] && echo 1 || echo 0)"; key=SEARCH_VALIDATION
    else line="ROUTING=$([ "$2" = on ] && echo db || echo off)"; key=ROUTING; fi
    # Only CALLS_TO_PG and ROUTING come with setup-calls; the later lines may not be there yet: they are
    # added. "silence default" removes the line, and the agent uses 700 ms.
    ssh "$HOST" "[ -f /opt/trana/data/agent-db.env ] && { [ $key != CALLS_TO_PG ] && [ $key != ROUTING ] || grep -q '^$key=' /opt/trana/data/agent-db.env; }" \
      || { echo "  run ./deploy.sh setup-calls first" >&2; exit 1; }
    ssh "$HOST" "set -e; f=/opt/trana/data/agent-db.env; umask 077; \
      { grep -v '^$key=' \$f || true; [ -z '$line' ] || echo '$line'; } > \$f.new; chown root:trana \$f.new; chmod 640 \$f.new; mv \$f.new \$f"
    echo "  ${line:-$key removed (the default)} saved; the agent picks it up when it restarts"
    if ! wait_for_quiet; then
      echo "  Not restarted yet: run the same command again when the line is quiet."; exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 3 && journalctl -u trana-agent --since '-10s' -o cat | grep -E 'postgres:|booking:' | tail -2"
    "$0" status
    ;;
  task-observe)
    case "${2:-}" in on|off) ;; *) echo "  usage: ./deploy.sh task-observe on|off" >&2; exit 1 ;; esac
    value="$([ "$2" = on ] && echo 1 || echo 0)"
    ssh "$HOST" "[ -f /opt/trana/data/agent-db.env ] && [ -f $DASHBOARD_ENV ]" \
      || { echo "  run ./deploy.sh setup-calls and ./deploy.sh setup-dashboard first; nothing changed" >&2; exit 1; }
    result="$(printf '%s\n' "$value" | set_dashboard_env TASK_OBSERVE)" \
      || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
    ssh "$HOST" "set -e; f=/opt/trana/data/agent-db.env; umask 077; \
      { grep -v '^TASK_OBSERVE=' \$f || true; echo 'TASK_OBSERVE=$value'; } > \$f.new; chown root:trana \$f.new; chmod 640 \$f.new; mv \$f.new \$f"
    echo "  TASK_OBSERVE=$value saved for the dashboard ($([ "$result" = SAME ] && echo "it already was" || echo changed)) and the agent"
    restart_dashboard
    echo "  the dashboard restarted"
    if ! wait_for_quiet; then
      echo "  The agent is not restarted yet: run the same command again when the line is quiet."; exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 3 && journalctl -u trana-agent --since '-10s' -o cat | grep -E 'task observe|TASK_OBSERVE' | tail -2"
    "$0" status
    ;;
  task-runs)
    case "${2:-}" in
      on|off)
        value="$([ "$2" = on ] && echo 1 || echo 0)"
        ssh "$HOST" "[ -f $DASHBOARD_ENV ]" || { echo "  set the dashboard up first (./deploy.sh setup-dashboard); nothing changed" >&2; exit 1; }
        result="$(printf '%s\n' "$value" | set_dashboard_env TASK_RUNS)" \
          || { echo "  could not change $DASHBOARD_ENV; nothing changed" >&2; exit 1; }
        restart_dashboard
        echo "  TASK_RUNS=$value $([ "$result" = SAME ] && echo "(it already was)" || echo "saved"); the dashboard restarted (the agent did not)"
        ;;
      status)
        ssh "$HOST" "printf '  flag     %s\n' \"\$(grep -E '^TASK_RUNS=' $DASHBOARD_ENV || echo 'TASK_RUNS unset (off)')\"; \
          sudo -u postgres psql -d callvilo -X -q -c \"SELECT capability_id, status, count(*) AS attempts, max(finished_at) AS latest \
          FROM task_runs WHERE finished_at > now() - interval '1 day' GROUP BY 1, 2 ORDER BY 1, 2\""
        ;;
      *) echo "  usage: ./deploy.sh task-runs on|off|status" >&2; exit 1 ;;
    esac
    ;;
  workers)
    ssh "$HOST" "sudo -u postgres psql -d callvilo -X -q -c \"SELECT process, worker_id AS worker, step, \
      worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures, stopped_at, first_seen_at, now()) AS state, \
      round(extract(epoch FROM now() - last_pass_at))::int AS pass_s_ago, round(extract(epoch FROM now() - last_ok_at))::int AS ok_s_ago, \
      consecutive_failures AS fails_last_reporter, passes, failures, items, last_error_class AS last_error \
      FROM worker_state ORDER BY process, worker_id, step\""
    ;;
  latency)
    since="${2:--7d}"
    [[ "$since" =~ ^-?[0-9][0-9:\ hdm-]*$ ]] || { echo "  usage: ./deploy.sh latency [\"2026-12-09 14:00\" | -2h | -7d]" >&2; exit 1; }
    ssh "$HOST" "cd $APP && journalctl -u trana-agent -o cat --no-pager --since '$since' \
      | env PYTHONDONTWRITEBYTECODE=1 $APP/venv/bin/python -m voice_agent.latency_report"
    ;;
  call-costs)
    [ "${2:-}" = "" ] || [ "${2:-}" = write ] || { echo "  usage: ./deploy.sh call-costs [write]" >&2; exit 1; }
    write=""; [ "${2:-}" = write ] && write="--write"
    # The log goes in on stdin; the script runs as the agent's user, which owns the ops history.
    ssh "$HOST" "cd $APP && journalctl -u trana-agent -o cat | sudo -u trana env PYTHONDONTWRITEBYTECODE=1 \
        OPS_DB=/opt/trana/data/calls.db $APP/venv/bin/python -m voice_agent.call_cost history --journal - $write"
    ;;
  codes)
    ssh "$HOST" "journalctl -u callvilo-dashboard --since '-15min' -o cat | grep -F '[allowlist sign-in code]' | tail -n 5" \
      || echo "  no sign-in codes in the last 15 minutes"
    ;;
  env)
    push_env
    if ! wait_for_quiet; then
      echo "  The new .env is copied; the agent picks it up at its next restart."; exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 2"
    "$0" status
    ;;
  status)
    ssh "$HOST" "printf '  %-8s trana-agent\n  %-8s callvilo-dashboard\n  %-8s postgresql\n  %-8s caddy\n' \
        \$(systemctl is-active trana-agent) \$(systemctl is-active callvilo-dashboard) \
        \$(systemctl is-active postgresql) \$(systemctl is-active caddy); \
      curl -s -m 3 http://127.0.0.1:8080/health >/dev/null && echo '  ok       agent on 127.0.0.1:8080 (on the server)' || echo '  DOWN     agent on 127.0.0.1:8080'; \
      curl -s -m 3 http://127.0.0.1:8090/health | grep -q '\"ok\":true' && echo '  ok       dashboard on 127.0.0.1:8090, database reachable' || echo '  DOWN     dashboard on 127.0.0.1:8090'; \
      pg=\$(ss -ltnH 'sport = :5432' | awk '{print \$4}'); \
      if [ -z \"\$pg\" ]; then echo '  -        Postgres not listening'; \
      elif echo \"\$pg\" | grep -vqE '^(127\.0\.0\.1|\[::1\]):5432\$'; then echo '  CHECK    Postgres listens beyond this machine'; \
      else echo '  ok       Postgres listens on this machine only'; fi; \
      f=/opt/trana/data/agent-db.env; [ -f \$f ] && printf '  %-8s %s\n' flags \"\$(grep -E '^(CALLS_TO_PG|ROUTING|STT_KEYTERMS|STT_SILENCE_MS|RUNTIME_REPORT|ACTION_TRACKING|SEARCH_VALIDATION|TASK_OBSERVE)=' \$f | tr '\n' ' ')\" || true; \
      d=$DASHBOARD_ENV; [ -f \$d ] && printf '  %-8s %s\n' dash-flags \"\$(grep -E '^(TASK_OBSERVE|TASK_RUNS)=' \$d | tr '\n' ' ')\" || true"
    for addr in "$DOMAIN" "$APP_DOMAIN" "$IP"; do
      if curl -s -m 10 "https://$addr/health" | grep -q '"ok":true'; then
        echo "  ok       https://$addr/health from here (certificate valid)"
      else
        echo "  DOWN     https://$addr/health from here"
      fi
      echo | openssl s_client -connect "$IP:443" -servername "$addr" 2>/dev/null \
        | openssl x509 -noout -enddate 2>/dev/null | sed 's/notAfter=/           certificate expires /' || true
    done
    # The whole page first, then the search: piped, grep -q stops at the first match, curl gets
    # a write error on the rest (exit 23) and pipefail called a live page DOWN (11 Dec, 19 KB page).
    landing="$(curl -s -m 10 "https://$DOMAIN/" || true)"
    if grep -q 'Sign up free' <<<"$landing"; then
      echo "  ok       https://$DOMAIN/ landing page"
    else
      echo "  DOWN     https://$DOMAIN/ landing page"
    fi
    # Real calls in the last 24 h (a rolling window, not since midnight), from either provider's
    # "<provider>: start" line. Exotel sometimes stops connecting its media servers even
    # though it still asks for the address; re-saving the applet URL fixes it (see README).
    ssh "$HOST" "journalctl -u trana-agent --since '-24h' -o cat | \
      awk '/(Exotel|Vobiz): start /{c++} /MISSED CALL/{m++} END{printf \"  %-8s calls in the last 24 h: %d connected, %d dropped before the audio stream\\n\", (m>0 && m>=c ? \"CHECK\" : \"ok\"), c, m}'; \
      journalctl -u trana-agent --since '-24h' -o cat | grep -q 'calls in a row have been dropped' && \
      echo '           re-paste the URL from ./deploy.sh url into the Exotel Voicebot applet and save it' || true"
    ;;
  logs) ssh -t "$HOST" "journalctl -u trana-agent -f -n 60 -o cat" ;;
  files)
    stage="$(stage_code)"
    (cd "$stage" && find . -type f | sed 's|^\./||' | LC_ALL=C sort)
    echo "$(find "$stage" -type f | wc -l) files" >&2
    rm -rf "$stage"
    untracked="$(untracked_files)"
    [ -z "$untracked" ] || { echo "push would refuse: files git does not track:" >&2; sed 's/^/  /' <<< "$untracked" >&2; }
    ;;
  preview)
    # rsync's dry run: what push would send (>f) and delete (*deleting) on the server.
    # DEPLOY_PREVIEW_TARGET points it at a local directory instead (test_deploy_files.py).
    stage="$(stage_code)"
    server_rsync "$stage" "${DEPLOY_PREVIEW_TARGET:-$HOST:$APP}" --dry-run --itemize-changes | grep -v '^\.' || true
    if [ -z "${DEPLOY_PREVIEW_TARGET:-}" ]; then
      plan="$(restart_plan "$stage")"
      echo "push would restart: $(cut -d' ' -f1 <<< "$plan" | tr '\n' ' ')${plan:+(their files changed)}${plan:-nothing}"
    fi
    rm -rf "$stage"
    ;;
  owners)
    # For the tests: the services each named file belongs to.
    shift; for path in "$@"; do printf '%s\t%s\n' "$(owners "$path")" "$path"; done
    ;;
  fingerprints)
    # For the tests: each service's hash of the files in directory $2.
    for service in agent dashboard; do printf '%s %s\n' "$service" "$(fingerprint "$2" "$service")"; done
    ;;
  url)
    s="$(secret)"
    echo "Exotel Voicebot applet URL (contains the secret; paste it, don't share it):"
    echo
    echo "    https://$DOMAIN/exotel/resolve/$s"
    echo
    echo "Exotel fetches that and is told to connect to wss://$DOMAIN/exotel/stream/<secret>."
    echo "The direct form works too, if the applet accepts it:"
    echo "    wss://$DOMAIN/exotel/stream/$s"
    ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
