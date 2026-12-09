"""A paid service a call depends on has stopped serving this agent: its credit is used up, or
it refused the API key. Neither gets better by trying again in the same call.

On 9 Dec 2026 from 19:55 Sarvam answered every call's speech recognition with
"quota_exceeded: Credits exhausted". The greeting is a recorded clip, so callers still heard
it; then the agent heard nothing they said and only asked "are you there?" until they hung
up. Now the call plays the cached call-back line and ends (exotel_app.py, provider_failed),
the log says what failed in one line, the call's record carries it (calls.failure), and the
dashboard's Home shows it in red until a call goes through again.

Recognised from the error itself: Sarvam's codes (quota_exceeded on the speech websockets,
insufficient_quota_error and invalid_api_key_error on its REST API), OpenAI-style codes
(Groq), and HTTP 401, 402 and 403 when a request or a websocket handshake is refused. A rate
limit (too many requests a minute) is NOT one of these: it passes, and the call goes on as
before.
"""

from __future__ import annotations

from dataclasses import dataclass

CREDIT = "credit exhausted"
KEY = "API key refused"

_CREDIT_WORDS = ("quota_exceeded", "insufficient_quota", "credits exhausted", "credit exhausted",
                 "out of credits", "insufficient credit", "insufficient balance", "exceeded your current quota",
                 "credits limit reached")  # Cartesia: "Model credits limit reached" (HTTP 402)
_KEY_WORDS = ("invalid_api_key", "invalid api key", "api key is invalid", "invalid subscription key",
              "unauthorized", "authentication failed", "authentication_error")

# Where each provider's key is changed on the server, for the log line.
FIX = {"Sarvam": "replace the agent's key: ./deploy.sh agent-sarvam-key",
       "Cartesia": "top up Cartesia (play.cartesia.ai) or replace the key: ./deploy.sh cartesia-key"}


@dataclass(frozen=True)
class Failure:
    provider: str  # "Sarvam", "Groq", "Cartesia"
    kind: str      # CREDIT or KEY
    service: str   # what stopped: "speech recognition", "the LLM", "the voice"
    detail: str    # the error as the provider gave it, for the log

    @property
    def headline(self) -> str:
        """What the dashboard shows after "Calls are failing: ", e.g. "Sarvam credit exhausted"."""
        return f"{self.provider} {self.kind}"

    @property
    def fix(self) -> str:
        return FIX.get(self.provider, f"check {self.provider}'s account and the agent's key for it")


def _chain(exc: BaseException):
    """`exc`, what caused it, and what it groups, each once."""
    seen: set[int] = set()
    todo = [exc]
    while todo:
        e = todo.pop(0)
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        todo += [e.__cause__, e.__context__, *getattr(e, "exceptions", ())]


def _status(e: BaseException) -> int | None:
    for status in (getattr(e, "status_code", None), getattr(getattr(e, "response", None), "status_code", None),
                   getattr(e, "status", None)):
        if isinstance(status, int):
            return status
    return None


def kind_of(exc: BaseException) -> str | None:
    """CREDIT, KEY, or None when `exc` is any other error (a rate limit, a timeout, a bug)."""
    statuses = []
    for e in _chain(exc):
        text = f"{e} {getattr(e, 'body', '') or ''} {getattr(e, 'code', '') or ''}".lower()
        if any(w in text for w in _CREDIT_WORDS):
            return CREDIT
        if any(w in text for w in _KEY_WORDS):
            return KEY
        statuses.append(_status(e))
    if 402 in statuses:
        return CREDIT
    if 401 in statuses or 403 in statuses:
        return KEY
    return None


def classify(exc: BaseException, provider: str, service: str) -> Failure | None:
    kind = kind_of(exc)
    return Failure(provider, kind, service, f"{type(exc).__name__}: {exc}"[:300]) if kind else None


def tag(exc: BaseException, provider: str, service: str) -> BaseException:
    """Marks `exc` with the Failure it is, if it is one and nothing it came from is marked yet:
    an LLM error that surfaces through the TTS (the reply's text feeds it) stays the LLM's."""
    if found(exc) is None and (failure := classify(exc, provider, service)) is not None:
        try:
            exc.callvilo_failure = failure
        except AttributeError:  # an exception type with __slots__
            pass
    return exc


def found(exc: BaseException) -> Failure | None:
    """The Failure tag() put on `exc` or on anything in its chain."""
    for e in _chain(exc):
        if isinstance(failure := getattr(e, "callvilo_failure", None), Failure):
            return failure
    return None
