"""The internal ops dashboard: what happened on each call, live, while it happens.

Mounted on whichever app is running the calls, so there is one page to watch:

    from voice_agent.ops import bus, mount_ops
    mount_ops(app)                 # adds /ops, /ops/state, /ops/stream, /ops/facts

    bus.call_started("abc", source="phone", caller="08125…", callee="0404…")
    bus.turn_started("abc", 1, transcript="what time do you open?", ...)
    bus.turn_reply("abc", 1, reply="We're open ten to seven.", used=["f2-431"])
    bus.turn_timings("abc", 1, {"llm_first_ms": 480, ...})

The live view is in memory (the last MAX_CALLS calls and one queue per open page); every
update is also written to SQLite (voice_agent/ops_store.py), so the history survives a
restart and can be searched and exported. Call records are callers' own words: they are kept
for OpsStore.KEEP_DAYS and pruned at startup.

This is a debugging tool for us, not the customer dashboard: no login and no accounts. It
shows real callers' transcripts, so it is not exposed to the internet -- Caddy refuses /ops
from outside, and it is reached over an SSH tunnel (see the README).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from voice_agent import call_cost
from voice_agent.facts import default_store
from voice_agent.ops_store import KEEP_DAYS, default_ops_store

logger = logging.getLogger(__name__)
PAGE = Path(__file__).resolve().parent.parent / "web" / "ops.html"
MAX_CALLS = 20
KEEPALIVE_S = 15.0  # an SSE comment, so a proxy does not close an idle dashboard


class OpsBus:
    def __init__(self, max_calls: int = MAX_CALLS) -> None:
        self.calls: OrderedDict[str, dict] = OrderedDict()
        self._subscribers: set[asyncio.Queue] = set()
        self._max = max_calls
        self._store = None  # set by mount_ops; the bus works without one (tests, local runs)

    def persist_to(self, store) -> None:
        """Write every update to `store`, and show its recent calls in the live view."""
        self._store = store
        for call in store.recent(self._max):
            self.calls.setdefault(call["id"], call)

    def forget(self, call_id: str) -> bool:
        """Drops a call from the live view (call deletion): it is not shown, and not written again. True if it was there."""
        return self.calls.pop(call_id, None) is not None

    # ------------------------------------------------------------------ writing

    def call_started(self, call_id: str, *, source: str, caller: str = "", callee: str = "",
                     test: bool = False) -> None:
        """test: a browser test call (voice_agent/test_calls.py), shown live but never stored."""
        self.calls[call_id] = {"id": call_id, "source": source, "caller": caller, "callee": callee,
                               "started": time.time(), "ended": None, "summary": "", "turns": []}
        if test:
            self.calls[call_id]["test"] = True
        self.calls.move_to_end(call_id)
        while len(self.calls) > self._max:
            self.calls.popitem(last=False)
        self._publish(call_id)

    def turn_started(self, call_id: str, n: int, **fields: Any) -> None:
        call = self.calls.get(call_id)
        if call is None:
            self.call_started(call_id, source="unknown")
            call = self.calls[call_id]
        turn = {"n": n, "at": time.time(), "transcript": "", "stt_language": "", "language": "",
                "facts": [], "used": [], "reply": "", "raw": "", "guards": [], "timings": {},
                "audio_s": None}
        turn.update(fields)
        call["turns"].append(turn)
        self._publish(call_id)

    def turn_update(self, call_id: str, n: int, **fields: Any) -> None:
        turn = self._turn(call_id, n)
        if turn is None:
            return
        guards = fields.pop("guards", None)
        turn.update(fields)
        if guards:
            turn["guards"] = turn["guards"] + [g for g in guards if g not in turn["guards"]]
        self._publish(call_id)

    def call_ended(self, call_id: str, summary: str = "") -> None:
        call = self.calls.get(call_id)
        if call is None:
            return
        call["ended"], call["summary"] = time.time(), summary
        self._publish(call_id)

    def call_details(self, call_id: str, details: list[dict]) -> None:
        """What the caller told the agent, noted after the call (voice_agent/details.py):
        [{"key": "name", "label": "Name", "value": "Ravi"}, ...], a value None when not given."""
        call = self.calls.get(call_id)
        if call is None:
            return
        call["details"] = details
        self._publish(call_id)

    def call_usage(self, call_id: str, uses: list[dict]) -> None:
        """What the call used (voice_agent/call_cost.py, Use.as_dict()), noted when it has ended."""
        call = self.calls.get(call_id)
        if call is None:
            return
        call["usage"] = uses
        priced(call)
        self._publish(call_id)

    def _turn(self, call_id: str, n: int) -> dict | None:
        call = self.calls.get(call_id)
        if call is None:
            return None
        return next((t for t in call["turns"] if t["n"] == n), None)

    # ------------------------------------------------------------------ reading

    def snapshot(self) -> list[dict]:
        return list(reversed(self.calls.values()))

    def _publish(self, call_id: str) -> None:
        call = self.calls.get(call_id)
        if call is None:
            return
        if self._store is not None and not call.get("test"):
            try:
                self._store.save_call(call)
            except Exception:  # a dashboard problem must never interrupt a call
                logger.exception("could not save call %s", call_id)
        message = json.dumps({"call": call}, ensure_ascii=False, default=str)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:  # a page that stopped reading must not block a call
                self._subscribers.discard(queue)

    async def stream(self):
        """Server-sent events: the current calls first, then every update as it happens."""
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        try:
            for call in self.snapshot():
                yield _sse(json.dumps({"call": call}, ensure_ascii=False, default=str))
            while True:
                try:
                    yield _sse(await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_S))
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(queue)


def priced(call: dict | None) -> dict | None:
    """The call with its cost (call_cost.price of its usage, at today's rates), if it has usage."""
    if call and call.get("usage"):
        try:
            call["cost"] = call_cost.price([call_cost.Use.from_dict(u) for u in call["usage"]]).as_dict()
        except Exception:  # noqa: BLE001 - a broken rates file must not break the ops page
            logger.exception("could not price call %s", call.get("id"))
    return call


def _sse(data: str) -> str:
    return f"data: {data}\n\n"


bus = OpsBus()


def mount_ops(app, store=None) -> None:
    """Add the dashboard, the history and the fact-store API to a FastAPI app.

    `store`: the fact store the dashboard shows and edits, the answering employee's own
    (voice_agent/employee.py, active_store); Trana's when not given.
    """
    store = store if store is not None else default_store()
    history = default_ops_store()
    dropped = history.prune()
    if dropped:
        logger.info("ops history: dropped %d call(s) older than %d days", dropped, KEEP_DAYS)
    bus.persist_to(history)

    @app.get("/ops", include_in_schema=False)
    async def ops_page() -> FileResponse:
        return FileResponse(PAGE)

    @app.get("/ops/state", include_in_schema=False)
    async def ops_state() -> JSONResponse:
        return JSONResponse({"calls": [priced(c) for c in bus.snapshot()], "employee": store.employee,
                             "facts": [f.as_dict() for f in store.facts],
                             "languages": history.languages()})

    @app.get("/ops/calls", include_in_schema=False)
    async def ops_calls(since: float | None = None, until: float | None = None, language: str = "",
                        risk: bool = False, guard: str = "", q: str = "", limit: int = 50) -> JSONResponse:
        """Call summaries for the history list: date range, language, a guard, free text."""
        return JSONResponse({"calls": [priced(c) for c in history.search(
            since=since, until=until, language=language, risk=risk, guard=guard, text=q, limit=min(limit, 200))]})

    @app.get("/ops/call/{call_id}", include_in_schema=False)
    async def ops_call(call_id: str) -> JSONResponse:
        call = priced(history.get(call_id) or bus.calls.get(call_id))
        return JSONResponse(call or {}, status_code=200 if call else 404)

    @app.get("/ops/call/{call_id}/export", include_in_schema=False)
    async def ops_export(call_id: str) -> Response:
        """The whole record as a JSON file: transcript, facts, guards, timings."""
        call = history.get(call_id) or bus.calls.get(call_id)
        if not call:
            return JSONResponse({"error": "no such call"}, status_code=404)
        body = json.dumps(call, ensure_ascii=False, indent=1, default=str)
        return Response(body, media_type="application/json", headers={
            "Content-Disposition": f'attachment; filename="call-{call_id[:16]}.json"'})

    @app.get("/ops/stream", include_in_schema=False)
    async def ops_stream() -> StreamingResponse:
        return StreamingResponse(bus.stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/ops/facts", include_in_schema=False)
    async def ops_facts(request: Request) -> JSONResponse:
        body = await request.json()
        if body.get("delete"):
            store.delete(body["delete"])
        else:
            keywords = body.get("keywords") or []
            if isinstance(keywords, str):
                keywords = [k for k in keywords.replace("\n", ",").split(",")]
            store.upsert(body.get("topic", ""), body.get("text", ""), keywords, body.get("id", ""))
        return JSONResponse({"employee": store.employee, "facts": [f.as_dict() for f in store.facts]})

    @app.post("/ops/test", include_in_schema=False)
    async def ops_test(request: Request) -> JSONResponse:
        """What the fact store would give the LLM for a question, without making a call."""
        question = (await request.json()).get("question", "")
        hits = store.search(question)
        return JSONResponse({"question": question, "facts": [h.as_dict() for h in hits],
                             "prompt": store.prompt(hits)})
