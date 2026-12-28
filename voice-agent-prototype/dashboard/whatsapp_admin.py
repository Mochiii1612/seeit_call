"""Connects a WhatsApp number to a workspace by hand, for the numbers Embedded Signup doesn't cover yet: Meta's
own test number while our app is in development, or a business we set up ourselves. Run on the server by
./deploy.sh whatsapp-connect, as the postgres user with the dashboard's settings (CALLVILO_SECRET seals the
token, WHATSAPP says whether Meta is real), with everything it needs on stdin, never on a command line:

    printf '%s\\n' owner@example.com | ... python -m dashboard.whatsapp_admin list
    printf '%s\\n' owner@example.com Swathi <phone number id> <WABA id> <token> | ... python -m dashboard.whatsapp_admin connect

list prints the owner's workspaces and their employees, and any WhatsApp numbers they have. connect checks
the token with Meta (GET the number's details: free, nothing sent to anyone), subscribes our app to the
account's webhooks (POST subscribed_apps: free), and keeps the number, its token sealed, on that workspace
with that employee answering. AI replies stay off: the owner turns them on from the WhatsApp page. It
refuses, changing nothing, when the address owns no workspace, the employee isn't one of theirs, the ids
or the token don't look right, Meta refuses the token, or the number is on another workspace.
WHATSAPP_ADMIN_DATABASE_URL, default the local socket, is a superuser.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import psycopg
from psycopg.rows import dict_row

from dashboard.assign_number import Refused, owned_employees, pick
from dashboard.config import load_dashboard_settings
from dashboard import whatsapp
from dashboard.whatsapp_api import ID_RE, TOKEN_RE, MetaError, make_graph, seal


def lines(n: int) -> list[str]:
    got = [sys.stdin.readline().strip() for _ in range(n)]
    return got


def listing(conn, email: str) -> None:
    rows = owned_employees(conn, email)
    if not rows:
        raise Refused("that address owns no workspace with an employee")
    for r in rows:
        live = f"live v{r['live_n']}" if r["live_n"] and r["status"] == "live" else r["status"]
        print(f"  {r['workspace']}: {r['name']} ({str(r['id'])[:8]}, {live})")
    numbers = conn.execute(
        "SELECT w.name AS workspace, n.display_number, n.phone_number_id, n.status, n.ai_on FROM whatsapp_numbers n"
        " JOIN workspaces w ON w.id = n.workspace_id WHERE n.workspace_id = ANY(%s)",
        (list({r["workspace_id"] for r in rows}),)).fetchall()
    for n in numbers:
        print(f"  WhatsApp on {n['workspace']}: {whatsapp.shown_number(n['display_number']) or '?'} (id {n['phone_number_id']}), {n['status']},"
              f" AI {'on' if n['ai_on'] else 'off'}")
    if not numbers:
        print("  no WhatsApp number yet")


async def check_with_meta(settings, token: str, phone_number_id: str, waba_id: str) -> dict:
    graph = make_graph(settings)
    details = await graph.phone_details(token, phone_number_id)
    await graph.subscribe(token, waba_id)
    return details


def connect(conn, settings, email: str, employee_ref: str, phone_number_id: str, waba_id: str, token: str) -> str:
    if not (ID_RE.fullmatch(phone_number_id) and ID_RE.fullmatch(waba_id)):
        raise Refused("the phone number id and the WhatsApp Business Account id are long numbers, from Meta's"
                      " App Dashboard > WhatsApp > API Setup")
    if not TOKEN_RE.fullmatch(token):
        raise Refused(f"that is not a Meta access token ({len(token)} characters; letters and digits only)")
    employee = pick(owned_employees(conn, email), employee_ref)
    taken = conn.execute("SELECT workspace_id FROM whatsapp_numbers WHERE phone_number_id = %s", (phone_number_id,)).fetchone()
    if taken and taken["workspace_id"] != employee["workspace_id"]:
        raise Refused("that number is already on another workspace")
    try:
        details = asyncio.run(check_with_meta(settings, token, phone_number_id, waba_id))
    except MetaError as exc:
        raise Refused(f"Meta said no: {exc}") from None
    ws = employee["workspace_id"]
    with conn.transaction():
        conn.execute(
            "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, display_number, verified_name, token,"
            " connected_via, employee_id) VALUES (%s, %s, %s, %s, %s, %s, 'admin', %s)"
            " ON CONFLICT (phone_number_id) DO UPDATE SET waba_id = EXCLUDED.waba_id, display_number = EXCLUDED.display_number,"
            " verified_name = EXCLUDED.verified_name, token = EXCLUDED.token, status = 'connected', status_note = '',"
            " employee_id = EXCLUDED.employee_id",
            (ws, phone_number_id, waba_id, details["display_number"], details["verified_name"],
             seal(settings.secret, ws, token), employee["id"]))
        conn.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after) VALUES (%s, 'Callvilo',"
                     " 'whatsapp.connected', %s, %s)",
                     (ws, f"WhatsApp {whatsapp.shown_number(details['display_number']) or phone_number_id}", f"connected by Callvilo, {employee['name']} answers"))
    return (f"  connected: {whatsapp.shown_number(details['display_number']) or '?'} ({details['verified_name'] or 'no name yet'}) on "
            f"{employee['workspace']}, {employee['name']} answers. AI replies are off: the owner turns them on from the"
            " WhatsApp page.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("list", "connect"))
    step = parser.parse_args().step
    try:
        settings = load_dashboard_settings()
    except Exception as exc:  # noqa: BLE001
        print(f"  the dashboard's settings can't be read: {exc}", file=sys.stderr)
        return 1
    if settings.whatsapp == "off":
        print("  WHATSAPP is off on this server: run ./deploy.sh whatsapp live first", file=sys.stderr)
        return 1
    url = os.getenv("WHATSAPP_ADMIN_DATABASE_URL", "postgresql:///callvilo")
    try:
        with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
            if step == "list":
                listing(conn, lines(1)[0])
            else:
                email, employee, phone_id, waba, token = lines(5)
                print(connect(conn, settings, email, employee, phone_id, waba, token))
    except Refused as exc:
        print(f"  not connected: {exc}; nothing changed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
