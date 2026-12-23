// Embedded Signup (Meta's, v4): the owner connects their WhatsApp number from /whatsapp/connect.
// Meta's documentation (embedded-signup/implementation, read 15 Dec 2026): FB.login with our configuration
// gives a code (good for 5 minutes), and a message event of type WA_EMBEDDED_SIGNUP gives the number's ids.
// Both go to /whatsapp/connect, which finishes it on the server (dashboard/whatsapp.py connect). Nothing
// here sees a token.
(function () {
  "use strict";
  var box = document.getElementById("wa-connect");
  if (!box) return;
  var status = document.getElementById("wa-connect-status");
  var buttons = box.querySelectorAll("[data-wa-launch]");
  var code = null, session = null, sent = false;

  function say(text, tone) {
    status.textContent = text;
    status.className = "alert " + (tone === "error" ? "alert-error" : tone === "ok" ? "alert-notice" : "alert-pending");
    status.hidden = false;
  }

  function busy(on) {
    buttons.forEach(function (b) { b.disabled = on; });
  }

  function finish() {
    if (sent || !code || !session) return;
    sent = true;
    say("Connecting your number… this takes a few seconds.");
    var body = new URLSearchParams({
      csrf: box.dataset.csrf, code: code, phone_number_id: session.phone_number_id || "",
      waba_id: session.waba_id || "", coexistence: session.coexistence ? "1" : "0"
    });
    fetch("/whatsapp/connect", {method: "POST", body: body, credentials: "same-origin",
                                headers: {"Content-Type": "application/x-www-form-urlencoded"}})
      .then(function (r) { return r.json().catch(function () { return {ok: false, error: "The server didn't answer."}; }); })
      .then(function (answer) {
        if (answer.ok) {
          say("Connected. Taking you to WhatsApp…", "ok");
          window.location.assign("/whatsapp?done=connected");
        } else {
          sent = false; code = null; session = null; busy(false);
          say(answer.error || "That didn't work. Please try again.", "error");
        }
      })
      .catch(function () {
        sent = false; code = null; session = null; busy(false);
        say("We couldn't reach Callvilo. Check your connection and try again.", "error");
      });
  }

  window.addEventListener("message", function (event) {
    var host;
    try { host = new URL(event.origin).hostname; } catch (e) { return; }
    if (host !== "facebook.com" && !/\.facebook\.com$/.test(host)) return;
    var data;
    try { data = typeof event.data === "string" ? JSON.parse(event.data) : event.data; } catch (e) { return; }
    if (!data || data.type !== "WA_EMBEDDED_SIGNUP") return;
    if (data.event === "FINISH" || data.event === "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING") {
      var d = data.data || {};
      session = {phone_number_id: String(d.phone_number_id || ""), waba_id: String(d.waba_id || ""),
                 coexistence: data.event === "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING"};
      finish();
    } else if (data.event === "CANCEL") {
      busy(false);
      say("Connecting was stopped before the end. You can start again whenever you're ready.");
    } else if (data.event === "ERROR") {
      busy(false);
      say("Meta reported a problem: " + String((data.data || {}).error_message || "unknown") + ".", "error");
    }
  });

  window.fbAsyncInit = function () {
    FB.init({appId: box.dataset.appId, autoLogAppEvents: true, xfbml: false, version: box.dataset.version});
    busy(false);
  };

  buttons.forEach(function (button) {
    button.addEventListener("click", function () {
      if (typeof FB === "undefined") {
        say("Meta's sign-in hasn't loaded. Check that nothing is blocking facebook.com, then reload.", "error");
        return;
      }
      busy(true);
      code = null; session = null; sent = false;
      var extras = {setup: {}};
      if (button.dataset.waLaunch === "app") {
        extras.featureType = "whatsapp_business_app_onboarding";
        extras.sessionInfoVersion = "3";
      }
      FB.login(function (response) {
        if (response && response.authResponse && response.authResponse.code) {
          code = response.authResponse.code;
          finish();
          // "Continue as ..." with previous settings skips Meta's WhatsApp steps: a code comes back but no
          // number (23 Dec 2026). Say so instead of waiting for ever.
          setTimeout(function () {
            if (!session && !sent) {
              code = null; busy(false);
              say("Meta closed without choosing a WhatsApp number. Click the button again and, in Meta's " +
                  "window, choose \u201cEdit settings\u201d (not \u201cContinue as \u2026\u201d) to pick your number.", "error");
            }
          }, 8000);
        } else {
          busy(false);
          if (!session) say("Connecting was stopped before the end. You can start again whenever you're ready.");
        }
      }, {config_id: box.dataset.configId, response_type: "code", override_default_response_type: true, extras: extras});
    });
  });

  var sdk = document.createElement("script");
  sdk.src = "https://connect.facebook.net/en_US/sdk.js";
  sdk.async = true; sdk.defer = true; sdk.crossOrigin = "anonymous";
  document.head.appendChild(sdk);
})();
