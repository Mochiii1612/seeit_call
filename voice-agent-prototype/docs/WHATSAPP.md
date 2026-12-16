# WhatsApp AI chat: setup and how it works

Official Meta WhatsApp Cloud API only (Graph v27.0). Code: `dashboard/whatsapp*.py`, migration 0038,
tests in `test_whatsapp.py`. Off in production until `./deploy.sh whatsapp live`.

## What a business gets

- **Chats page** (`/whatsapp`): every customer chat on its connected numbers, newest first, with unread counts.
- **A chat** (`/whatsapp/chats/{id}`): the thread, the AI's state (answering, paused, window closed, opted
  out), and three actions for owners and managers: **Reply** (pauses the AI 12 h), **Take over** (AI off in
  this chat until handed back) and **Hand back**. Viewers only read.
- **The AI** answers as the employee chosen for the number, with that employee's prompt and facts, in chat
  style. It knows the booking diary, hears voice notes (Sarvam speech-to-text, 30 s at most), and says it
  is an AI when asked. When the customer asks for a person or complains, it says someone will reply and
  hands the chat to the team (an alert is sent).
- **Leads:** 10 minutes after a customer's last message, the chat becomes or updates a lead (name, need,
  summary), shown on Leads with a WhatsApp chip that opens the chat.
- **STOP** stops the AI in that chat (one confirmation is sent); **START** resumes it.
- **Coexistence:** a business keeps using the WhatsApp Business app on the same number. Whatever it types
  in the app pauses the AI in that chat for 12 h; the last 6 months of chats are copied in once.

## Limits built in

- Replies only inside Meta's 24-hour window after the customer's last message (no templates yet).
- At most 20 AI replies an hour per chat (then paused an hour) and 500 a day per workspace.
- A failed model call is retried every 30 s for 3 minutes, then left for the team.
- Photos and documents are recorded but not downloaded or read.
- AI replies are not charged to the business yet (pricing is the next step). Each reply costs us one
  Sarvam model call, and a voice note one speech-to-text call.
- WhatsApp leads can't yet be edited or marked done from the lead page (those actions are for call leads).

## Setup, once (the user)

### 1. A Meta app

1. developers.facebook.com > My Apps > Create app, use case **Connect with customers through WhatsApp**,
   linked to Callvilo's Meta Business portfolio.
2. App Dashboard > WhatsApp > API Setup gives a **test number**. Add your own phone there as a recipient.
3. Add the product **Facebook Login for Business**. In Settings > Client OAuth settings set to Yes:
   Client OAuth login, Web OAuth login, Enforce HTTPS, Embedded Browser OAuth Login, use Strict Mode for
   redirect URIs, Login with the JavaScript SDK. Add `app.callvilo.tech` to **Allowed domains**.
4. Facebook Login for Business > Configurations > **Create from template** > "WhatsApp Embedded Signup
   Configuration With 60 Expiration Token". Note its **configuration ID**.

### 2. Tell the server

```
./deploy.sh whatsapp-app      # App ID, App secret (hidden), configuration ID; prints the webhook URL and verify token
./deploy.sh whatsapp live     # asks y/N; needs the Sarvam key already set
```

### 3. The webhook

App Dashboard > WhatsApp > Configuration > Webhook: Callback URL
`https://app.callvilo.tech/whatsapp/webhook` and the verify token `whatsapp-app` printed. Then subscribe
these fields: `messages`, `account_update`, `smb_message_echoes`, `history`, `smb_app_state_sync`.

### 4. Connect the test number to your own workspace

The temporary token on API Setup lasts only hours, so make a lasting one:

1. Business settings > System users > Add (role Admin).
2. Assign assets: the app (Manage app) and the WhatsApp account.
3. Generate token: pick the app and the permissions `business_management`, `whatsapp_business_management`
   and `whatsapp_business_messaging`.

Then:

```
./deploy.sh whatsapp-connect  # owner email, employee, Phone number ID, WhatsApp Business Account ID, token (hidden)
```

The number arrives with the AI **off**. Turn it on from the number's page in the dashboard, then message the
test number from your own phone.

### 5. Before real businesses connect their own numbers (Meta's process, weeks)

Embedded Signup (the **Connect WhatsApp** button on `/whatsapp/connect`) works for real customers only
after Meta has:

- verified the business (Business verification),
- approved the app for **advanced access** to `whatsapp_business_management` and
  `whatsapp_business_messaging` (App Review),
- accepted Callvilo as a **Tech Provider**.

Until then only people with a role on the app can finish the flow. Each business adds its own payment
method to its WhatsApp account; Meta bills it directly for template messages.

## How it runs (for whoever changes it)

- **Webhook** (`whatsapp_web.py`): every POST is checked against `X-Hub-Signature-256` (HMAC-SHA256 under
  the app secret), then `whatsapp.ingest()` stores it. Meta retries for 7 days, so messages are unique on
  `wamid`.
- **Routing:** `whatsapp_route()` (SECURITY DEFINER) finds the workspace from `phone_number_id`; tables are
  under RLS like the rest.
- **Worker** (`whatsapp_brain.py`, a task in the dashboard): every second it claims chats whose reply is
  due (3 s after the last message, so bursts get one answer), every 30 s chats whose lead is due.
  `whatsapp_claim()` uses `FOR UPDATE SKIP LOCKED`, and a claim older than 2 minutes is free again.
- **Customers** are keyed by Meta's business-scoped user id (BSUID); the phone may be missing.
- **Tokens:** each number's business token and PIN are sealed with AES-GCM, bound to the workspace id.
- **Switches:** `WHATSAPP=off|mock|live` (mock is refused in production), `WHATSAPP_AI=sarvam|fake`.
