"""The Callvilo customer dashboard (app.callvilo.tech): its own process (dashboard_app.py,
the callvilo-dashboard service on 127.0.0.1:8090), separate from the phone agent, so deploying
or restarting it never touches a call.

    config.py     settings from the environment
    db.py         the Postgres pool; every workspace query names its workspace
    migrate.py    dashboard/migrations/*.sql, applied once each
    auth.py       sign-in by phone OTP, sessions
    otp.py        who sends the codes (a dev sender prints them; the real one comes later)
    web.py        the pages
    seed.py       the Example Solar workspace
"""
