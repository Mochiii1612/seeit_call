"""The workspace's activity log: who did what, for its owner (the Activity page). Append-only:
rows are added and read, never changed (migrations/0004).

    await activity.add(q, session, "workspace.renamed", before="Asha's workspace", after="Asha Opticals", ip=ip)
    rows = await activity.recent(db, session)

Added in the same transaction as the change it records, so the log never says something
happened that did not, or misses something that did.
"""

from __future__ import annotations

from dashboard.auth import Session
from dashboard.db import Database, Scoped

# What each action is called on the page. An action not named here is shown by its code.
ACTIONS = {
    "signed_in": "Signed in",
    "workspace.renamed": "Renamed the workspace",
    "lead.done": "Marked a lead done",
    "lead.reopened": "Marked a lead not done",
    "lead.edited": "Changed a lead",
    "fact.deleted": "Deleted a fact",
    "lead.deleted": "Deleted a lead",
    "call.deleted": "Deleted a call",
    "lead.added": "Added a lead",
    "employee.imported": "Moved an employee into Callvilo",
    "employee.edited": "Edited an employee",
    "employee.started": "Started hiring an employee",
    "employee.live": "Put an employee live",
    "employee.published": "Published changes to an employee",
    "employee.instructions": "Changed an employee's instructions",
    "business.instructions": "Changed the business's instructions for all its AI employees",
    "business.prices": "Changed how all its AI employees talk about prices",
    "employee.prices": "Changed how an employee talks about prices",
    "fact.checked": "Marked facts checked",
    "document.approved": "Approved a document for calls",
    "document.unapproved": "Took a document off calls",
    "employee.restored": "Put an earlier version of an employee back as a draft",
    "business.profile": "Changed the business profile",
    "business.fields": "Changed the details its offerings have",
    "offering.added": "Added something the business offers",
    "offering.changed": "Changed something the business offers",
    "offering.approved": "Approved something the business offers for calls",
    "offering.unapproved": "Took something the business offers off calls",
    "offering.removed": "Removed something the business offers",
    "employee.discarded": "Discarded an employee's unpublished changes",
    "employee.paused": "Paused an employee",
    "employee.resumed": "Resumed an employee",
    "employee.deleted": "Deleted a draft employee",
    "employee.removed": "Deleted an employee",
    "workspace.city": "Changed the workspace's city",
    "credits.added": "Credits added",
    "calendar.connected": "Connected Google Calendar",
    "calendar.disconnected": "Disconnected Google Calendar",
    "number.assigned": "Number put on an employee",
    "number.moved": "Number moved to another employee",
    "number.requested": "Asked Callvilo for a phone number",
    "number.request_cancelled": "Cancelled the request for a phone number",
    "number.ordered": "Ordered a phone number",
    "number.purchased": "Phone number bought",
    "number.bought": "Phone number ready",
    "number.refunded": "Number not bought: credits refunded",
    "number.released": "Phone number released",
    "number.rent_stopped": "Number stopped answering: rent unpaid",
    "number.rent_due": "Number rent due: released unless paid",
    "number.release_sent": "Number stopped: rent unpaid, released",
    "number.release_cancelled": "Number back: rent paid in time",
    "callouts.on": "Turned on AI callbacks",
    "callouts.off": "Turned off AI callbacks",
    "callouts.hours": "Changed the hours for AI callbacks",
    "reminders.on": "Turned on reminder calls",
    "reminders.off": "Turned off reminder calls",
    "callout.cancelled": "Took a callback off the queue",
    "campaign.created": "Made a campaign",
    "campaign.uploaded": "Uploaded a campaign's list",
    "campaign.columns": "Changed which columns a campaign's list uses",
    "campaign.deleted": "Deleted a campaign",
    "campaign.edited": "Changed a campaign",
    "campaign.script": "Changed a campaign's script",
    "campaign.drafted": "Drafted a campaign's script with AI",
    "campaign.started": "Started a campaign's calls",
    "campaign.paused": "Paused a campaign's calls",
    "campaign.resumed": "Resumed a campaign's calls",
    "campaign.exported_full": "Downloaded a campaign's report with full phone numbers",
    "leads.exported_full": "Downloaded the leads with full phone numbers",
    "conversations.exported_full": "Downloaded the conversations with full phone numbers",
    "calendar.exported_full": "Downloaded a day's calls with full phone numbers",
    "campaign.stopped": "Stopped a campaign's calls", "campaign.tested": "Made test calls for a campaign", "campaign.tests": "Turned test calls",
    "dnc.added": "Put a number on the do-not-call list",
    "dnc.removed": "Took a number off the do-not-call list",
    "ai_skip.added": "Added to the numbers the AI doesn't answer",
    "ai_skip.removed": "Let the AI answer a number again",
    "whatsapp.connected": "Connected a WhatsApp number",
    "whatsapp.disconnected": "Disconnected a WhatsApp number",
    "whatsapp.number": "Changed who answers on WhatsApp",
    "whatsapp.reply": "Replied on WhatsApp",
    "whatsapp.take_over": "Took a WhatsApp chat over from the AI",
    "whatsapp.hand_back": "Handed a WhatsApp chat back to the AI",
}
TEXT_CHARS = 200


def actor(session: Session) -> str:
    return (session.name or session.email or session.who or "Someone")[:120]


async def add(q: Scoped, session: Session, action: str, *, target: str = "", before: str = "", after: str = "",
              ip: str | None = None) -> None:
    await q.execute("INSERT INTO activity_log (workspace_id, user_id, actor, action, target, before, after, ip)"
                    " VALUES (%(ws)s, %(user)s, %(actor)s, %(action)s, %(target)s, %(before)s, %(after)s, %(ip)s)",
                    user=session.user_id, actor=actor(session), action=action, target=target[:TEXT_CHARS],
                    before=before[:TEXT_CHARS], after=after[:TEXT_CHARS], ip=ip)


async def recent(db: Database, session: Session, limit: int = 200) -> list[dict]:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all("SELECT actor, action, target, before, after, ip, at FROM activity_log"
                           " WHERE workspace_id = %(ws)s ORDER BY at DESC, id DESC LIMIT %(limit)s", limit=limit)
    for row in rows:
        row["what"] = ACTIONS.get(row["action"], row["action"])
    return rows


async def record_full_export(db: Database, session: Session, action: str, what: str, count: int, ip: str | None) -> None:
    """A download with customers' full phone numbers is written down before it is handed over (21 Dec 2026):
    who, what, how many. If this fails, nothing is downloaded."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await add(q, session, action, target=what, after=f"{count} rows with full phone numbers", ip=ip)
