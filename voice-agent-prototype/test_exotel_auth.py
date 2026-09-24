"""Checks that the AgentStream endpoint refuses anyone without credentials.

    python test_exotel_auth.py                                  # ws://127.0.0.1:8080
    python test_exotel_auth.py wss://<tunnel-host>/exotel/stream

The endpoint is a public URL. Once the STT/LLM/TTS pipeline is behind it, every
connection spends Sarvam, Groq and Cartesia credits, so an open socket is a bill anyone
can run up. Exotel authenticates with Basic auth (from a wss://user:pass@host applet URL);
?token= is the fallback, because Exotel's own docs warn that query parameters are
sometimes mangled.

The last test in this file is the full loopback from test_exotel_loopback.py, run with
credentials, to show that authentication changed nothing else about the call.
"""

import asyncio
import base64
import sys

import websockets

import test_exotel_loopback
from voice_agent.config import load_exotel_settings

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def basic(user: str, password: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


async def connects(url: str, headers: dict | None = None) -> tuple[bool, object]:
    """Try the handshake. Returns (accepted, status code or error)."""
    try:
        async with websockets.connect(url, open_timeout=15, additional_headers=headers or {}):
            return True, "connected"
    except websockets.InvalidStatus as exc:
        return False, exc.response.status_code
    except Exception as exc:  # noqa: BLE001 - any refusal is still a refusal, but name it
        return False, f"{type(exc).__name__}: {exc}"


async def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:8080/exotel/stream"
    settings = load_exotel_settings()
    secret = settings.stream_secret
    print(f"target {url}")

    print("\nrefused")
    for label, headers, suffix in [
        ("no Authorization header at all", None, ""),
        ("empty Basic credentials", basic("", ""), ""),
        ("right shape, wrong password", basic("exotel", "not-the-secret"), ""),
        ("the Exotel API key used as the password", basic("exotel", settings.api_key), ""),
        ("a Bearer token instead of Basic", {"Authorization": f"Bearer {secret}"}, ""),
        ("the secret in the wrong query parameter", None, "?secret=" + secret),
        ("a wrong ?token", None, "?token=not-the-secret"),
    ]:
        accepted, detail = await connects(url + suffix, headers)
        check(f"{label} -> refused with 401", not accepted and detail == 401, detail)

    print("\naccepted")
    for label, headers, suffix in [
        ("the shared secret as the Basic password", basic("exotel", secret), ""),
        ("any username, as long as the password is right", basic("someone-else", secret), ""),
        ("the Exotel API token as the password", basic(settings.api_key, settings.api_token), ""),
        ("?token= with the shared secret", None, "?token=" + secret),
    ]:
        accepted, detail = await connects(url + suffix, headers)
        check(f"{label} -> connects", accepted, detail)

    print("\nan authenticated call still behaves exactly as before")
    await test_exotel_loopback.simulate(url, return_marks=True, headers=basic("exotel", secret))
    failed_after = test_exotel_loopback.failures

    total = failures + failed_after
    print(f"\n{'all checks passed' if not total else f'{total} FAILED'}")
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    asyncio.run(main())
