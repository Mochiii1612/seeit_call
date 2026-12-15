"""Adds credits to a workspace by hand, until there is a payment gateway. Run on the server by
./deploy.sh add-credits, as the postgres user, with what it needs on stdin, never on a command line:

    printf '%s\\n' owner@example.com | sudo -u postgres venv/bin/python -m dashboard.add_credits list
    printf '%s\\n' owner@example.com 'Example Solar' 500 'UPI ref 1234' \\
      | sudo -u postgres venv/bin/python -m dashboard.add_credits add

list prints the workspaces that address owns, with their balances. add writes one 'topup' row
to credit_ledger (actor 'admin': no dashboard user made it) for the amount paid and, with billing
at cost (pricing.json), a 'topup_fee' row taking Callvilo's share of it (₹100 paid: ₹70 of
credit, a ₹30 fee at 30%; voice_agent/pricing.py topup_split), logs "Credits added" in the
workspace's Activity, in the same transaction, then takes any number rent that was due and is
now covered (charge_number_rent(), migrations/0012). The workspace may be left empty when the
address owns only one. It refuses, changing nothing, when:
  * the address owns no workspace, or the workspace named is not one of its own;
  * the amount is not a number of rupees from ₹1 to ₹1,00,000 (paise allowed: 499.50);
  * there is no note (what the money was: a UPI reference, "free month", ...).
ADMIN_DATABASE_URL, default the local socket, is a superuser.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

from voice_agent.pricing import load_pricing, rupees, topup_split

MAX_PAISE = 100_000_00  # ₹1,00,000 a top-up
NOTE_CHARS = 200
AMOUNT_RE = re.compile(r"₹?\s*([0-9][0-9,]*)(?:\.([0-9]{1,2}))?")


class Refused(Exception):
    """Nothing was changed; the message says why."""


def paise_of(text: str) -> int:
    """'500' -> 50000, '₹1,250.5' -> 125050. Refused unless ₹1 to ₹1,00,000."""
    match = AMOUNT_RE.fullmatch((text or "").strip())
    if not match:
        raise Refused(f"{text!r} is not an amount in rupees, like 500 or 499.50")
    whole = int(match.group(1).replace(",", ""))
    paise = whole * 100 + int((match.group(2) or "0").ljust(2, "0"))
    if not 100 <= paise <= MAX_PAISE:
        raise Refused(f"{rupees(paise)} is outside ₹1 to {rupees(MAX_PAISE)} for one top-up")
    return paise


def owned(conn, email: str) -> list[dict]:
    return conn.execute(
        "SELECT w.id, w.name, w.status, coalesce((SELECT sum(l.amount_paise) FROM credit_ledger l"
        "   WHERE l.workspace_id = w.id), 0) AS balance"
        " FROM users u JOIN memberships m ON m.user_id = u.id AND m.role = 'owner'"
        " JOIN workspaces w ON w.id = m.workspace_id"
        " WHERE lower(u.email) = lower(%s) ORDER BY w.created_at", (email.strip(),)).fetchall()


def pick(workspaces: list[dict], ref: str) -> dict:
    if not workspaces:
        raise Refused("that address owns no workspace")
    ref = (ref or "").strip()
    if not ref or ref == "-":
        if len(workspaces) > 1:
            raise Refused("that address owns " + str(len(workspaces)) + " workspaces: name one ("
                          + ", ".join(w["name"] for w in workspaces) + ")")
        return workspaces[0]
    found = [w for w in workspaces if w["name"].strip().lower() == ref.lower() or str(w["id"]).startswith(ref.lower())]
    if len(found) != 1:
        raise Refused(f"no single workspace {ref!r} among this owner's ("
                      + ", ".join(w["name"] for w in workspaces) + ")")
    return found[0]


def add(admin_url: str, email: str, workspace_ref: str, amount: str, note: str, *, today=None) -> dict:
    paise = paise_of(amount)
    note = " ".join((note or "").split())[:NOTE_CHARS]
    if not note:
        raise Refused("give a note: what the money was (a UPI reference, a free month, ...)")
    prices = load_pricing()
    credit, fee = topup_split(prices, paise)
    with psycopg.connect(admin_url, row_factory=dict_row) as conn:
        workspace = pick(owned(conn, email), workspace_ref)
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace["id"]),))
        conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, note, actor)"
                     " VALUES (%s, 'topup', %s, 'manual', %s, 'admin')", (workspace["id"], paise, note))
        if fee:
            # A millisecond after its top-up (one transaction: the same now()), so the ledger lists it just after.
            conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, note, actor, created_at)"
                         " VALUES (%s, 'topup_fee', %s, 'manual', %s, 'admin', now() + interval '1 millisecond')",
                         (workspace["id"], -fee, f"Callvilo fee, {prices.fee_percent}% of {rupees(paise)}"))
        conn.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                     " VALUES (%s, 'Callvilo', 'credits.added', %s, %s)",
                     (workspace["id"], f"+{rupees(credit)}" + (f" ({rupees(paise)} paid, {rupees(fee)} fee)" if fee else ""),
                      note[:200]))
        rent = conn.execute("SELECT * FROM charge_number_rent(%s, %s, %s)",
                            (today or datetime.now(ZoneInfo("Asia/Kolkata")).date(), prices.number_rent,
                             workspace["id"])).fetchone()
        balance = conn.execute("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %s",
                               (workspace["id"],)).fetchone()["paise"]
    return {"workspace": workspace["name"], "added": paise, "credit": credit, "fee": fee,
            "fee_percent": prices.fee_percent, "balance": int(balance),
            "rent_months": rent["months_charged"], "numbers_due": rent["numbers_due"]}


def read_lines(n: int) -> list[str]:
    return [sys.stdin.readline().rstrip("\n").strip() for _ in range(n)]


def main() -> int:
    parser = argparse.ArgumentParser(description="Add credits to a workspace (./deploy.sh add-credits).")
    parser.add_argument("what", choices=("list", "add"))
    args = parser.parse_args()
    url = os.getenv("ADMIN_DATABASE_URL", "postgresql:///callvilo")
    try:
        if args.what == "list":
            (email,) = read_lines(1)
            with psycopg.connect(url, row_factory=dict_row) as conn:
                workspaces = owned(conn, email)
            if not workspaces:
                raise Refused("that address owns no workspace")
            for w in workspaces:
                print(f"    {w['name']}  ({str(w['id'])[:8]}, {w['status']}): balance {rupees(int(w['balance']))}")
            return 0
        email, workspace, amount, note = read_lines(4)
        done = add(url, email, workspace, amount, note)
    except Refused as exc:
        print(f"  Refused: {exc}. Nothing was changed.", file=sys.stderr)
        return 1
    if done["fee"]:
        print(f"  {rupees(done['added'])} paid into {done['workspace']}: {rupees(done['credit'])} of credit and a"
              f" {rupees(done['fee'])} Callvilo fee ({done['fee_percent']}%). The balance is now {rupees(done['balance'])}."
              " It shows in the workspace's Numbers & credits and Activity.")
    else:
        print(f"  Added {rupees(done['added'])} to {done['workspace']}: the balance is now {rupees(done['balance'])}."
              " It shows in the workspace's Numbers & credits and Activity.")
    if done["rent_months"]:
        print(f"  {done['rent_months']} month(s) of number rent that were due have been taken from it.")
    if done["numbers_due"]:
        print(f"  {done['numbers_due']} number(s) still have rent due: the balance doesn't cover it yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
