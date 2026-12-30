"""The business profile and what the business offers (AI Employee 2.0, phase 4, 30 Dec 2026; migrations/0077).

    page = await load(db, session)                       # the Business page
    await save_profile(db, session, form, ip)            # industry, about, locations, hours, contact, languages ...
    await save_fields(db, session, form, ip)             # what it calls its offerings and the details they have
    await use_suggested(db, session, ip)                 # back to its industry's suggestion (dashboard/industries.py)
    await save_offering(db, session, form, ip, oid)      # add (oid None) or change one; approve / draft
    await remove_offering(db, session, oid, ip)

Everything here belongs to the business, so to all its AI employees: each change gives every employee it reaches a
change to publish (employees.updated_at), and reaches calls at that employee's next publish, as the prompt's
"# Profile" and "# Offerings" sections (dashboard/compose.py). Only an owner or a manager changes any of it; everyone
in the workspace sees it.
"""

from __future__ import annotations

import json
import re
import uuid

from dashboard import activity, catalogue, industries
from dashboard.auth import Session
from dashboard.compose import PROFILE_LINES, clean_line
from dashboard.db import Database, Scoped
from voice_agent import prices

EDITORS = ("owner", "manager")
STATUSES = ("draft", "approved")
L = industries.LIMITS


class Refused(Exception):
    """Something the person can't do, said so they can put it right."""


def can_edit(session: Session) -> bool:
    return session.can(*EDITORS)


def _uuid(raw) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _key(label: str, taken: set[str]) -> str:
    """A detail's key from its label: "Next batch" -> next_batch, unique among `taken`."""
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:L["field"] - 3] or "detail"
    if not base[0].isalpha():
        base = "d_" + base
    key, n = base, 2
    while key in taken:
        key, n = f"{base}_{n}", n + 1
    return key


def offer_setup(ws: dict) -> dict:
    """What the business calls its offerings and the details they have: its own, else its industry's suggestion."""
    t = industries.template(ws.get("industry") or "")
    fields = [f for f in (ws.get("offer_fields") or []) if isinstance(f, dict) and f.get("key") and f.get("label")]
    return {"offer_label": ws.get("offer_label") or t.offer_label,
            "offer_fields": fields or industries.suggested_fields(ws.get("industry") or ""),
            "offer_own": bool(fields or ws.get("offer_label"))}


async def _touch(q: Scoped, employee_id: uuid.UUID | None = None) -> None:
    """Every employee the change reaches (all of them, or one) has a change to publish."""
    if employee_id is None:
        await q.execute("UPDATE employees SET updated_at = now() WHERE workspace_id = %(ws)s")
    else:
        await q.execute("UPDATE employees SET updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=employee_id)


# ------------------------------------------------------------------ reading

async def load(db: Database, session: Session) -> dict:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await q.one("SELECT name, city, industry, profile, offer_label, offer_fields, profile_at, price_policy"
                         " FROM workspaces WHERE id = %(ws)s")
        employees = await q.all("SELECT id, name, job_type, live_version_id IS NOT NULL AS live FROM employees"
                                " WHERE workspace_id = %(ws)s ORDER BY created_at")
        offerings = await q.all(
            "SELECT o.id, o.employee_id, o.name, o.category, o.description, o.details, o.status, o.updated_at,"
            " coalesce(e.name, '') AS employee_name FROM offerings o"
            " LEFT JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id"
            " WHERE o.workspace_id = %(ws)s ORDER BY o.position, o.created_at")
    # An industry not picked yet: the first employee's, as a suggestion only.
    suggested = ""
    if not ws["industry"]:
        for e in employees:
            job = catalogue.job(e["job_type"] or "")
            if job:
                suggested = job.industry
                break
    industry = ws["industry"] or suggested
    setup = offer_setup({**ws, "industry": industry})
    t = industries.template(industry)
    profile = ws["profile"] or {}
    filled = [key for key, _ in PROFILE_LINES if (profile.get(key) or "").strip()]
    policy = ws["price_policy"]
    return {
        "ws": ws, "profile": profile, "industry": industry, "industry_saved": bool(ws["industry"]),
        "industry_name": industries.industry_name(industry), "template": t, **setup,
        "suggested_fields": industries.suggested_fields(industry),
        "topics": industries.topics_for(industry), "jobs": [j for j in catalogue.jobs_for(industry or "other")],
        "industries": catalogue.INDUSTRIES, "languages": catalogue.VOICE_LANGUAGES,
        "language_name": catalogue.language_name,
        "employees": employees, "offerings": offerings,
        "approved": sum(1 for o in offerings if o["status"] == "approved"),
        "drafts": sum(1 for o in offerings if o["status"] == "draft"),
        "filled": len(filled), "profile_lines": PROFILE_LINES, "limits": L,
        "price_note": policy == "team", "editable": can_edit(session),
    }


# ------------------------------------------------------------------ the profile

def _profile_from(form) -> dict:
    profile = {key: clean_line(form.get(key, ""), L[key]) for key, _ in PROFILE_LINES}
    profile["languages"] = [code for code in catalogue.VOICE_LANGUAGES if form.get(f"lang_{code}")]
    return {k: v for k, v in profile.items() if v}


async def save_profile(db: Database, session: Session, form, ip: str | None = None) -> bool:
    """The industry and the profile; True if anything changed."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the business profile.")
    industry = (form.get("industry") or "").strip()
    if industry and catalogue.industry(industry) is None:
        raise Refused("Pick one of the industries.")
    profile = _profile_from(form)
    email = profile.get("email", "")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise Refused("That email address doesn't look right.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await q.one("SELECT industry, profile FROM workspaces WHERE id = %(ws)s FOR UPDATE")
        if ws["industry"] == industry and (ws["profile"] or {}) == profile:
            return False
        await q.execute("UPDATE workspaces SET industry = %(i)s, profile = %(p)s::jsonb, profile_at = now()"
                        " WHERE id = %(ws)s", i=industry, p=_json(profile))
        await _touch(q)
        changed = [label for key, label in PROFILE_LINES if (ws["profile"] or {}).get(key) != profile.get(key)]
        if ws["industry"] != industry:
            changed.insert(0, "Industry: " + (industries.industry_name(industry) or "not set"))
        if (ws["profile"] or {}).get("languages") != profile.get("languages"):
            changed.append("Languages")
        await activity.add(q, session, "business.profile", after=", ".join(changed), ip=ip)
    return True


# ------------------------------------------------------------------ the details offerings have

async def save_fields(db: Database, session: Session, form, ip: str | None = None) -> None:
    """What the business calls its offerings, and their details: each kept one renamed, marked a price or removed,
    and one more added. Offerings keep their values under the details' keys, so a renamed detail keeps them."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the business profile.")
    label = clean_line(form.get("offer_label", ""), L["label"])
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await q.one("SELECT industry, offer_label, offer_fields FROM workspaces WHERE id = %(ws)s FOR UPDATE")
        current = offer_setup(ws)["offer_fields"]
        fields, taken = [], set()
        for f in current:
            if form.get(f"remove_{f['key']}"):
                continue
            name = clean_line(form.get(f"label_{f['key']}", f["label"]), L["field"]) or f["label"]
            fields.append({"key": f["key"], "label": name, "price": bool(form.get(f"price_{f['key']}"))})
            taken.add(f["key"])
        new = clean_line(form.get("new_label", ""), L["field"])
        if new:
            if len(fields) >= L["fields"]:
                raise Refused(f"An offering can have at most {L['fields']} details.")
            fields.append({"key": _key(new, taken), "label": new, "price": bool(form.get("new_price"))})
        if not fields:
            raise Refused("Keep at least one detail.")
        if fields == current and label == (ws["offer_label"] or ""):
            return
        await q.execute("UPDATE workspaces SET offer_label = %(l)s, offer_fields = %(f)s::jsonb WHERE id = %(ws)s",
                        l=label, f=_json(fields))
        await _touch(q)
        await activity.add(q, session, "business.fields", after=", ".join(f["label"] for f in fields), ip=ip)


async def use_suggested(db: Database, session: Session, ip: str | None = None) -> None:
    """Back to the industry's own name and details for its offerings (values under kept keys stay)."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the business profile.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE workspaces SET offer_label = '', offer_fields = '[]'::jsonb WHERE id = %(ws)s")
        await _touch(q)
        await activity.add(q, session, "business.fields", after="The industry's suggestion", ip=ip)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# ------------------------------------------------------------------ offerings

async def save_offering(db: Database, session: Session, form, ip: str | None = None,
                        offering_id: str | None = None) -> uuid.UUID:
    """Add an offering (no `offering_id`) or change one; `form["status"]` approved puts it on calls."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change what the business offers.")
    oid = _uuid(offering_id) if offering_id else None
    if offering_id and oid is None:
        raise Refused("No such offering in this workspace.")
    name = clean_line(form.get("name", ""), L["name"])
    if not name:
        raise Refused("Give it a name.")
    status = form.get("status", "draft")
    if status not in STATUSES:
        raise Refused("Pick draft or approved.")
    scope = (form.get("employee") or "").strip()
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await q.one("SELECT industry, offer_label, offer_fields FROM workspaces WHERE id = %(ws)s")
        fields = offer_setup(ws)["offer_fields"]
        employee_id = None
        if scope:
            employee_id = _uuid(scope)
            if employee_id is None or await q.one("SELECT 1 FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s",
                                                  id=employee_id) is None:
                raise Refused("Pick one of your AI employees, or all of them.")
        details = {f["key"]: v for f in fields if (v := clean_line(form.get(f"d_{f['key']}", ""), L["value"]))}
        values = {"n": name, "c": clean_line(form.get("category", ""), L["category"]),
                  "d": clean_line(form.get("description", ""), L["description"]), "x": _json(details),
                  "s": status, "e": employee_id, "u": session.user_id}
        if oid is None:
            row = await q.one(
                "INSERT INTO offerings (workspace_id, employee_id, name, category, description, details, status,"
                " position, created_by, updated_by) VALUES (%(ws)s, %(e)s, %(n)s, %(c)s, %(d)s, %(x)s::jsonb, %(s)s,"
                " (SELECT coalesce(max(position), 0) + 1 FROM offerings WHERE workspace_id = %(ws)s), %(u)s, %(u)s)"
                " RETURNING id", **values)
            await _touch(q, employee_id)
            await activity.add(q, session, "offering.added", target=name,
                               after="Approved for calls" if status == "approved" else "Draft", ip=ip)
            return row["id"]
        old = await q.one("SELECT name, category, description, details, status, employee_id FROM offerings"
                          " WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE", id=oid)
        if old is None:
            raise Refused("No such offering in this workspace.")
        if (old["name"], old["category"], old["description"], old["details"], old["status"], old["employee_id"]) == (
                values["n"], values["c"], values["d"], details, status, employee_id):
            return oid
        await q.execute("UPDATE offerings SET name = %(n)s, category = %(c)s, description = %(d)s,"
                        " details = %(x)s::jsonb, status = %(s)s, employee_id = %(e)s, updated_by = %(u)s"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", id=oid, **values)
        # It reaches calls through whoever it was for, and whoever it is for now.
        for who in {old["employee_id"], employee_id}:
            await _touch(q, who)
        action = ("offering.approved" if status == "approved" and old["status"] != "approved" else
                  "offering.unapproved" if status != "approved" and old["status"] == "approved" else "offering.changed")
        await activity.add(q, session, action, target=name, ip=ip)
        return oid


async def remove_offering(db: Database, session: Session, offering_id: str, ip: str | None = None) -> None:
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change what the business offers.")
    oid = _uuid(offering_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("DELETE FROM offerings WHERE workspace_id = %(ws)s AND id = %(id)s"
                          " RETURNING name, status, employee_id", id=oid) if oid else None
        if row is None:
            raise Refused("No such offering in this workspace.")
        if row["status"] == "approved":
            await _touch(q, row["employee_id"])
        await activity.add(q, session, "offering.removed", target=row["name"], ip=ip)


def price_detail(field: dict, value: str) -> bool:
    """Whether a detail is a price: marked as one, or stating one (left out for an employee that never says one)."""
    return bool(field.get("price")) or prices.is_price_fact("", value)

