"""Call records on disk, so the ops dashboard survives a restart.

SQLite, because it is in the standard library, needs no service, and answers the questions
the dashboard asks (a date range, a language, whether a guard fired, a word in the
transcript) without loading every call into memory.

    store = OpsStore()                     # data/calls.db, or OPS_DB
    store.save_call(call)                  # whole record, upserted; called on every update
    store.search(language="te", risk=True) # summaries, newest first
    store.get(call_id)                     # the full record, for the page and for export

One row per call and one per turn. The turn's variable parts (facts, guards, timings) are
JSON in their columns: they are shown and exported as a block, never queried field by field,
and keeping them as JSON means the dashboard and the store never disagree about their shape.

Writes happen on the event loop, so they must stay small: a call has a handful of turns, and
each save is one REPLACE per changed row. WAL keeps a reader (the dashboard) from blocking
the writer (a live call).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path(os.getenv("OPS_DB") or ROOT / "data" / "calls.db")
KEEP_DAYS = 90  # call records are real people's words; they are not kept forever

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY, source TEXT, caller TEXT, callee TEXT,
    started REAL, ended REAL, summary TEXT, languages TEXT, risk INTEGER DEFAULT 0,
    details TEXT DEFAULT '', usage TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS turns (
    call_id TEXT, n INTEGER, at REAL, transcript TEXT, stt_language TEXT, language TEXT,
    reply TEXT, raw TEXT, facts TEXT, used TEXT, guards TEXT, timings TEXT, no_llm INTEGER,
    PRIMARY KEY (call_id, n)
);
CREATE INDEX IF NOT EXISTS turns_call ON turns (call_id);
CREATE INDEX IF NOT EXISTS calls_started ON calls (started DESC);
"""
# A turn where the agent stated something factual with no stored fact behind it. This is the
# flag to search on: it is where an invention would appear if one got through.
RISK_GUARD = "unsourced claim"


class OpsStore:
    def __init__(self, path: Path | str = DEFAULT_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # A store made before the details column existed (the server's, since 4 Dec) gets it
        # added in place; its calls keep everything they had and have no details.
        # The same for usage (voice_agent/call_cost.py), added on 9 Dec 2026: older calls have none
        # until `python -m voice_agent.call_cost history --write` estimates it.
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(calls)")}
        if "details" not in columns:
            self.db.execute("ALTER TABLE calls ADD COLUMN details TEXT DEFAULT ''")
        if "usage" not in columns:
            self.db.execute("ALTER TABLE calls ADD COLUMN usage TEXT DEFAULT ''")
        self.db.commit()

    # ------------------------------------------------------------------ writing

    def save_call(self, call: dict) -> None:
        turns = call.get("turns") or []
        languages = sorted({t.get("language") or t.get("stt_language") or "" for t in turns} - {""})
        risk = any(RISK_GUARD in g for t in turns for g in (t.get("guards") or []))
        with self.db:
            # REPLACE rewrites the whole row, so every column is written every time.
            details, usage = call.get("details"), call.get("usage")
            self.db.execute(
                "REPLACE INTO calls (id, source, caller, callee, started, ended, summary, languages, risk, details,"
                " usage) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (call["id"], call.get("source", ""), call.get("caller", ""), call.get("callee", ""),
                 call.get("started"), call.get("ended"), call.get("summary", ""),
                 ",".join(languages), int(risk), json.dumps(details, ensure_ascii=False) if details else "",
                 json.dumps(usage) if usage else ""))
            self.db.executemany(
                "REPLACE INTO turns (call_id, n, at, transcript, stt_language, language, reply, raw,"
                " facts, used, guards, timings, no_llm) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(call["id"], t.get("n"), t.get("at"), t.get("transcript", ""), t.get("stt_language", ""),
                  t.get("language", ""), t.get("reply", ""), t.get("raw", ""),
                  json.dumps(t.get("facts") or [], ensure_ascii=False),
                  json.dumps(t.get("used") or [], ensure_ascii=False),
                  json.dumps(t.get("guards") or [], ensure_ascii=False),
                  json.dumps(t.get("timings") or {}, ensure_ascii=False), int(bool(t.get("no_llm"))))
                 for t in turns])

    def save_usage(self, call_id: str, uses) -> None:
        """A call's usage (call_cost.Use or its dicts), set on its own: for calls from before
        usage was recorded."""
        rows = [u if isinstance(u, dict) else u.as_dict() for u in uses]
        with self.db:
            self.db.execute("UPDATE calls SET usage = ? WHERE id = ?", (json.dumps(rows) if rows else "", call_id))

    def delete_call(self, call_id: str) -> int:
        """Removes one call and its turns (call deletion). Returns how many calls went (0 if it was not here: safe to repeat)."""
        with self.db:
            self.db.execute("DELETE FROM turns WHERE call_id = ?", (call_id,))
            gone = self.db.execute("DELETE FROM calls WHERE id = ?", (call_id,)).rowcount
        return gone

    def prune(self, days: int = KEEP_DAYS) -> int:
        """Drop calls older than `days`. Returns how many went."""
        cutoff = time.time() - days * 86400
        with self.db:
            ids = [r["id"] for r in self.db.execute("SELECT id FROM calls WHERE started < ?", (cutoff,))]
            self.db.executemany("DELETE FROM turns WHERE call_id = ?", [(i,) for i in ids])
            self.db.executemany("DELETE FROM calls WHERE id = ?", [(i,) for i in ids])
        return len(ids)

    # ------------------------------------------------------------------ reading

    def search(self, *, since: float | None = None, until: float | None = None,
               language: str = "", risk: bool = False, guard: str = "", text: str = "",
               limit: int = 50) -> list[dict]:
        """Call summaries, newest first, for the history list."""
        where, args = ["1=1"], []
        if since is not None:
            where.append("started >= ?"), args.append(since)
        if until is not None:
            where.append("started <= ?"), args.append(until)
        if language:
            where.append("(',' || languages || ',') LIKE ?"), args.append(f"%,{language},%")
        if risk:
            where.append("risk = 1")
        if guard:
            where.append("id IN (SELECT call_id FROM turns WHERE guards LIKE ?)")
            args.append(f"%{guard}%")
        if text:
            where.append("id IN (SELECT call_id FROM turns WHERE transcript LIKE ? OR reply LIKE ?)")
            args += [f"%{text}%", f"%{text}%"]
        rows = self.db.execute(
            f"SELECT c.*, (SELECT COUNT(*) FROM turns t WHERE t.call_id = c.id) AS turns"
            f" FROM calls c WHERE {' AND '.join(where)} ORDER BY started DESC LIMIT ?", (*args, limit))
        return [_call(r) for r in rows]

    def get(self, call_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if row is None:
            return None
        call = _call(row)
        call["turns"] = [_turn(r) for r in
                         self.db.execute("SELECT * FROM turns WHERE call_id = ? ORDER BY n", (call_id,))]
        return call

    def recent(self, limit: int = 20) -> list[dict]:
        """Whole records for the newest calls, to fill the dashboard after a restart."""
        ids = [r["id"] for r in
               self.db.execute("SELECT id FROM calls ORDER BY started DESC LIMIT ?", (limit,))]
        return [call for call in (self.get(i) for i in reversed(ids)) if call]

    def languages(self) -> list[str]:
        seen: set[str] = set()
        for row in self.db.execute("SELECT languages FROM calls WHERE languages != ''"):
            seen.update(row["languages"].split(","))
        return sorted(seen)


def _call(row: sqlite3.Row) -> dict:
    """A calls row as a dict, with its details (what the caller told the agent) parsed."""
    call = dict(row)
    for name in ("details", "usage"):
        try:
            call[name] = json.loads(call.get(name) or "null")
        except ValueError:
            call[name] = None
    return call


def _turn(row: sqlite3.Row) -> dict:
    turn = dict(row)
    turn.pop("call_id", None)
    for field in ("facts", "used", "guards", "timings"):
        try:
            turn[field] = json.loads(turn[field] or ("{}" if field == "timings" else "[]"))
        except ValueError:
            turn[field] = {} if field == "timings" else []
    turn["no_llm"] = bool(turn.get("no_llm"))
    return turn


_DEFAULT: OpsStore | None = None


def default_ops_store() -> OpsStore:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = OpsStore(Path(os.getenv("OPS_DB") or DEFAULT_DB))
    return _DEFAULT
