"""A 429 from Groq is logged with its body, which names the limit that was hit. No network:
Groq is an httpx stand-in that answers 429 once, then streams a reply.

    python test_groq_429.py
"""

import asyncio
import json
import logging
import re
import sys

import httpx

from voice_agent.llm import GroqLLM

failures = 0
# The shape of Groq's real 429 body; the organisation id is made up.
LIMITED = {"error": {"message": "Rate limit reached for model `openai/gpt-oss-120b` in organization "
                                "`org_01abcdefghijklmnop` service tier `on_demand` on tokens per minute (TPM): "
                                "Limit 8000, Used 6919, Requested 2264. Please try again in 8.85s.",
                     "type": "tokens", "code": "rate_limit_exceeded"}}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def chunk(delta: dict, finish: str | None = None) -> str:
    return "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0,
                                  "model": "openai/gpt-oss-120b",
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def main() -> None:
    requests: list[httpx.Request] = []

    def groq(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:  # Retry-After as Groq sends it, shortened so the test is quick
            return httpx.Response(429, json=LIMITED, headers={"retry-after": "0.05"})
        body = chunk({"role": "assistant", "content": "Hello"}) + chunk({"content": " there."}) \
            + chunk({}, "stop") + "data: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    lines = Lines()
    for name in ("voice_agent.llm", "groq"):
        logging.getLogger(name).addHandler(lines)
        logging.getLogger(name).setLevel(logging.INFO)

    llm = GroqLLM("groq-test", transport=httpx.MockTransport(groq))
    print("a request that gets a 429, then succeeds on the SDK's retry")
    reply = "".join([d async for d in llm.stream_reply([{"role": "user", "content": "hi"}])])
    await llm.aclose()
    check("the reply still streams after the retry", reply == "Hello there.", reply)
    check("two requests: the 429 and the retry", len(requests) == 2, len(requests))
    logged = [line for line in lines.lines if "429" in line]
    check("one log line for the 429", len(logged) == 1, lines.lines)
    line = logged[0] if logged else ""
    check("it says which limit: tokens per minute, with the numbers",
          "tokens per minute (TPM): Limit 8000, Used 6919, Requested 2264" in line, line)
    check("and the error type", re.search(r'"type":\s*"tokens"', line) is not None, line)
    check("the organisation id is masked", "org_01abcdefghijklmnop" not in line and "org_***" in line, line)
    check("the SDK's own retry line is still there", any("Retrying request" in l for l in lines.lines), lines.lines)
    check("nothing is logged for the successful response", not any("200" in l for l in logged), logged)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
