"""The numbers admin, in a terminal, until the Phase 5b admin area has a page for it (docs/HANDOFF.md).
Run on the server by ./deploy.sh numbers-admin, as the postgres user (it reads every workspace), with
the dashboard's settings (its Vobiz keys), what it needs on stdin:

    list                    our Vobiz wallet (and what a purchase must leave in it: the floor plus our
                            numbers' renewals due soon, dashboard/wallets.py), every number and its workspace,
                            employee, rent and Vobiz's view of it (Application, release fee, next billing date: saved
                            on the number), numbers on Vobiz that Callvilo doesn't have, and orders that
                            are not finished (or refunded in the last 7 days)
    recheck   <order>       carries an order on: a 'held' one goes back to the wallet check (wallet) or is
                            checked against our number list (unclear); 'bought' is attached again
    refund    <order>       gives the credits back for a held order, after checking our number list on
                            Vobiz: refused if the number is ours (recheck it instead)
    requests                the open "Ask us to connect a number" requests (hire flow v2, part 7d), oldest
                            first: workspace, its owner's email, employee, note, how long it has waited.
                            Connect one with ./deploy.sh assign-number; the request then closes by itself
    release   <e164> yes    releases a number back to Vobiz (standard: cancellable for 24 h; Vobiz charges
                            a release fee) and takes it off its workspace. Needs the live writer, or mock
                            off production

An order is named by the start of its id (8 characters or more). ADMIN_DATABASE_URL, default the local
socket, is a superuser.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta

from dashboard import number_buy, number_requests, numbers, wallets
from dashboard.config import ConfigError, load_dashboard_settings
from dashboard.db import Database
from dashboard.vobiz_api import E164_RE, VobizError, make_vobiz
from voice_agent.agent_db import e164 as to_e164
from voice_agent.pricing import rupees


class Refused(Exception):
    pass


async def say(text: str) -> None:
    print(f"  ALERT: {text}")


async def _find_order(db: Database, ref: str) -> dict:
    ref = ref.strip().lower()
    if len(ref) < 8:
        raise Refused("give at least the first 8 characters of the order's id")
    async with db.identity() as q:
        rows = await q.all("SELECT o.*, w.name AS workspace FROM number_orders o JOIN workspaces w ON w.id = o.workspace_id"
                           " WHERE o.id::text LIKE %(ref)s", ref=ref + "%")
    if len(rows) != 1:
        raise Refused(f"{len(rows)} orders start with {ref}")
    return rows[0]


def print_requests(rows: list[dict], now: datetime) -> None:
    """The open requests for a number, oldest first."""
    if not rows:
        print("  no open requests for a number")
        return
    print(f"  {len(rows)} open request(s) for a number, oldest first:")
    for r in rows:
        hours = (now - r["created_at"]).total_seconds() / 3600
        waited = f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} days"
        state = "hired" if r["hired"] and r["status"] == "live" else "paused" if r["hired"] else "not hired yet"
        print(f"    {r['workspace']} (owner {r['owner_email'] or 'no email'}): {r['employee']} "
              f"{str(r['employee_id'])[:8]}, {state}, waiting {waited}"
              + (f'\n      note: "{r["note"]}"' if r["note"] else ""))
    print("  connect one: ./deploy.sh assign-number (it needs the employee hired); the request then closes itself")


async def list_all(db: Database, vobiz, settings, price) -> None:
    try:
        wallet = await vobiz.reader.wallet()
        rules = vobiz.wallet_rules
        print(f"  Vobiz wallet ({vobiz.inventory_mode}): ₹{wallet.available} {wallet.currency}"
              f"{'   UNDER THE FLOOR (₹' + str(rules.floor_rupees) + ')' if wallet.available < rules.floor_rupees else ''}")
        due = wallets.renewals_of(await vobiz.reader.owned_numbers(), 1 + (price.gst_percent if price else 18) / 100)
        keep = wallets.purchase_floor(rules, due, datetime.now(wallets.INDIA).date())
        spare = max(wallet.available - keep, 0)
        print(f"  a purchase must leave ₹{keep} in it (₹{rules.floor_rupees} floor + renewals due in"
              f" {rules.renewal_days} days): ₹{spare} is free for numbers (a number itself takes Vobiz's setup +"
              " month + GST). How long each wallet lasts: ./deploy.sh finance")
    except VobizError as exc:
        print(f"  Vobiz wallet: could not be read ({exc})")
    print(f"  buying: {'on' if vobiz.can_buy else 'off'} (reader {vobiz.inventory_mode}, writer {vobiz.writes_mode},"
          f" Application {vobiz.app_id or 'not set'})")
    try:
        theirs = {o.e164: o for o in await vobiz.reader.owned_numbers()}
    except VobizError as exc:
        theirs = None
        print(f"  our numbers on Vobiz: could not be read ({exc})")
    async with db.identity() as q:
        rows = await q.all("SELECT p.id, p.e164, p.status, p.monthly_rent_paise, p.rent_paid_until, p.rent_due_since,"
                           " p.rent_stopped_at, w.name AS workspace, e.name AS employee FROM phone_numbers p"
                           " JOIN workspaces w ON w.id = p.workspace_id"
                           " LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id"
                           " WHERE p.status <> 'released' OR p.released_at > now() - interval '60 days'"
                           " ORDER BY w.name, p.e164")
        for r in rows:
            mine = (theirs or {}).get(r["e164"])
            if mine is not None and mine.next_billing:
                await q.execute("UPDATE phone_numbers SET vobiz_billing_date = %(d)s WHERE id = %(id)s",
                                d=mine.next_billing, id=r["id"])
    today = number_buy.today()
    print(f"\n  {len(rows)} number(s) in Callvilo:")
    for r in rows:
        mine = (theirs or {}).get(r["e164"])
        rent = rupees(r["monthly_rent_paise"] or (price.flat_monthly if price else 0))
        due = ""
        if r["rent_due_since"]:
            late = (today - r["rent_due_since"]).days
            due = f"  RENT DUE since {r['rent_due_since']} ({late} d)"
            if r["rent_stopped_at"]:
                due += f"  STOPPED {r['rent_stopped_at']:%d %b %H:%M} UTC (busy line)"
            if price and late > price.grace_days:
                due += "  UP FOR RELEASE"
        vb = ("not on Vobiz!" if theirs is not None and mine is None and r["status"] != "released"
              else f"Vobiz {mine.status}, app {mine.application_id or '-'}"
                   f"{'' if mine.application_id in ('', vobiz.app_id) or not vobiz.app_id else ' (NOT ours)'},"
                   f" bills {mine.next_billing or '?'}, release fee ₹{'?' if mine.release_fee is None else mine.release_fee}"
              if mine else "")
        print(f"    {r['e164']:<14} {r['status']:<8} {r['workspace'][:24]:<24} {(r['employee'] or '-')[:16]:<16}"
              f" {rent}/mo, paid to {r['rent_paid_until'] or '-'}{due}   {vb}")
    if theirs is not None:
        extra = sorted(set(theirs) - {r["e164"] for r in rows})
        if extra:
            print(f"\n  on Vobiz but not in Callvilo ({len(extra)}): " + ", ".join(
                f"{e} ({theirs[e].status})" for e in extra))
    async with db.identity() as q:
        orders = await q.all("SELECT o.id, o.e164, o.status, o.held_reason, o.error, o.created_at, w.name AS workspace,"
                             " o.monthly_price_paise + o.setup_price_paise AS paid FROM number_orders o"
                             " JOIN workspaces w ON w.id = o.workspace_id"
                             " WHERE o.status IN ('paid', 'held', 'buying', 'bought')"
                             "    OR (o.status = 'refunded' AND o.updated_at > %(since)s) ORDER BY o.created_at",
                             since=today - timedelta(days=7))
    print(f"\n  {len(orders)} order(s) not finished, or refunded in the last 7 days:")
    for o in orders:
        print(f"    {str(o['id'])[:8]}  {o['e164']:<14} {o['status']:<8}{('(' + o['held_reason'] + ')') if o['held_reason'] else '':<10}"
              f" {o['workspace'][:24]:<24} {rupees(o['paid'])}  {o['created_at']:%d %b %H:%M}  {o['error'][:90]}")


async def main_async(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "requests", "recheck", "refund", "release"):
        print(__doc__)
        return 2
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        print(f"  the dashboard's settings: {exc}", file=sys.stderr)
        return 1
    vobiz = make_vobiz(settings)
    try:
        price = numbers.load_number_price()
    except Exception as exc:  # noqa: BLE001
        print(f"  pricing.json: {exc}", file=sys.stderr)
        price = None
    db = Database(os.getenv("ADMIN_DATABASE_URL") or "postgresql:///callvilo", min_size=1, max_size=2)
    await db.open()
    try:
        if argv[0] == "list":
            await list_all(db, vobiz, settings, price)
            return 0
        if argv[0] == "requests":
            print_requests(await number_requests.open_requests(db), datetime.now().astimezone())
            return 0
        if len(argv) < 2:
            raise Refused(f"usage: {argv[0]} <order id start | number>")
        if argv[0] in ("recheck", "refund"):
            order = await _find_order(db, argv[1])
            print(f"  order {str(order['id'])[:8]}: {order['e164']} for {order['workspace']}, {order['status']}"
                  f"{' (' + order['held_reason'] + ')' if order['held_reason'] else ''} {order['error'][:120]}")
            if argv[0] == "recheck":
                if order["status"] not in ("held", "paid", "buying", "bought"):
                    raise Refused(f"it is {order['status']}: nothing to do")
                if not vobiz.can_buy:
                    raise Refused("buying is off here (VOBIZ_INVENTORY / VOBIZ_API): nothing was sent")
                if price is None:
                    raise Refused("pricing.json is unusable")
                status = await number_buy.process(db, vobiz, price, order["id"], order["workspace_id"], say,
                                                  retry_held=True)
                print(f"  now: {status}")
                return 0
            if order["status"] not in ("held", "paid", "buying"):
                raise Refused(f"it is {order['status']}: it can't be refunded")
            try:
                mine = await vobiz.reader.owned_one(order["e164"])
            except VobizError as exc:
                raise Refused(f"our number list on Vobiz could not be read ({exc}): not refunded") from None
            if mine is not None:
                raise Refused("that number IS in our Vobiz account: recheck the order instead of refunding it")
            ok = await number_buy.refund(db, order["workspace_id"], order, "refunded by Callvilo")
            print("  refunded" if ok else "  nothing to refund")
            return 0
        # release
        number = to_e164(argv[1])
        if not number or not E164_RE.fullmatch(number):
            raise Refused(f"{argv[1]!r} is not a phone number")
        if len(argv) < 3 or argv[2] != "yes":
            raise Refused("not confirmed: nothing was released")
        if not (vobiz.writes_mode == "live" or not settings.production):
            raise Refused("the Vobiz writer is mock here: switch it live (./deploy.sh vobiz-api live) to release")
        async with db.identity() as q:
            row = await q.one("SELECT p.id, p.workspace_id, p.status, w.name AS workspace FROM phone_numbers p"
                              " JOIN workspaces w ON w.id = p.workspace_id WHERE p.e164 = %(n)s", n=number)
        if row is None or row["status"] == "released":
            raise Refused(f"{number} is not a number of any workspace")
        try:
            done = await vobiz.writer.release(number)
        except VobizError as exc:
            raise Refused(f"Vobiz did not release it ({exc}): nothing changed in Callvilo") from None
        async with db.workspace(row["workspace_id"], None) as q:
            await q.execute("UPDATE phone_numbers SET status = 'released', employee_id = NULL, released_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=row["id"])
            await q.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                            " VALUES (%(ws)s, 'Callvilo', 'number.released', %(n)s, 'rent unpaid')",
                            n=number_buy.pretty(number))
        fee = done.get("release_fee")
        print(f"  {number} released ({done.get('status')}{', Vobiz release fee ' + str(fee) if fee is not None else ''});"
              f" taken off {row['workspace']}. Vobiz keeps it cancellable for 24 h.")
        return 0
    except Refused as exc:
        print(f"  refused: {exc}", file=sys.stderr)
        return 1
    finally:
        await db.close()


def main() -> int:
    """The step from the command line; what it acts on from stdin, one item a line (never on a command line)."""
    piped = [] if sys.stdin.isatty() else [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    return asyncio.run(main_async(sys.argv[1:] + piped))


if __name__ == "__main__":
    sys.exit(main())
