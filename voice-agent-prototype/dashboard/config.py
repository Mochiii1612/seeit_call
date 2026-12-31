"""The dashboard's settings, from its environment only.

On the server they come from /opt/callvilo/dashboard.env (root:callvilo, 640), which
deploy/dashboard_setup.sh writes; the phone agent's .env is never read. On a laptop,
dev/run_dashboard.sh sets them.

    CALLVILO_ENV     production (the default) or development
    DATABASE_URL     the callvilo_dashboard role's connection
    CALLVILO_SECRET  the key the sign-in codes are hashed with; required in production
    OTP_SENDER       who sends sign-in codes: dev (prints them; refused in production),
                     allowlist (only the numbers in OTP_ALLOWLIST get one, written to this
                     service's journal: no SMS), disabled (the default in production)
    OTP_ALLOWLIST    for allowlist: mobile numbers, separated by commas
    COOKIE_SECURE    1 or 0; on by default in production (cookies only over HTTPS)
    DASHBOARD_URL    where people open the dashboard: https://app.callvilo.tech in production,
                     http://127.0.0.1:8090 on a laptop. Google sends people back to
                     DASHBOARD_URL/login/google/callback.
    RECORDINGS_DIR   where the phone agent writes call recordings, read for the Conversation
                     page's player: /opt/trana/app/recordings on the server (readable through
                     the callvilo-rec group, deploy/calls_setup.sh), recordings/ on a laptop
    SUPABASE_URL, SUPABASE_STORAGE_KEY, RECORDINGS_BUCKET
                     recordings this machine does not have are read from Supabase Storage
                     (voice_agent/recording_store.py); off when empty
    ASSISTANT        who drafts facts, jobs and script changes in the hire flow (dashboard/assistant.py):
                     off (the default in production: facts are the website's own passages,
                     flagged by rules; nothing is drafted), fake (the default on a laptop: fixed
                     rules, no request; refused in production), sarvam (Sarvam's chat API, the
                     model the phone agent uses: every request is paid, so it is turned on only
                     when chosen: ./deploy.sh assistant on)
    ASSISTANT_MODEL  for sarvam: the model (qwen38-27b, the agent's, if empty)
    ASSISTANT_DAILY_LIMIT
                     how many paid requests (assistant and greeting recordings: "AI actions") one
                     workspace may make a day, India time, once it has topped up its credits: 50
                     if unset (dashboard/usage.py)
    ASSISTANT_DAILY_LIMIT_UNPAID
                     the same, before the workspace's first credit top-up: 15 if unset
    GREETING_CLIPS   who records an employee's greeting when it goes live (dashboard/clips.py):
                     off (the default in production: no clip, so routing falls back to EMPLOYEE),
                     fake (the default on a laptop: a short tone, no request; refused in
                     production), sarvam (Bulbul, paid: ./deploy.sh greeting-clips on)
    CLIPS_DIR        where the greeting clips go: /opt/callvilo-clips on the server (written by the
                     dashboard, readable by the agent: deploy/dashboard_setup.sh), data/clips on a laptop
    SARVAM_API_KEY   the dashboard's own Sarvam key, for sarvam above: in /opt/callvilo/dashboard.env
                     (./deploy.sh sarvam-key asks for it), never in a tracked file
    CARTESIA_API_KEY optional: records the greeting of an employee with a Cartesia voice, when
                     GREETING_CLIPS=sarvam (./deploy.sh cartesia-key puts it here and in the agent's
                     .env); without it such a greeting is refused, saying why
    EMAIL_SENDER     who sends the dashboard's emails (dashboard/mailer.py): print (the default on a
                     laptop: written to the log, not sent; refused in production), disabled (the
                     default in production), smtp (any provider's SMTP relay, always over TLS)
    LEGAL_NAME, LEGAL_ADDRESS, CONTACT_EMAIL, GRIEVANCE_OFFICER, LEGAL_CITY
                     who runs Callvilo, as the Privacy policy and Terms (/privacy, /terms) name it: the
                     business's registered name and address, the address people write to about their
                     data, the grievance officer's name, and the city whose courts the Terms name.
                     Set on the server only (./deploy.sh legal); a laptop shows "Example ..." values.
                     Missing ones are left out of the pages, never made up
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, EMAIL_FROM
                     for EMAIL_SENDER=smtp: the relay (port 587 STARTTLS, the default, or 465 TLS),
                     its login, and the address emails come from (one the provider has verified,
                     e.g. alerts@ our own domain). The password is in /opt/callvilo/dashboard.env
                     only: ./deploy.sh email-setup asks for all of them, the password hidden
    GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
                     "Continue with Google": both or neither (then the button is not shown).
                     The secret lives in /opt/callvilo/dashboard.env (./deploy.sh google-signin
                     puts it there) or a laptop's dev/.env: never in a tracked file.
                     The same client connects Google Calendar from Settings (dashboard/gcal.py): its
                     redirect URIs must also include DASHBOARD_URL/settings/calendar/callback.
    HIRE_V2          1: hiring starts with the owner describing the business (and their website), the
                     assistant (or, with it off, fixed rules) drafts the employee, and every fact is
                     checked against the words it came from (dashboard/drafting.py); the template
                     grid stays a link away. 0: the template grid first, as before. Off (0) by
                     default in production, on on a laptop. ./deploy.sh hire-v2 on|off
    RUNTIME_TAB      1: the employee page has a Runtime tab: the model each part uses, the agent's settings
                     and flags, and which version of the employee each running agent serves
                     (dashboard/runtime.py; what the agent reports is voice_agent/runtime_report.py,
                     RUNTIME_REPORT on the agent). It only reports; nothing on it changes a setting.
                     Off (0) by default in production, on on a laptop.
    TOOLS_TAB        1: the employee page's Tools & Actions tab also has an Inventory view: every tool and action Callvilo has,
                     in eight kinds, with whether each is on, off or cannot run (dashboard/tools.py, voice_agent/capabilities/).
                     It only reports; each capability links to its existing control. Off (0) by default in production, on on
                     a laptop. ./deploy.sh tools-tab on|off
    TASK_OBSERVE     1: the dashboard's background loops note each pass they finish, so that it is known whether each is
                     alive and whether its passes succeed (voice_agent/task_observe.py, migrations/0083_worker_state.sql).
                     It only watches: no loop changes. Off (0) unless set, whatever the environment. ./deploy.sh task-observe on|off
                     (the phone agent has the same switch)
    TASK_RUNS        1: the dashboard records the attempts its background workers finish (a call placed, an email sent, an event added)
                     for the business they were for, in task_runs (dashboard/task_runs.py, migrations/0085_task_runs.sql), and prunes
                     what is older than 90 days once a day. It only records: no worker changes. Off (0) unless set, whatever the
                     environment. ./deploy.sh task-runs on|off|status. (Stage A: nothing records into it yet.)
    CALL_DELETION    1: the dashboard's part of deleting a call: its worker deletes the recording's copy in Supabase Storage and the
                     dashboard's cached copy for each call deleted (dashboard/call_deletion.py, migrations/0086_call_deletion.sql).
                     Deleting a call is not offered anywhere yet (a later phase); this only runs the cleanup. Off (0) unless set,
                     whatever the environment. (The phone agent has the same switch for its part.)
    RUNTIME_FRESH_S  how many seconds without a report before the tab says the agent is "not
                     reporting" (90-900, default 180). Must be at least twice the agent's reporting
                     interval (RUNTIME_REPORT_EVERY_S, default 60).
    TEST_CALLS       1: "Try it" talks to an employee from the browser, its draft as it stands, through
                     the phone agent (dashboard/test_calls.py, the agent's /test-call/ws behind
                     Caddy): paid by us, 3 minutes a call and 10 a day per workspace at most
                     (dashboard/test_calls.py). The page may use the microphone. Off (0) by default in production, on on a
                     laptop. ./deploy.sh test-calls on|off
    TEST_CALL_SOCKET Where the page opens a test call: empty (the default) for /test-call/ws on the
                     dashboard's own address, as Caddy serves it; a full ws:// URL on a laptop, where
                     the agent runs on its own port (ws://127.0.0.1:8080/test-call/ws). The agent
                     then needs TEST_CALL_ORIGINS=<the dashboard's address>.
    NUMBER_REQUESTS  1: an employee with no phone number has "Ask us to connect a number" (hire flow v2,
                     part 7d; dashboard/number_requests.py): the request is kept and we are alerted
                     (the journal, and ALERT_EMAIL); ./deploy.sh numbers-admin requests lists them and
                     ./deploy.sh assign-number connects one. Off (0) by default in production, on on a
                     laptop. ./deploy.sh number-requests on|off
    CALLS_OUT        1: the Calls out page (/calls-out, dashboard/calls_out.py): owners turn on AI callbacks
                     for callers who asked for one, set the hours, and keep the do-not-call list. Nothing
                     is dialled yet (Phase 9c). Off (0) by default in production, on on a laptop.
                     ./deploy.sh calls-out on|off
    CAMPAIGN_CALLS   1 (with CAMPAIGNS): a campaign can be started, and its calls go in the queue the dialer
                     places (Phase 10c, dashboard/campaigns.py start). Off (0) by default in production, on
                     on a laptop. With CREDITS=1 a campaign's calls are placed only while the credit
                     covers them, and it pauses for credit (10d). 5 people asking not to be called in 10
                     days pause a business's campaigns (10e). ./deploy.sh campaign-calls on|off. Promotional
                     campaigns can't start: the 140-number part waits for Vobiz's answers.
    OUTBOUND        the dialer, which places the queued callbacks (Phase 9c, dashboard/dialer.py): off (the
                     default), mock (laptop only: nobody is dialled, every try comes back "no answer") or
                     live (Vobiz calls people: needs the Vobiz keys, OUTBOUND_ANSWER_URL and CREDITS=1;
                     ./deploy.sh outbound live|off).
    AUTO_RELEASE    a customer's number left unpaid (dashboard/auto_release.py, docs/NUMBER_RELEASE.md): off (the
                     default: the 6 PM rent stop, as before), alert (a dry run: the countdown, the emails and
                     "would release" alerts, nothing sent to Vobiz) or live (released 6 h before Vobiz renews it,
                     cancelled if paid within 24 h; needs CREDITS=1 and VOBIZ_API=live). ./deploy.sh auto-release.
    OUTBOUND_ANSWER_URL  the agent's Vobiz answer URL, secret and all (https://.../vobiz/answer/<secret>):
                     where Vobiz asks what to do when the person answers. ./deploy.sh outbound-url sets it
                     from the agent's own .env.
    OUTBOUND_MAX_LIVE    callbacks in progress at once, across every business (1 to 10; default 2). One at a
                     time per business whatever this is.
    NUMBERS          1: the Get a number page (/numbers): owners and managers see the numbers for sale
                     and can buy one with credits (dashboard/numbers.py, number_buy.py). Off (0) by
                     default in production, on on a laptop. ./deploy.sh numbers on|off
    VOBIZ_INVENTORY  the Vobiz reader (dashboard/vobiz_api.py): mock (the default: sample numbers, no
                     request) or live (GET only: inventory, our numbers, our wallet, with the master
                     keys: ./deploy.sh vobiz-inventory live|mock)
    VOBIZ_API        the Vobiz writer, which buys, attaches and releases numbers: mock (the default) or
                     live (spends our Vobiz wallet; needs VOBIZ_INVENTORY=live and VOBIZ_APP_ID:
                     ./deploy.sh vobiz-api live|mock). Buying is offered only when both are live, or
                     both mock off production.
    WALLET_FLOOR_RUPEES, WALLET_WARN_DAYS, WALLET_URGENT_DAYS, WALLET_TOPUP_DAYS, WALLET_STALE_DAYS,
    WALLET_RENEWAL_DAYS
                     the provider wallet check (dashboard/wallets.py): urgent under the floor (₹50) or
                     under 3 days left, warned under 7, top-ups aimed at 30 days, a hand-entered balance
                     stale after 30 days; Vobiz must cover the number renewals due in the next 5 days. A
                     number purchase must leave the floor plus those renewals in the Vobiz wallet.
                     ./deploy.sh wallets <floor|warn|urgent|topup|stale|renewal> <n>
    VOBIZ_AUTH_ID, VOBIZ_AUTH_TOKEN
                     the Vobiz master account's Auth ID (MA_…) and Auth Token, for VOBIZ_INVENTORY=live:
                     in /opt/callvilo/dashboard.env only (./deploy.sh vobiz-key asks for them, hidden)
    VOBIZ_APP_ID     the Vobiz Application bought numbers are put on (./deploy.sh vobiz-app)
    CARTESIA_ADMIN_API_KEY
                     a Cartesia admin key (sk_car_admin_…), for reading our credits in the wallet check
                     (dashboard/cartesia_api.py): in /opt/callvilo/dashboard.env only (./deploy.sh
                     cartesia-admin-key asks for it, hidden). Without it the entered figure is used.
    WHATSAPP         WhatsApp AI chat through Meta's own Cloud API (dashboard/whatsapp*.py): off (the default in
                     production: no WhatsApp page, the webhook answers 404), mock (the default on a laptop: Meta is
                     faked, nothing is sent; refused in production) or live (Meta's Graph API; needs META_APP_SECRET
                     and WHATSAPP_VERIFY_TOKEN). ./deploy.sh whatsapp live|off
    META_APP_ID, META_APP_SECRET, WHATSAPP_VERIFY_TOKEN, META_CONFIG_ID
                     our Meta app (developers.facebook.com): its ID, its secret (webhooks are signed with it, and
                     Embedded Signup's code is exchanged with it), the word Meta's webhook check must send back,
                     and the Facebook Login for Business configuration Embedded Signup opens (without it the
                     WhatsApp page offers no "Connect", and numbers are connected by ./deploy.sh whatsapp-connect).
                     The secret is in /opt/callvilo/dashboard.env only: ./deploy.sh whatsapp-app asks for them
    WHATSAPP_AI      who writes the chat replies and hears voice notes: fake (the default on a laptop: fixed test
                     replies, no request; refused in production) or sarvam (Sarvam's chat model and speech-to-text
                     with SARVAM_API_KEY: every reply is paid; the default in production)
    ALERT_EMAIL      who gets our admin alerts by email, when EMAIL_SENDER sends: numbers (wallet low, an
                     order held, rent unpaid past grace) and finance (a charged call that lost money).
                     They are always in the dashboard's journal. NUMBER_ALERT_EMAIL, its older name,
                     still works
    RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
                     the Pay button of Numbers & credits (Razorpay Standard Checkout, dashboard/payments.py):
                     both or neither (then it stays off, saying payment is coming soon). Test keys
                     (rzp_test_…) take test payments only, so they are refused in production. The key id
                     is shown to the page; the secret never leaves the server: a laptop's dev/.env or
                     /opt/callvilo/dashboard.env, never a tracked file
    PAY_TEST_WORKSPACES
                     workspace ids (comma-separated) whose owners may pay from ₹1, Razorpay's least, to try
                     Pay with real money; everyone else pays at least pricing.json's min_topup. Ours only
    RAZORPAY_WEBHOOK_SECRET
                     the secret typed into Razorpay's webhook (Account & Settings > Webhooks, URL
                     DASHBOARD_URL/razorpay/webhook, events payment.captured and order.paid): Razorpay signs
                     each call with it. Needs the keys above. Empty: the webhook answers 404, and a payment
                     whose page closed before it was confirmed waits for ./deploy.sh add-credits
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dashboard.mailer import ADDRESS_RE
from dashboard.mailer import SENDERS as EMAIL_SENDERS
from dashboard.phones import normalize_phone
from dashboard.vobiz_api import APP_ID_RE, AUTH_ID_RE, TOKEN_RE
from voice_agent.recording_store import RecordingStore, load_store

log = logging.getLogger(__name__)

ENVIRONMENTS = ("production", "development")
OTP_SENDERS = ("dev", "allowlist", "disabled")
ASSISTANTS = ("off", "fake", "sarvam")
CLIP_MAKERS = ("off", "fake", "sarvam")
VOBIZ_INVENTORIES = ("mock", "live")
VOBIZ_APIS = ("mock", "live")
OUTBOUND_MODES = ("off", "mock", "live")
AUTO_RELEASE_MODES = ("off", "alert", "live")
WHATSAPP_MODES = ("off", "mock", "live")
WHATSAPP_AIS = ("fake", "sarvam")
# The wallet check's settings: env name -> (default, lowest, highest).
WALLET_SETTINGS = {"WALLET_FLOOR_RUPEES": (50, 0, 1_000_000), "WALLET_WARN_DAYS": (7, 1, 365),
                   "WALLET_URGENT_DAYS": (3, 0, 365), "WALLET_TOPUP_DAYS": (30, 1, 365),
                   "WALLET_STALE_DAYS": (30, 1, 365), "WALLET_RENEWAL_DAYS": (5, 0, 60)}
DEFAULT_DAILY_LIMIT = 50
DEFAULT_UNPAID_LIMIT = 15
MIN_SECRET_CHARS = 32
DEFAULT_URLS = {"production": "https://app.callvilo.tech", "development": "http://127.0.0.1:8090"}
DEFAULT_RECORDINGS = {"production": Path("/opt/trana/app/recordings"),
                      "development": Path(__file__).resolve().parent.parent / "recordings"}
DEFAULT_CLIPS = {"production": Path("/opt/callvilo-clips"),
                 "development": Path(__file__).resolve().parent.parent / "data" / "clips"}
GOOGLE_CLIENT_ID_RE = re.compile(r"[0-9]+-[0-9a-z]+\.apps\.googleusercontent\.com")
GOOGLE_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{20,100}")
RAZORPAY_KEY_ID_RE = re.compile(r"rzp_(test|live)_[A-Za-z0-9]{6,40}")
RAZORPAY_SECRET_RE = re.compile(r"[A-Za-z0-9]{16,64}")
RAZORPAY_WEBHOOK_SECRET_RE = re.compile(r"[\x21-\x7e]{12,200}")  # chosen by us: printable, no spaces


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class DashboardSettings:
    env: str
    database_url: str = field(repr=False)  # holds a password
    secret: bytes = field(repr=False)
    otp_sender: str
    cookie_secure: bool
    dashboard_url: str = DEFAULT_URLS["development"]
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    otp_allowlist: frozenset[str] = frozenset()
    recordings_dir: Path = DEFAULT_RECORDINGS["development"]
    recording_store: RecordingStore | None = None
    assistant: str = "fake"
    assistant_model: str = ""
    daily_limit: int = DEFAULT_DAILY_LIMIT
    daily_limit_unpaid: int = DEFAULT_UNPAID_LIMIT
    greeting_clips: str = "fake"
    clips_dir: Path = DEFAULT_CLIPS["development"]
    sarvam_api_key: str = field(default="", repr=False)
    cartesia_api_key: str = field(default="", repr=False)
    email_sender: str = "print"
    # CREDITS=1 in /opt/callvilo/dashboard.env (then restart the dashboard), set together with the
    # agent's CREDITS=1 in its .env (voice_agent/agent_db.py):
    # calls are charged and a business with no credit gets the busy line. Off, the dashboard does
    # not warn that callers hear a busy message, because they don't.
    credits_on: bool = False
    numbers_on: bool = False
    hire_v2: bool = False
    test_calls_on: bool = False
    runtime_tab: bool = False  # RUNTIME_TAB: the employee page's Runtime tab (dashboard/runtime.py)
    tools_tab: bool = False  # TOOLS_TAB: the Inventory view of the Tools & Actions tab (dashboard/tools.py)
    task_observe: bool = False  # TASK_OBSERVE: the loops note their passes (voice_agent/task_observe.py)
    call_deletion: bool = False  # CALL_DELETION: the dashboard's cleanup of deleted calls' recordings runs (dashboard/call_deletion.py)
    task_runs: bool = False  # TASK_RUNS: the workers' finished attempts are recorded for the business (dashboard/task_runs.py)
    runtime_fresh_s: int = 180  # RUNTIME_FRESH_S: no report for this long = "Agent not reporting"
    test_call_socket: str = ""
    number_requests_on: bool = False
    calls_out_on: bool = False
    campaigns_on: bool = False  # CAMPAIGNS: the Campaigns tab of Calls out (Phase 10a)
    campaign_calls_on: bool = False  # CAMPAIGN_CALLS: a campaign can be started, its calls queued (Phase 10c)
    outbound: str = "off"  # OUTBOUND: off, mock or live
    auto_release: str = "off"  # AUTO_RELEASE: off, alert (dry run) or live
    outbound_answer_url: str = field(default="", repr=False)  # has the agent's Vobiz secret in it
    outbound_max_live: int = 2
    vobiz_inventory: str = "mock"
    vobiz_api: str = "mock"
    vobiz_auth_id: str = ""
    vobiz_auth_token: str = field(default="", repr=False)
    vobiz_app_id: str = ""
    cartesia_admin_key: str = field(default="", repr=False)
    wallet_floor_rupees: int = 50
    wallet_warn_days: int = 7
    wallet_urgent_days: int = 3
    wallet_topup_days: int = 30
    wallet_stale_days: int = 30
    wallet_renewal_days: int = 5  # Vobiz card top-ups take 24-48 h to settle (15 Dec 2026)
    whatsapp: str = "off"  # WHATSAPP: off, mock or live
    whatsapp_ai: str = "fake"  # WHATSAPP_AI: fake or sarvam
    meta_app_id: str = ""
    meta_app_secret: str = field(default="", repr=False)
    whatsapp_verify_token: str = field(default="", repr=False)
    meta_config_id: str = ""
    alert_email: str = ""  # ALERT_EMAIL (or NUMBER_ALERT_EMAIL)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    email_from: str = ""
    legal: dict = field(default_factory=dict)  # name, address, contact, grievance, city: /privacy and /terms
    razorpay_key_id: str = ""
    razorpay_key_secret: str = field(default="", repr=False)
    razorpay_webhook_secret: str = field(default="", repr=False)
    pay_test_workspaces: frozenset = frozenset()  # PAY_TEST_WORKSPACES: may pay from ₹1 (trying Pay)

    @property
    def production(self) -> bool:
        return self.env == "production"

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def pay_on(self) -> bool:
        """The Pay button: Razorpay's keys are set."""
        return bool(self.razorpay_key_id and self.razorpay_key_secret)

    @property
    def google_redirect_uri(self) -> str:
        return self.dashboard_url + "/login/google/callback"


def load_dashboard_settings(environ: dict[str, str] | None = None) -> DashboardSettings:
    """The settings, or ConfigError saying what is missing. Never echoes a value."""
    e = os.environ if environ is None else environ
    env = (e.get("CALLVILO_ENV") or "production").strip()
    if env not in ENVIRONMENTS:
        raise ConfigError(f"CALLVILO_ENV must be one of {ENVIRONMENTS}")
    production = env == "production"
    database_url = (e.get("DATABASE_URL") or "").strip()
    if not database_url:
        raise ConfigError("DATABASE_URL is not set")
    secret = (e.get("CALLVILO_SECRET") or "").strip()
    if len(secret) < MIN_SECRET_CHARS:
        if production:
            raise ConfigError(f"CALLVILO_SECRET must be at least {MIN_SECRET_CHARS} characters in production")
        # A laptop: a fresh key per run. Codes and sessions do not outlive a restart, which is fine there.
        secret = secrets.token_hex(32)
        log.warning("CALLVILO_SECRET not set: using a throwaway key for this run (development only)")
    sender = (e.get("OTP_SENDER") or ("disabled" if production else "dev")).strip()
    if sender not in OTP_SENDERS:
        raise ConfigError(f"OTP_SENDER must be one of {OTP_SENDERS}")
    if sender == "dev" and production:
        raise ConfigError("OTP_SENDER=dev prints sign-in codes, so it is refused in production")
    allowlist = frozenset()
    if sender == "allowlist":
        entries = [x.strip() for x in (e.get("OTP_ALLOWLIST") or "").split(",") if x.strip()]
        bad = [x for x in entries if normalize_phone(x) is None]
        if bad:
            raise ConfigError(f"OTP_ALLOWLIST: not an Indian mobile number: {', '.join(bad)}")
        allowlist = frozenset(normalize_phone(x) for x in entries)
        if not allowlist:
            raise ConfigError("OTP_SENDER=allowlist needs at least one number in OTP_ALLOWLIST")
    secure = (e.get("COOKIE_SECURE") or ("1" if production else "0")).strip() == "1"
    if production and not secure:
        raise ConfigError("COOKIE_SECURE=0 is refused in production")
    url = (e.get("DASHBOARD_URL") or DEFAULT_URLS[env]).strip().rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?", url):
        raise ConfigError("DASHBOARD_URL must be a scheme and host, like https://app.callvilo.tech")
    if production and not url.startswith("https://"):
        raise ConfigError("DASHBOARD_URL must be https:// in production")
    google_id = (e.get("GOOGLE_CLIENT_ID") or "").strip()
    google_secret = (e.get("GOOGLE_CLIENT_SECRET") or "").strip()
    if bool(google_id) != bool(google_secret):
        raise ConfigError("set both GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, or neither")
    if google_id and not GOOGLE_CLIENT_ID_RE.fullmatch(google_id):
        raise ConfigError("GOOGLE_CLIENT_ID is not a Google OAuth client ID (…apps.googleusercontent.com)")
    if google_secret and not GOOGLE_SECRET_RE.fullmatch(google_secret):
        raise ConfigError("GOOGLE_CLIENT_SECRET does not look like a Google client secret")
    assistant = (e.get("ASSISTANT") or ("off" if production else "fake")).strip()
    if assistant not in ASSISTANTS:
        raise ConfigError(f"ASSISTANT must be one of {ASSISTANTS}")
    if assistant == "fake" and production:
        raise ConfigError("ASSISTANT=fake makes up drafts by fixed rules, so it is refused in production")
    sarvam_key = (e.get("SARVAM_API_KEY") or "").strip()
    if assistant == "sarvam" and not sarvam_key:
        raise ConfigError("ASSISTANT=sarvam needs SARVAM_API_KEY")
    clips = (e.get("GREETING_CLIPS") or ("off" if production else "fake")).strip()
    if clips not in CLIP_MAKERS:
        raise ConfigError(f"GREETING_CLIPS must be one of {CLIP_MAKERS}")
    if clips == "fake" and production:
        raise ConfigError("GREETING_CLIPS=fake records a tone instead of speech, so it is refused in production")
    if clips == "sarvam" and not sarvam_key:
        raise ConfigError("GREETING_CLIPS=sarvam needs SARVAM_API_KEY")
    email = (e.get("EMAIL_SENDER") or ("disabled" if production else "print")).strip()
    if email not in EMAIL_SENDERS:
        raise ConfigError(f"EMAIL_SENDER must be one of {EMAIL_SENDERS}")
    if email == "print" and production:
        raise ConfigError("EMAIL_SENDER=print writes owners' emails to the log instead of sending them, "
                          "so it is refused in production")
    smtp = {"smtp_host": (e.get("SMTP_HOST") or "").strip(), "smtp_user": (e.get("SMTP_USER") or "").strip(),
            "smtp_password": (e.get("SMTP_PASSWORD") or "").strip(), "email_from": (e.get("EMAIL_FROM") or "").strip()}
    port = (e.get("SMTP_PORT") or "587").strip()
    if port not in ("587", "465"):
        raise ConfigError("SMTP_PORT must be 587 (STARTTLS) or 465 (TLS): never a port that sends in the clear")
    smtp["smtp_port"] = int(port)
    if smtp["smtp_host"] and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+",
                                               smtp["smtp_host"]):
        raise ConfigError("SMTP_HOST is not a host name")
    if smtp["email_from"] and not ADDRESS_RE.fullmatch(smtp["email_from"]):
        raise ConfigError("EMAIL_FROM is not an email address")
    if email == "smtp":
        missing = [k.upper() for k in ("smtp_host", "smtp_user", "smtp_password", "email_from") if not smtp[k]]
        if missing:
            raise ConfigError(f"EMAIL_SENDER=smtp needs {', '.join(missing)} (./deploy.sh email-setup)")
    legal = {}
    examples = {"LEGAL_NAME": "Example Callvilo Pvt Ltd", "LEGAL_ADDRESS": "1 Example Road, Sampletown 500001",
                "CONTACT_EMAIL": "privacy@example.com", "GRIEVANCE_OFFICER": "Example Officer",
                "LEGAL_CITY": "Sampletown"}
    for name, key, limit in (("LEGAL_NAME", "name", 120), ("LEGAL_ADDRESS", "address", 300),
                             ("CONTACT_EMAIL", "contact", 200), ("GRIEVANCE_OFFICER", "grievance", 120),
                             ("LEGAL_CITY", "city", 60)):
        value = (e.get(name) or ("" if production else examples[name])).strip()
        if len(value) > limit or re.search(r"[\x00-\x1f\x7f<>\"'\\$`]", value):
            raise ConfigError(f"{name} must be one line of at most {limit} characters, without quotes, < > \\ $ or `")
        legal[key] = value
    if legal["contact"] and not ADDRESS_RE.fullmatch(legal["contact"]):
        raise ConfigError("CONTACT_EMAIL is not an email address")
    limits = {}
    for name, default in (("ASSISTANT_DAILY_LIMIT", DEFAULT_DAILY_LIMIT),
                          ("ASSISTANT_DAILY_LIMIT_UNPAID", DEFAULT_UNPAID_LIMIT)):
        value = (e.get(name) or str(default)).strip()
        if not value.isdigit() or not 1 <= int(value) <= 10000:
            raise ConfigError(f"{name} must be a whole number from 1 to 10000")
        limits[name] = int(value)
    hire_v2 = (e.get("HIRE_V2") or ("0" if production else "1")).strip()
    if hire_v2 not in ("0", "1"):
        raise ConfigError("HIRE_V2 must be 1 or 0")
    runtime_tab = (e.get("RUNTIME_TAB") or ("0" if production else "1")).strip()
    if runtime_tab not in ("0", "1"):
        raise ConfigError("RUNTIME_TAB must be 1 or 0")
    tools_tab = (e.get("TOOLS_TAB") or ("0" if production else "1")).strip()
    if tools_tab not in ("0", "1"):
        raise ConfigError("TOOLS_TAB must be 1 or 0")
    task_observe = (e.get("TASK_OBSERVE") or "0").strip()
    if task_observe not in ("0", "1"):
        raise ConfigError("TASK_OBSERVE must be 1 or 0")
    task_runs = (e.get("TASK_RUNS") or "0").strip()
    if task_runs not in ("0", "1"):
        raise ConfigError("TASK_RUNS must be 1 or 0")
    call_deletion = (e.get("CALL_DELETION") or "0").strip()
    if call_deletion not in ("0", "1"):
        raise ConfigError("CALL_DELETION must be 1 or 0")
    raw_fresh = (e.get("RUNTIME_FRESH_S") or "").strip()
    if raw_fresh and not (raw_fresh.isdigit() and 90 <= int(raw_fresh) <= 900):
        raise ConfigError("RUNTIME_FRESH_S must be a whole number of seconds from 90 to 900")
    test_calls = (e.get("TEST_CALLS") or ("0" if production else "1")).strip()
    if test_calls not in ("0", "1"):
        raise ConfigError("TEST_CALLS must be 1 or 0")
    number_requests = (e.get("NUMBER_REQUESTS") or ("0" if production else "1")).strip()
    if number_requests not in ("0", "1"):
        raise ConfigError("NUMBER_REQUESTS must be 1 or 0")
    calls_out = (e.get("CALLS_OUT") or ("0" if production else "1")).strip()
    if calls_out not in ("0", "1"):
        raise ConfigError("CALLS_OUT must be 1 or 0")
    campaigns_flag = (e.get("CAMPAIGNS") or ("0" if production else "1")).strip()
    if campaigns_flag not in ("0", "1"):
        raise ConfigError("CAMPAIGNS must be 1 or 0")
    campaign_calls = (e.get("CAMPAIGN_CALLS") or ("0" if production else "1")).strip()
    if campaign_calls not in ("0", "1"):
        raise ConfigError("CAMPAIGN_CALLS must be 1 or 0")
    socket = (e.get("TEST_CALL_SOCKET") or "").strip()
    if socket and not re.fullmatch(r"wss?://[A-Za-z0-9.:\[\]-]+/[A-Za-z0-9/_.-]*", socket):
        raise ConfigError("TEST_CALL_SOCKET must be a ws:// or wss:// URL, or empty")
    numbers = (e.get("NUMBERS") or ("0" if production else "1")).strip()
    if numbers not in ("0", "1"):
        raise ConfigError("NUMBERS must be 1 or 0")
    inventory = (e.get("VOBIZ_INVENTORY") or "mock").strip()
    if inventory not in VOBIZ_INVENTORIES:
        raise ConfigError(f"VOBIZ_INVENTORY must be one of {VOBIZ_INVENTORIES}")
    vobiz_api = (e.get("VOBIZ_API") or "mock").strip()
    if vobiz_api not in VOBIZ_APIS:
        raise ConfigError(f"VOBIZ_API must be one of {VOBIZ_APIS}")
    auth_id = (e.get("VOBIZ_AUTH_ID") or "").strip()
    auth_token = (e.get("VOBIZ_AUTH_TOKEN") or "").strip()
    if auth_id and not AUTH_ID_RE.fullmatch(auth_id):
        raise ConfigError("VOBIZ_AUTH_ID is not a Vobiz master Auth ID (MA_…)")
    if auth_token and not TOKEN_RE.fullmatch(auth_token):
        raise ConfigError("VOBIZ_AUTH_TOKEN does not look like a Vobiz Auth Token")
    if inventory == "live" and not (auth_id and auth_token):
        raise ConfigError("VOBIZ_INVENTORY=live needs VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN (./deploy.sh vobiz-key)")
    cartesia_admin_key = (e.get("CARTESIA_ADMIN_API_KEY") or "").strip()
    if cartesia_admin_key and not re.fullmatch(r"sk_car_admin_[A-Za-z0-9_.~+/=-]{8,200}", cartesia_admin_key):
        raise ConfigError("CARTESIA_ADMIN_API_KEY is not a Cartesia admin key (sk_car_admin_…)")
    app_id = (e.get("VOBIZ_APP_ID") or "").strip()
    if app_id and not APP_ID_RE.fullmatch(app_id):
        raise ConfigError("VOBIZ_APP_ID does not look like a Vobiz Application ID")
    if vobiz_api == "live" and inventory != "live":
        raise ConfigError("VOBIZ_API=live needs VOBIZ_INVENTORY=live: numbers bought must be real ones")
    if vobiz_api == "live" and not app_id:
        raise ConfigError("VOBIZ_API=live needs VOBIZ_APP_ID (./deploy.sh vobiz-app)")
    outbound = (e.get("OUTBOUND") or "off").strip()
    if outbound not in OUTBOUND_MODES:
        raise ConfigError(f"OUTBOUND must be one of {OUTBOUND_MODES}")
    answer_url = (e.get("OUTBOUND_ANSWER_URL") or "").strip()
    if answer_url and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?/vobiz/answer/[A-Za-z0-9_\-]{16,200}", answer_url):
        raise ConfigError("OUTBOUND_ANSWER_URL must be the agent's https://<host>/vobiz/answer/<secret> (./deploy.sh outbound-url)")
    max_live = (e.get("OUTBOUND_MAX_LIVE") or "2").strip()
    if not max_live.isdigit() or not 1 <= int(max_live) <= 10:
        raise ConfigError("OUTBOUND_MAX_LIVE must be a whole number from 1 to 10")
    if outbound == "mock" and production:
        raise ConfigError("OUTBOUND=mock is for a laptop: in production it would mark real callbacks as tried")
    if outbound == "live":
        missing = [what for what, ok in (("the Vobiz keys (./deploy.sh vobiz-key)", auth_id and auth_token),
                                         ("OUTBOUND_ANSWER_URL (./deploy.sh outbound-url)", answer_url),
                                         ("CREDITS=1 (calls are charged)", (e.get("CREDITS") or "").strip() == "1"))
                   if not ok]
        if missing:
            raise ConfigError("OUTBOUND=live needs " + ", ".join(missing))
    auto_release = (e.get("AUTO_RELEASE") or "off").strip()
    if auto_release not in AUTO_RELEASE_MODES:
        raise ConfigError(f"AUTO_RELEASE must be one of {AUTO_RELEASE_MODES}")
    if auto_release != "off" and (e.get("CREDITS") or "").strip() != "1":
        raise ConfigError(f"AUTO_RELEASE={auto_release} needs CREDITS=1: without charging no rent is ever unpaid")
    if auto_release == "live" and vobiz_api != "live" and production:
        raise ConfigError("AUTO_RELEASE=live needs VOBIZ_API=live: releases go to Vobiz")
    wallet = {}
    for name, (default, low, high) in WALLET_SETTINGS.items():
        value = (e.get(name) or str(default)).strip()
        if not value.isdigit() or not low <= int(value) <= high:
            raise ConfigError(f"{name} must be a whole number from {low} to {high}")
        wallet[name.lower()] = int(value)
    whatsapp = (e.get("WHATSAPP") or ("off" if production else "mock")).strip()
    if whatsapp not in WHATSAPP_MODES:
        raise ConfigError(f"WHATSAPP must be one of {WHATSAPP_MODES}")
    if whatsapp == "mock" and production:
        raise ConfigError("WHATSAPP=mock fakes Meta and sends nothing, so it is refused in production")
    whatsapp_ai = (e.get("WHATSAPP_AI") or ("sarvam" if production else "fake")).strip()
    if whatsapp_ai not in WHATSAPP_AIS:
        raise ConfigError(f"WHATSAPP_AI must be one of {WHATSAPP_AIS}")
    if whatsapp != "off" and whatsapp_ai == "fake" and production:
        raise ConfigError("WHATSAPP_AI=fake sends test replies to customers, so it is refused in production")
    if whatsapp != "off" and whatsapp_ai == "sarvam" and not sarvam_key:
        raise ConfigError("WHATSAPP_AI=sarvam needs SARVAM_API_KEY (./deploy.sh sarvam-key)")
    meta = {"meta_app_id": (e.get("META_APP_ID") or "").strip(),
            "meta_app_secret": (e.get("META_APP_SECRET") or "").strip(),
            "whatsapp_verify_token": (e.get("WHATSAPP_VERIFY_TOKEN") or "").strip(),
            "meta_config_id": (e.get("META_CONFIG_ID") or "").strip()}
    for name, pattern in (("META_APP_ID", r"[0-9]{5,30}"), ("META_APP_SECRET", r"[A-Za-z0-9]{16,100}"),
                          ("WHATSAPP_VERIFY_TOKEN", r"[A-Za-z0-9_-]{16,200}"), ("META_CONFIG_ID", r"[0-9]{5,30}")):
        if meta[name.lower()] and not re.fullmatch(pattern, meta[name.lower()]):
            raise ConfigError(f"{name} does not look right (./deploy.sh whatsapp-app)")
    if whatsapp == "live":
        missing = [n for n in ("META_APP_ID", "META_APP_SECRET", "WHATSAPP_VERIFY_TOKEN") if not meta[n.lower()]]
        if missing:
            raise ConfigError(f"WHATSAPP=live needs {', '.join(missing)} (./deploy.sh whatsapp-app)")
    alert_email = (e.get("ALERT_EMAIL") or e.get("NUMBER_ALERT_EMAIL") or "").strip()
    if alert_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", alert_email):
        raise ConfigError("ALERT_EMAIL is not an email address")
    razorpay_id = (e.get("RAZORPAY_KEY_ID") or "").strip()
    razorpay_secret = (e.get("RAZORPAY_KEY_SECRET") or "").strip()
    if bool(razorpay_id) != bool(razorpay_secret):
        raise ConfigError("RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET go together: set both, or neither")
    if razorpay_id and not RAZORPAY_KEY_ID_RE.fullmatch(razorpay_id):
        raise ConfigError("RAZORPAY_KEY_ID is not a Razorpay key id (rzp_test_… or rzp_live_…)")
    if razorpay_secret and not RAZORPAY_SECRET_RE.fullmatch(razorpay_secret):
        raise ConfigError("RAZORPAY_KEY_SECRET does not look like a Razorpay key secret")
    if production and razorpay_id.startswith("rzp_test_"):
        raise ConfigError("RAZORPAY_KEY_ID is a test key: test payments would add real credits in production")
    razorpay_hook = (e.get("RAZORPAY_WEBHOOK_SECRET") or "").strip()
    if razorpay_hook and not razorpay_id:
        raise ConfigError("RAZORPAY_WEBHOOK_SECRET needs RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET")
    if razorpay_hook and not RAZORPAY_WEBHOOK_SECRET_RE.fullmatch(razorpay_hook):
        raise ConfigError("RAZORPAY_WEBHOOK_SECRET must be 12 to 200 printable characters, no spaces")
    pay_tests = frozenset(x.strip().lower() for x in (e.get("PAY_TEST_WORKSPACES") or "").split(",") if x.strip())
    for x in pay_tests:
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", x):
            raise ConfigError(f"PAY_TEST_WORKSPACES: {x!r} is not a workspace id")
    return DashboardSettings(env=env, database_url=database_url, secret=secret.encode(),
                             otp_sender=sender, cookie_secure=secure, dashboard_url=url,
                             google_client_id=google_id, google_client_secret=google_secret,
                             otp_allowlist=allowlist,
                             recordings_dir=Path((e.get("RECORDINGS_DIR") or "").strip() or DEFAULT_RECORDINGS[env]),
                             recording_store=load_store(e),
                             assistant=assistant, assistant_model=(e.get("ASSISTANT_MODEL") or "").strip(),
                             daily_limit=limits["ASSISTANT_DAILY_LIMIT"],
                             daily_limit_unpaid=limits["ASSISTANT_DAILY_LIMIT_UNPAID"], greeting_clips=clips,
                             clips_dir=Path((e.get("CLIPS_DIR") or "").strip() or DEFAULT_CLIPS[env]),
                             sarvam_api_key=sarvam_key,
                             cartesia_api_key=(e.get("CARTESIA_API_KEY") or "").strip(), email_sender=email,
                             credits_on=(e.get("CREDITS") or "").strip() == "1",
                             numbers_on=numbers == "1", hire_v2=hire_v2 == "1",
                             test_calls_on=test_calls == "1", test_call_socket=socket,
                             runtime_tab=runtime_tab == "1", tools_tab=tools_tab == "1", task_observe=task_observe == "1", task_runs=task_runs == "1", call_deletion=call_deletion == "1", runtime_fresh_s=int(raw_fresh) if raw_fresh else 180,
                             number_requests_on=number_requests == "1",
                             calls_out_on=calls_out == "1", campaigns_on=campaigns_flag == "1",
                             campaign_calls_on=campaigns_flag == "1" and campaign_calls == "1", outbound=outbound, auto_release=auto_release, outbound_answer_url=answer_url,
                             outbound_max_live=int(max_live), vobiz_inventory=inventory, vobiz_api=vobiz_api,
                             vobiz_auth_id=auth_id, vobiz_auth_token=auth_token, vobiz_app_id=app_id,
                             cartesia_admin_key=cartesia_admin_key,
                             **wallet,
                             whatsapp=whatsapp, whatsapp_ai=whatsapp_ai, **meta,
                             alert_email=alert_email, legal=legal, **smtp,
                             razorpay_key_id=razorpay_id, razorpay_key_secret=razorpay_secret,
                             razorpay_webhook_secret=razorpay_hook, pay_test_workspaces=pay_tests)
