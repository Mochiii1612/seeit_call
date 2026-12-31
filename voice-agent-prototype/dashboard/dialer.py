"""The dialer (Phase 9c): places the queued callbacks (dashboard/calls_out.py) through Vobiz.

    calls = make_calls(settings)                       # OUTBOUND: off, mock or live
    placed = await dialer.dial_once(db, calls, settings, now)

Every DIAL_EVERY_S the dashboard asks Postgres for the calls due now (claim_due_callbacks in
migrations/0025: inside each business's hours and days, after the gap since its last try, with tries
left, not on the do-not-call list, from a live employee whose number is active and paid, with enough
credit, one at a time per business, OUTBOUND_MAX_LIVE at once in all). Each claimed call is placed
once ("Make a Call", https://www.vobiz.ai/docs/call/make-call.md, read 13 Dec 2026):

    POST /Account/{auth_id}/Call/  {"from": "<our number, digits>", "to": "<theirs>",
                                    "answer_url": OUTBOUND_ANSWER_URL + "?oc=<queue id>",
                                    "hangup_url": DASHBOARD_URL/vobiz/outbound-hangup/<id>/<token>",
                                    "time_limit": ..., "ring_timeout": ...}

  No "machine_detection" (since 28 Dec 2026): Vobiz's guess hung up on a real person who said a short "hello"
  and waited ("Machine Detected" 5 s after the answer, a test call to a student). Voicemail is rare on Indian
  mobiles; if one answers, the agent's silence handling ends the call within about a minute.

  - answered: the agent takes the call (voice_agent/outbound.py), and its record closes the queue row;
  - not answered (busy, no answer): Vobiz's hang-up callback reaches
    outbound_hangup_page, and the try is used: queued again after the gap, or given up after the last;
  - refused by Vobiz: 402 (our Vobiz wallet), 429 (too many calls) and "from number not owned" are
    ours, so the call goes back in the queue and the try is not counted (and we are alerted); any
    other 4xx gives it up. No answer at all, or a 5xx: whether the call went out is unknown, so it is
    never sent again; the hang-up callback, or the 20-minute sweep, settles it.

Our Vobiz wallet comes first (WalletGuard, with OUTBOUND=live). Below Rs 0 Vobiz fails outgoing calls
(support, 15 Dec 2026), and calls must never eat what our numbers' renewals need. So before claiming
anything, the wallet must hold what a number purchase must leave in it (wallets.purchase_floor: the
WALLET_FLOOR_RUPEES floor plus our renewals due in the next WALLET_RENEWAL_DAYS). If it doesn't, or it
can't be read, nothing is claimed: the calls wait in the queue with no try used, and we are alerted
(when it starts, then hourly). A reading is kept WALLET_CHECK_S.

Before each look, queue_reminders (migrations/0027) queues a reminder for each booked visit tomorrow,
in the businesses that turned reminders on; they are then claimed and placed like callbacks.

OUTBOUND=mock (a laptop only) places nothing: each try is answered "no answer" at once, so the queue
can be watched going through its tries.

The hang-up URL carries an HMAC of the queue id under CALLVILO_SECRET, so only Vobiz (which we gave
it to) can close a try. Vobiz signs its callbacks too (X-Vobiz-Signature); not checked yet.
"""

from __future__ import annotations

import hmac
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Callable

from dashboard import wallets
from dashboard.db import Database
from dashboard.task_runs import TaskRun
from dashboard.vobiz_api import E164_RE, Unclear, VobizError, _Http
from voice_agent import pricing
from voice_agent.action_tracking import class_name

log = logging.getLogger(__name__)
DIAL_EVERY_S = 30
TIME_LIMIT_S = 11 * 60  # Vobiz ends the call after this; the agent's own limit is 10 minutes
RING_LIMIT_S = 45  # stop ringing if they have not answered by then
# Sent as ring_timeout, never hangup_on_ring: hangup_on_ring counts from the start of ringing and ends
# the call then even when it was answered (14 Dec test call: answered, then cut 45 s after it began to
# ring, Vobiz's record "Scheduled Hangup", hangup_source Vobiz).
MIN_MINUTES = 2  # a business needs credit for this many minutes at the dearer rate to be called for
HANGUP_PATH = "/vobiz/outbound-hangup"
WALLET_CHECK_S = 300  # a reading of our Vobiz wallet is used this long (two GETs: balance, our numbers)
WALLET_ALERT_S = 3600  # while dialling is held for the wallet, we are told again this often


@dataclass
class WalletGuard:
    """Says whether our Vobiz wallet lets us dial now: "" if so, else why not. `reader`: Vobiz's
    read-only client (wallet(), owned_numbers()), None when Vobiz can't be read here; `gst`: the GST
    multiplier for renewals (1.18), a function so a bad rates file fails the check, not the start."""
    reader: object | None
    rules: wallets.WalletRules
    gst: Callable[[], Decimal]
    clock: Callable[[], float] = time.monotonic
    read_at: float | None = None
    why: str = ""
    alerted_at: float | None = None

    async def blocked(self) -> str:
        now = self.clock()
        if self.read_at is not None and now - self.read_at < WALLET_CHECK_S:
            return self.why
        self.read_at, self.why = now, await self._read()
        if not self.why:
            self.alerted_at = None
        return self.why

    async def _read(self) -> str:
        if self.reader is None:
            return "our Vobiz wallet can't be read here (VOBIZ_INVENTORY is mock)"
        try:
            balance = Decimal((await self.reader.wallet()).available)
            renewals = wallets.renewals_of(await self.reader.owned_numbers(), self.gst())
            keep = wallets.purchase_floor(self.rules, renewals, datetime.now(wallets.INDIA).date())
        except Exception as exc:  # noqa: BLE001 - unreadable: nobody is dialled
            return f"our Vobiz wallet could not be read ({type(exc).__name__}: {str(exc)[:120]})"
        if balance < keep:
            return (f"our Vobiz wallet holds {wallets.money(balance)}, under the {wallets.money(keep)} it must keep "
                    f"(the {wallets.money(Decimal(self.rules.floor_rupees))} floor and our number renewals due in "
                    f"{self.rules.renewal_days} days)")
        return ""

    def alert_due(self) -> bool:
        """True once when dialling is first held, then every WALLET_ALERT_S while it stays held."""
        now = self.clock()
        if self.alerted_at is None or now - self.alerted_at >= WALLET_ALERT_S:
            self.alerted_at = now
            return True
        return False


class NotPlaced(VobizError):
    """Vobiz said no. `retry`: ours to fix (wallet, rate, number), so the try does not count."""

    def __init__(self, message: str, retry: bool) -> None:
        super().__init__(message)
        self.retry = retry


def digits(e164: str) -> str:
    """+919876543210 -> 919876543210, as Vobiz's examples write numbers."""
    return e164.lstrip("+")


def token(secret: bytes, outbound_id: str) -> str:
    return hmac.new(secret, f"outbound-hangup:{outbound_id}".encode(), sha256).hexdigest()[:40]


def token_ok(secret: bytes, outbound_id: str, given: str) -> bool:
    return hmac.compare_digest(token(secret, outbound_id).encode(), (given or "").encode())


def request_body(*, from_e164: str, to_e164: str, answer_url: str, hangup_url: str) -> dict:
    return {"from": digits(from_e164), "to": digits(to_e164), "answer_url": answer_url, "answer_method": "POST",
            "hangup_url": hangup_url, "hangup_method": "POST",
            "time_limit": TIME_LIMIT_S, "ring_timeout": RING_LIMIT_S}


@dataclass
class MockCalls:
    """Vobiz's Make a Call in memory: nothing is dialled. `fail`: exceptions to raise, one per call."""
    placed: list[dict] = field(default_factory=list)
    fail: list = field(default_factory=list)
    mode = "mock"

    async def make_call(self, body: dict) -> str:
        if self.fail:
            exc = self.fail.pop(0)
            if exc is not None:
                raise exc
        self.placed.append(body)
        return f"mock-{uuid.uuid4()}"


class LiveCalls(_Http):
    """Vobiz's Make a Call: sent once, never retried here."""
    mode = "live"

    async def make_call(self, body: dict) -> str:
        if not (E164_RE.fullmatch("+" + body["from"]) and E164_RE.fullmatch("+" + body["to"])):
            raise NotPlaced("not a phone number", retry=False)
        status, answer = await self._request("POST", "/Call/", what="make call", body=body)
        if status in (200, 201):
            request_uuid = answer.get("request_uuid") if isinstance(answer, dict) else None
            if not request_uuid:
                raise Unclear("Vobiz took the call without a request id")
            return str(request_uuid)[:100]
        text = str(answer.get("error") or answer.get("message") or "") if isinstance(answer, dict) else ""
        if status == 402:
            raise NotPlaced("Our Vobiz balance is too low to call", retry=True)
        if status == 429:
            raise NotPlaced("Vobiz says too many calls; trying again later", retry=True)
        if status in (401, 403):
            raise NotPlaced("Vobiz refused our keys", retry=True)
        if "not owned" in text.lower():
            raise NotPlaced("Vobiz says the number we call from is not ours yet", retry=True)
        if status >= 500:
            raise Unclear(f"Vobiz answered HTTP {status}")
        raise NotPlaced(f"Vobiz would not place the call (HTTP {status})", retry=False)


def make_calls(settings, *, transport=None):
    if settings.outbound == "live":
        return LiveCalls(settings.vobiz_auth_id, settings.vobiz_auth_token, transport=transport)
    return MockCalls()


def min_balance(prices: pricing.Pricing | None) -> int:
    """The credit a business needs to be called for: MIN_MINUTES at its dearest rate (paise)."""
    return MIN_MINUTES * max(prices.per_minute.values()) if prices else 0


# What Vobiz's own refusals say, in words that are ours (the messages below are fixed strings of LiveCalls.make_call): a task run keeps
# these, never the provider's text.
REFUSAL_DETAIL = {"Our Vobiz balance is too low to call": "our provider balance was too low",
                  "Vobiz says too many calls; trying again later": "the provider said too many calls at once",
                  "Vobiz refused our keys": "the provider refused our login",
                  "Vobiz says the number we call from is not ours yet": "the number we call from is not ours at the provider yet",
                  "not a phone number": "the number was not a valid phone number"}


# Why a claimed Pipeline call was not dialled after all (migrations/0088 pipeline_call_hold).
HELD = {"gone": "its to-do was closed", "no_contact": "they asked not to be contacted", "stopped": "its run was stopped",
        "paused": "its run is paused", "rule_off": "its rule is switched off"}


def note_attempt(attempts: list | None, calls, row, now: datetime, began_at: float, began: float, error: BaseException | None) -> None:
    """TASK_RUNS: one finished attempt, noted in memory the moment Vobiz has answered (or not), BEFORE any bookkeeping of the queue row, so
    it exists even if that bookkeeping then fails. A claim is not an attempt and is never noted; nor is a call in mock mode (nobody is
    dialled). Never raises, and never changes what dial_once does: the list is written after the pass (dashboard/task_runs.py)."""
    if attempts is None or getattr(calls, "mode", "") == "mock":
        return
    try:
        number = int(row["attempts"])
        if error is None:
            status, category, summary, detail = "succeeded", "", f"Vobiz accepted the call (try {number})", ""
        elif isinstance(error, NotPlaced):
            status, category = "failed", "refused"
            summary = ("Vobiz refused the call: back in the queue, the try does not count" if error.retry
                       else "Vobiz refused the call: given up")
            http = re.search(r"HTTP (\d{3})", str(error))
            detail = REFUSAL_DETAIL.get(str(error)) or (f"the provider answered HTTP {http.group(1)}" if http else "")
        elif isinstance(error, VobizError):
            status, category = "failed", "unclear"
            summary = "Vobiz's answer was unclear: the call may have gone out, so it is not sent again"
            http = re.search(r"HTTP (\d{3})", str(error))
            detail = f"the provider answered HTTP {http.group(1)}" if http else "no usable answer from the provider"
        else:
            status, category, summary, detail = "failed", "internal_error", "the dialler failed while placing the call", class_name(error)
        attempts.append(TaskRun.build(row["workspace_id"], "worker.dialer", status, began_at, (time.monotonic() - began) * 1000,
                                      "outbound_call", subject_id=row["id"], attempt_no=number, category=category, summary=summary,
                                      detail=detail, key=f"try:{row['id']}:{int(now.timestamp() * 1_000_000)}", resolve="outbound_call"))
    except Exception:  # noqa: BLE001 - recording is only a record; the call has been placed (or not) either way
        pass


async def dial_once(db: Database, calls, settings, prices: pricing.Pricing | None,
                    now: datetime | None = None, alert=None, guard: WalletGuard | None = None,
                    attempts: list | None = None) -> list[tuple[str, str]]:
    """One look: claims the calls due and places each. Returns (queue id, what happened) per call;
    ("wallet", why) when our Vobiz wallet held every call back (`guard`, given with OUTBOUND=live).
    `attempts` (TASK_RUNS, dashboard/task_runs.py): a list the finished attempts are appended to; None leaves everything as it was."""
    now = now or datetime.now(timezone.utc)
    if settings.credits_on and prices is None:  # no rate, so no credit check: better nobody is called
        raise RuntimeError("pricing.json is unusable, so credit can't be checked; nobody dialled")
    async with db.identity() as q:
        await q.one("SELECT queue_reminders(%(now)s) AS n", now=now)  # tomorrow's visits (Phase 9d)
    if guard is not None and (why := await guard.blocked()):
        if alert is not None and guard.alert_due():
            await alert(f"outbound calls held: {why}. Calls wait in the queue, no tries used; dialling "
                        f"resumes by itself within {WALLET_CHECK_S // 60} minutes of a top-up.")
        return [("wallet", f"nobody dialled: {why}")]
    async with db.identity() as q:
        due = await q.all("SELECT * FROM claim_due_callbacks(%(now)s, %(live)s, %(min)s, %(check)s)",
                          now=now, live=settings.outbound_max_live, min=min_balance(prices),
                          check=settings.credits_on)
    out = []
    for row in due:
        oid = str(row["id"])
        # Paused, stopped, switched off or ticked off since the claim (a moment ago, or while the calls before this one
        # were placed): not dialled, the try does not count (migrations/0088)
        async with db.identity() as q:
            held = (await q.one("SELECT outbound_release_held(%(id)s) AS why", id=row["id"]))["why"]
        if held:
            out.append((oid, f"not dialled: {HELD.get(held, held)}"))
            continue
        body = request_body(from_e164=row["from_number"], to_e164=row["to_number"],
                            answer_url=f"{settings.outbound_answer_url or 'https://mock.invalid/vobiz/answer/x'}?oc={oid}",
                            hangup_url=f"{settings.dashboard_url.rstrip('/')}{HANGUP_PATH}/{oid}/{token(settings.secret, oid)}")
        began_at, began = time.time(), time.monotonic()
        try:
            request_uuid = await calls.make_call(body)
        except NotPlaced as exc:
            note_attempt(attempts, calls, row, now, began_at, began, exc)
            async with db.identity() as q:
                await q.one("SELECT outbound_not_placed(%(id)s, %(why)s, %(retry)s) AS s", id=row["id"],
                            why=str(exc), retry=exc.retry)
            try:  # a Pipeline call's outcome: failed (29 Dec 2026)
                from dashboard import pipeline_outcomes
                await pipeline_outcomes.record_try(db, row["workspace_id"], oid, "failed", why=str(exc))
            except Exception as err:  # noqa: BLE001 - the outcome is a record; the dialling goes on
                log.warning("outbound %s: outcome not written: %s", oid[:8], type(err).__name__)
            out.append((oid, f"not placed: {exc}" + (" (back in the queue)" if exc.retry else " (given up)")))
            if exc.retry and alert is not None:
                await alert(f"a callback could not be placed: {exc}")
            continue
        except (Unclear, VobizError) as exc:  # it may have gone out: never sent twice
            note_attempt(attempts, calls, row, now, began_at, began, exc)
            out.append((oid, f"unclear: {exc}; left for the hang-up callback or the 20-minute sweep"))
            continue
        except Exception as exc:  # noqa: BLE001 - not Vobiz's doing: noted, and raised exactly as before
            note_attempt(attempts, calls, row, now, began_at, began, exc)
            raise
        note_attempt(attempts, calls, row, now, began_at, began, None)
        async with db.identity() as q:
            await q.one("SELECT outbound_placed(%(id)s, %(uuid)s) AS ok", id=row["id"], uuid=request_uuid)
        if calls.mode == "mock":  # nobody was dialled: the try comes back unanswered
            async with db.identity() as q:
                await q.one("SELECT outbound_hangup(%(id)s) AS s", id=row["id"])
            out.append((oid, "mock: nobody dialled, counted as no answer"))
        else:
            out.append((oid, f"placed (try {row['attempts']}), Vobiz request {request_uuid[:8]}"))
    return out


async def hung_up_why(db: Database, outbound_id: str, why: str, cause: str, final: bool) -> tuple[str | None, object]:
    """hung_up with what Vobiz said (29 Dec 2026, dashboard/pipeline_outcomes.py hangup_status): the queue row's new
    status and its workspace, or (None, None) when there was nothing to do. `final`: not tried again (a number
    that doesn't exist)."""
    async with db.identity() as q:
        row = await q.one("SELECT * FROM outbound_hangup_why(%(id)s, %(why)s, %(cause)s, %(final)s)", id=outbound_id,
                          why=why, cause=cause, final=final)
    return (row["status"], row["workspace_id"]) if row else (None, None)


async def hung_up(db: Database, outbound_id: str) -> str | None:
    """Vobiz says the call ended. If it was never answered, the try is used; returns the queue row's
    new status, or None when there was nothing to do (answered: the agent's record closes it)."""
    async with db.identity() as q:
        row = await q.one("SELECT outbound_hangup(%(id)s) AS s", id=outbound_id)
    return row["s"] if row else None
