"""The test modes of the agent never spend on their own (21 Dec 2026). Offline: no network, nothing paid.

On 21 Dec starting `exotel_app.py --mode loopback` made its test prompt with the paid TTS because the
clip was not in the folder, and nobody had asked it to. Now:

  - load_or_make_clip(..., synthesize=False) never reaches the TTS: a missing clip is a chime made
    from nothing, nothing is written, and the log says how to record it;
  - loopback and transcribe start with synthesize=False, agent mode (the paid mode) as before, and
    PROMPT_SYNTHESIS=on is the one explicit way to let a test mode make its prompt;
  - starting loopback with its prompt missing opens no connection to anything outside this machine,
    does not call the TTS, and writes no file;
  - the default stays what it was for the callers that want the clip made (agent mode, test_templates).

    python test_loopback_no_paid.py
"""

import os
import socket
import sys
import tempfile
from pathlib import Path

from call_fakes import TMP  # noqa: F401,E402  (fake API keys first, and a throwaway database)

os.environ.update({"EXOTEL_ACCOUNT_SID": "sid-test", "EXOTEL_API_KEY": "key-test", "EXOTEL_API_TOKEN": "token-test",
                   "EXOTEL_STREAM_SECRET": "secret-test", "EXOTEL_PHONE_NUMBER": "0000000000",
                   "AGENT_DATABASE_URL": "", "CALLS_TO_PG": "0", "ROUTING": "off", "CREDITS": "0"})
os.environ.pop("PROMPT_SYNTHESIS", None)

from fastapi.testclient import TestClient  # noqa: E402

import exotel_app  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


class Tripwire:
    """While active: any connection to, or name lookup of, something that is not this machine is
    recorded and refused; the paid TTS call (exotel_app._synthesize_prompt) is recorded and refused."""

    def __init__(self) -> None:
        self.outside: list[str] = []
        self.synthesized: list[str] = []

    def __enter__(self):
        self.real_connect, self.real_lookup = socket.socket.connect, socket.getaddrinfo
        self.real_synth = exotel_app._synthesize_prompt
        tripwire = self

        def connect(sock, address, *a, **k):
            host = address[0] if isinstance(address, tuple) else str(address)
            if sock.family in (socket.AF_INET, socket.AF_INET6) and host not in ("127.0.0.1", "::1", "localhost", "0.0.0.0"):
                tripwire.outside.append(f"connect {address}")
                raise ConnectionRefusedError("blocked by the test: not this machine")
            return tripwire.real_connect(sock, address, *a, **k)

        def lookup(host, *a, **k):
            if host not in (None, "127.0.0.1", "::1", "localhost", "0.0.0.0", ""):
                tripwire.outside.append(f"lookup {host}")
                raise socket.gaierror("blocked by the test: not this machine")
            return tripwire.real_lookup(host, *a, **k)

        async def synth(text, voice):
            tripwire.synthesized.append(text)
            raise AssertionError("the paid TTS was asked for a test prompt")

        socket.socket.connect, socket.getaddrinfo = connect, lookup
        exotel_app._synthesize_prompt = synth
        return self

    def __exit__(self, *exc):
        socket.socket.connect, socket.getaddrinfo = self.real_connect, self.real_lookup
        exotel_app._synthesize_prompt = self.real_synth


def unit() -> None:
    print("a clip that is not recorded, in a test mode")
    employee = exotel_app.load_employee(exotel_app.load_settings())
    folder = Path(tempfile.mkdtemp(prefix="never_recorded_"))
    path = folder / "phone_test_prompt.wav"
    with Tripwire() as t:
        pcm = exotel_app.load_or_make_clip(path, "This is a test line.", employee.voice, synthesize=False)
    check("it is the chime, made from nothing", pcm == exotel_app._chime() and len(pcm) > 1000)
    check("  the TTS was never asked, nothing left the machine, no file was written",
          t.synthesized == [] and t.outside == [] and not path.exists() and not list(folder.iterdir()), (t.synthesized, t.outside))
    with Tripwire() as t:
        try:
            exotel_app.load_or_make_clip(path, "This is a test line.", employee.voice)
            asked = False
        except AssertionError:
            asked = True
        except Exception:
            asked = bool(t.synthesized)
    check("with the default (what agent mode and test_templates use), it still tries to make the clip", asked or t.synthesized != [])

    print("\nthe switch")
    for value, expected in (("", False), ("off", False), ("0", False), ("no", False), ("on", True), ("1", True), ("YES", True), ("true", True)):
        os.environ["PROMPT_SYNTHESIS"] = value
        check(f"  PROMPT_SYNTHESIS={value!r}: {'allowed' if expected else 'not allowed'}", exotel_app.prompt_synthesis_on() is expected)
    os.environ.pop("PROMPT_SYNTHESIS", None)
    check("  unset: not allowed", exotel_app.prompt_synthesis_on() is False)


def startup() -> None:
    print("\nstarting each mode (the clip loader is watched, nothing is made)")
    seen: list[tuple[str, bool]] = []
    real_loader = exotel_app.load_or_make_clip

    def spy(path, text, voice, *, synthesize=True):
        seen.append((Path(path).name, synthesize))
        return bytes(4800)

    exotel_app.load_or_make_clip = spy
    try:
        for mode, env, expected in (("loopback", None, False), ("transcribe", None, False), ("agent", None, True),
                                    ("loopback", "on", True), ("transcribe", "on", True), ("loopback", "off", False)):
            seen.clear()
            if env is None:
                os.environ.pop("PROMPT_SYNTHESIS", None)
            else:
                os.environ["PROMPT_SYNTHESIS"] = env
            with Tripwire() as t, TestClient(exotel_app.build_app(mode)):
                pass
            check(f"  {mode}{'' if env is None else f' with PROMPT_SYNTHESIS={env}'}: the prompt may be made by the TTS: {expected}",
                  seen and seen[0][1] is expected, seen)
            check(f"    and the start-up touched nothing outside this machine", t.outside == [] and t.synthesized == [], (t.outside, t.synthesized))
    finally:
        exotel_app.load_or_make_clip = real_loader
        os.environ.pop("PROMPT_SYNTHESIS", None)

    print("\nloopback, its prompt not recorded, the real loader")
    name = "zz_never_recorded_prompt.wav"
    real_prompt = exotel_app.PROMPTS["loopback"]
    exotel_app.PROMPTS["loopback"] = (real_prompt[0].with_name(name), real_prompt[1])
    clip = exotel_app.load_employee(exotel_app.load_settings()).clip_dir / name
    try:
        clip.unlink(missing_ok=True)
        with Tripwire() as t, TestClient(exotel_app.build_app("loopback")):
            pass
        check("it starts on the chime: the TTS not asked, nothing outside this machine, no file in the assets folder",
              t.synthesized == [] and t.outside == [] and not clip.exists(), (t.synthesized, t.outside, clip.exists()))
    finally:
        exotel_app.PROMPTS["loopback"] = real_prompt
        clip.unlink(missing_ok=True)


def main() -> None:
    unit()
    startup()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
