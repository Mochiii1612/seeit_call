# Meta App Review for the Callvilo app (Tech Provider)

What Meta needs before businesses can connect their own WhatsApp numbers through **Connect WhatsApp**
(Embedded Signup). Business verification was approved on 21 Dec 2026; the app settings (icon, privacy
policy, terms, data-deletion URL, category) were filled in on 23 Dec 2026.

App: Callvilo, ID 1167282855715585. Test number +1 555 649 8501 (phone number ID 1572258279295159),
WhatsApp Business account 29453091774363364.

Two screen recordings, one per permission, then **Begin App Review** on the app's
*Become Tech Provider* page. On Ubuntu, Ctrl+Shift+Alt+R starts and stops a screen recording
(saved in ~/Videos).

## Video 1: whatsapp_business_messaging

Meta wants to see a message sent **from Callvilo** arriving in **WhatsApp**.

Before recording: from the phone that is a test recipient (+91 79953 27940 or +91 81255 86960), send any
message to the test number +1 555 649 8501, so its 24-hour reply window is open.

1. Put two windows side by side: app.callvilo.tech > WhatsApp > the chat with that phone, and
   WhatsApp Web (web.whatsapp.com) signed in on that phone, open on the "+1 555 649 8501" chat.
2. Start recording. Show the dashboard's address bar (app.callvilo.tech) for a second.
3. In the dashboard chat, type a reply, for example "Hello from Callvilo. Your site survey is booked
   for tomorrow at 11 am.", and press Send.
4. Show the same message arriving in WhatsApp Web.
5. Optional: from WhatsApp, send "what are your timings?" and show the AI employee's reply arriving.
6. Stop recording. 30 to 60 seconds is enough.

## Video 2: whatsapp_business_management

Meta wants an API call that manages the WhatsApp account: creating a message template.

1. Open https://developers.facebook.com/tools/explorer/ . Choose the app **Callvilo**, then
   "Get User Access Token" with the permissions `whatsapp_business_management` and
   `whatsapp_business_messaging`.
2. Start recording.
3. Set the method to **POST** and the path to `29453091774363364/message_templates`.
4. Body (JSON):

```json
{
  "name": "callvilo_booking_confirmed",
  "language": "en",
  "category": "UTILITY",
  "components": [
    {"type": "BODY",
     "text": "Hi {{1}}, your visit with {{2}} is booked for {{3}}. Reply here if you need to change it.",
     "example": {"body_text": [["Ravi", "Power Astra Solar", "24 Dec, 11:00 AM"]]}}
  ]
}
```

5. Submit and show the reply (`id`, `status`).
6. Open WhatsApp Manager > Message templates (business.facebook.com/wa/manage/message-templates)
   and show `callvilo_booking_confirmed` in the list.
7. Stop recording.

## What to write in App Review

**whatsapp_business_messaging**

> Callvilo gives small businesses in India an AI employee that answers their customers on phone calls
> and WhatsApp. A business connects its own WhatsApp Business number to Callvilo with Embedded Signup.
> When a customer messages the business, Callvilo receives the message through the webhook, and the
> business's AI employee (or its team, from the Callvilo dashboard) replies within WhatsApp's 24-hour
> customer service window using this permission. Typical replies answer questions about the business's
> services, hours and prices, and book call-backs or visits. A customer who sends STOP gets no further
> AI replies, and a customer who asks for a person is handed to the business's team. The video shows a
> reply sent from the Callvilo dashboard arriving in WhatsApp.

**whatsapp_business_management**

> Callvilo is a Tech Provider: businesses connect their WhatsApp Business accounts to Callvilo with
> Embedded Signup. Callvilo uses this permission to read the connected account and its phone number,
> subscribe the account to Callvilo's webhook so messages reach the business's dashboard, and manage the
> account's message templates (for example booking confirmations and reminders the business sends
> to customers who agreed to them). The video shows Callvilo's app creating a message template through the
> API, and the template appearing in WhatsApp Manager.

## After approval

- The **Connect my WhatsApp Business app** button on app.callvilo.tech/whatsapp/connect works for any
  business, including numbers that keep using the WhatsApp Business app (coexistence).
- Choose **Edit settings**, not "Continue as ...", in Meta's window if it offers the previous settings.
