"""The Pipeline, part 6 (26 Dec 2026, the MayInKrish pilot): the pilot checklist on the Overview.

    items = await checklist(db, session, flags)    # what is ready for the pilot, and what is still to do

Read only: each item says whether it is done, what it found, and where to fix it. "note" items don't stop the pilot
(sample batches and brochures are fine for it, by the user's decision of 25 Dec 2026); "todo" items do.
"""

from __future__ import annotations

from dataclasses import dataclass

from dashboard import pipeline, pipeline_train, pipeline_whatsapp
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import pretty

LOW_CREDIT_PAISE = 5000  # ₹50: a few minutes of calls


@dataclass(frozen=True)
class Flags:
    """What the server allows, from its settings."""
    credits_on: bool
    whatsapp_on: bool
    outbound_on: bool
    google_on: bool


@dataclass(frozen=True)
class Item:
    label: str
    state: str  # "ok", "todo" or "note"
    detail: str
    href: str = ""


async def checklist(db: Database, session: Session, flags: Flags) -> list[Item]:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        staff = await q.all(
            "SELECT e.id, e.name, e.status, e.job_type, e.instructions <> '' AS has_words,"
            " (SELECT n.e164 FROM phone_numbers n WHERE n.workspace_id = e.workspace_id AND n.employee_id = e.id"
            "  AND n.status = 'active' AND n.rent_stopped_at IS NULL ORDER BY n.created_at LIMIT 1) AS number"
            " FROM employees e WHERE e.workspace_id = %(ws)s ORDER BY e.created_at")
        batches = await q.one("SELECT count(*) AS n, count(*) FILTER (WHERE sample) AS samples,"
                              " count(*) FILTER (WHERE starts_on >= current_date) AS coming"
                              " FROM pipeline_batches WHERE workspace_id = %(ws)s")
        credit = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %(ws)s")
        number = await pipeline_whatsapp._number(q) or await q.one(
            "SELECT id, status, verified_name FROM whatsapp_numbers WHERE workspace_id = %(ws)s ORDER BY created_at LIMIT 1")
        names = [t.name for t in pipeline_whatsapp.TEMPLATES]
        approved = (await q.one("SELECT count(DISTINCT name) AS n FROM pipeline_templates WHERE workspace_id = %(ws)s"
                                " AND number_id = %(n)s AND language = %(l)s AND status = 'APPROVED'"
                                " AND name = ANY(%(names)s)", n=number["id"], l=pipeline_whatsapp.LANGUAGE,
                                names=names))["n"] if number else 0
        brochures = {r["kind"] for r in await q.all("SELECT DISTINCT kind FROM pipeline_files WHERE workspace_id = %(ws)s"
                                                    " AND kind LIKE 'brochure_%%'")}
        sheet = await q.one("SELECT status, problem FROM pipeline_sheets WHERE workspace_id = %(ws)s")
        rules = (await q.one("SELECT pipeline_rules FROM workspaces WHERE id = %(ws)s"))["pipeline_rules"] or {}
    async with db.identity() as q:  # the owner's email: users are outside the workspace's rows
        owner = next((o for o in await q.all("SELECT * FROM pipeline_summary_owners()")
                      if o["workspace_id"] == session.workspace_id), None)
    items: list[Item] = []
    pilot = len(ws["pilot_numbers"] or [])
    items.append(Item("Test numbers", "ok" if pilot else "todo",
                      f"{pilot} test number{'' if pilot == 1 else 's'}: only these are messaged and called"
                      if pilot else "None yet: the AI messages and calls nobody until they are added", "/pipeline#pilot"))
    placement = [e for e in staff if e["job_type"] == pipeline_train.PLACEMENT_JOB]
    ready = [e for e in placement if e["status"] == "live" and e["number"]]
    if ready:
        e = ready[0]
        items.append(Item("AI employee on the phone", "ok",
                          f"{e['name']}, Placement training calls, answering {pretty(e['number'])}", f"/employees/{e['id']}"))
    elif placement:
        e = placement[0]
        why = "paused" if e["status"] == "paused" else "not live yet" if e["status"] != "live" else "no phone number"
        items.append(Item("AI employee on the phone", "todo", f"{e['name']}: {why}", f"/employees/{e['id']}"))
    else:
        items.append(Item("AI employee on the phone", "todo",
                          "No employee on the Placement training job yet: choose it on Train the AI", "/pipeline/train"))
    chosen = (ready or placement or [None])[0]
    items.append(Item("Your instructions", "ok" if chosen and chosen["has_words"] else "todo",
                      "Saved on Train the AI" if chosen and chosen["has_words"]
                      else "The large box on Train the AI is empty", "/pipeline/train"))
    if not batches["n"]:
        items.append(Item("Courses and batches", "todo", "None yet", "/pipeline/train"))
    else:
        items.append(Item("Courses and batches", "note" if batches["samples"] else "ok",
                          f"{batches['n']} batch{'' if batches['n'] == 1 else 'es'}, {batches['coming']} still to start"
                          + (f"; {batches['samples']} marked SAMPLE (fine for the pilot, replace before real students)"
                             if batches["samples"] else ""), "/pipeline/train"))
    if flags.credits_on:
        rupees = credit["paise"] / 100
        items.append(Item("Credit for calls", "ok" if credit["paise"] >= LOW_CREDIT_PAISE else "todo",
                          f"₹{rupees:,.2f}" + ("" if credit["paise"] >= LOW_CREDIT_PAISE
                                               else ": add credit, or the AI's calls wait"), "/billing"))
    if not flags.whatsapp_on:
        items.append(Item("WhatsApp", "todo", "WhatsApp is off on this server", "/whatsapp"))
    else:
        connected = bool(number and number["status"] == "connected")
        items.append(Item("WhatsApp number", "ok" if connected else "todo",
                          (number["verified_name"] or "Connected") if connected else "Not connected yet", "/whatsapp"))
        total = len(pipeline_whatsapp.TEMPLATES)
        items.append(Item("Messages approved by Meta", "ok" if approved == total else "todo",
                          f"{approved} of {total} approved" + ("" if approved == total
                                                               else ": send them for review on the WhatsApp tab"),
                          "/pipeline/whatsapp"))
        missing = [w for w, k in (("students", "brochure_students"), ("colleges", "brochure_colleges"))
                   if k not in brochures]
        items.append(Item("Brochures", "note" if missing else "ok",
                          "Both uploaded" if not missing else f"Sample in use for {' and '.join(missing)} (fine for the "
                          "pilot)", "/pipeline/whatsapp"))
    off = [pipeline.STEP_LABELS[k] for k in pipeline.STEP_LABELS if rules.get(k) is False]
    items.append(Item("Automatic calls", ("todo" if not flags.outbound_on else "note" if off else "ok"),
                      "Calls out are off on this server" if not flags.outbound_on
                      else "All seven rules on" if not off else f"Switched off: {', '.join(off)}", "/pipeline/calls"))
    if flags.google_on:
        items.append(Item("Google Sheet", "ok" if sheet and sheet["status"] == "connected" else "note",
                          "Connected" if sheet and sheet["status"] == "connected"
                          else (sheet["problem"] if sheet else "Not connected (optional)"), "/pipeline#sheet"))
    items.append(Item("Morning summary email", "ok" if owner and owner["email"] else "note",
                      f"Sent to {owner['email']} at 9 AM" if owner and owner["email"]
                      else "The owner has no email address: no 9 AM summary", "/settings"))
    return items
