"""The Pipeline's bell (27 Dec 2026, the Pipeline redesign, phase 1): what happened lately that someone should look at.

    bell = await bell(db, session, now)   # {"items": [...], "unseen": 3}: the header's bell and its list
    await seen(db, session, now)          # "Mark all as read": the count starts again from now

Read from what the Pipeline already keeps (nothing new is written but the time each person last looked):
calls sorted, WhatsApp replies and messages, resumes received (pipeline_events, the last 7 days) and the team's
to-dos that are late. The team's own changes and the AI's planning notes are left out: nobody needs telling
about what they did themselves.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from dashboard.auth import Session
from dashboard.db import Database

DAYS = 7
LIMIT = 15
KINDS = {"call": ("phone", "Call"), "whatsapp": ("whatsapp", "WhatsApp"), "resume": ("file", "Resume received")}


async def bell(db: Database, session: Session, now: datetime) -> dict:
    since = now - timedelta(days=DAYS)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT seen_at FROM pipeline_seen WHERE workspace_id = %(ws)s AND user_id = %(u)s",
                          u=session.user_id)
        events = await q.all(
            "SELECT e.at, e.kind, e.summary, p.id AS person_id, coalesce(nullif(p.name, ''), 'No name yet') AS name"
            " FROM pipeline_events e JOIN pipeline_people p ON p.workspace_id = e.workspace_id AND p.id = e.person_id"
            " WHERE e.workspace_id = %(ws)s AND e.kind IN ('call', 'whatsapp', 'resume') AND e.at >= %(since)s"
            " ORDER BY e.at DESC LIMIT %(n)s", since=since, n=LIMIT)
        late = await q.all(
            "SELECT t.due_at AS at, t.title, p.id AS person_id, coalesce(nullif(p.name, ''), 'No name yet') AS name"
            " FROM pipeline_tasks t JOIN pipeline_people p ON p.workspace_id = t.workspace_id AND p.id = t.person_id"
            " WHERE t.workspace_id = %(ws)s AND t.owner = 'team' AND t.status = 'open' AND t.due_at < %(now)s"
            " ORDER BY t.due_at DESC LIMIT %(n)s", now=now, n=LIMIT)
    seen_at = row["seen_at"] if row else None
    items = [{"at": e["at"], "icon": KINDS[e["kind"]][0], "title": f"{e['name']} · {KINDS[e['kind']][1]}",
              "text": (e["summary"] or "")[:140], "href": f"/pipeline/people/{e['person_id']}", "late": False}
             for e in events]
    items += [{"at": t["at"], "icon": "alert", "title": f"{t['name']} · Overdue", "text": t["title"][:140],
               "href": f"/pipeline/people/{t['person_id']}", "late": True} for t in late]
    items.sort(key=lambda i: i["at"], reverse=True)
    items = items[:LIMIT]
    for i in items:
        i["new"] = seen_at is None or i["at"] > seen_at
    return {"items": items, "unseen": sum(i["new"] for i in items)}


async def seen(db: Database, session: Session, now: datetime) -> None:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("INSERT INTO pipeline_seen (workspace_id, user_id, seen_at) VALUES (%(ws)s, %(u)s, %(t)s)"
                        " ON CONFLICT (workspace_id, user_id) DO UPDATE SET seen_at = EXCLUDED.seen_at",
                        u=session.user_id, t=now)
