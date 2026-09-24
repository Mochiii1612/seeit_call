"""Local web UI for the voice agent.

    ./venv/bin/python web_app.py              # then open http://127.0.0.1:8000
    ./venv/bin/python web_app.py --port 8080

The page is a live view of the call, not a replacement for its audio: the microphone
and speaker stay on this machine, exactly as in the terminal version. The page shows
each finalized transcript, each reply as it streams, and the stage timings, and has
Start and Stop buttons.

The pipeline itself is untouched. Each turn is main.run_turn(), repeated until the
caller hangs up, sharing one Conversation so the agent remembers the call so far. Its
`emit` callback is how events reach the page. The terminal log is still printed to this
server's console.
"""

import argparse
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

import main
from voice_agent.audio import SpeakerPlayer
from voice_agent.conversation import Conversation
from voice_agent.exit_intent import ExitMatch
from voice_agent.facts import Hit, default_store
from voice_agent.ops import bus, mount_ops
from voice_agent.ops import bus, mount_ops
from voice_agent.stt import STTEvent
from voice_agent.tts import SAMPLE_RATE

logger = logging.getLogger("web_app")

HOST = "127.0.0.1"
DEFAULT_PORT = 8000
PAGE = Path(__file__).parent / "web" / "index.html"
MAX_HISTORY = 5000

# Stable keys for the page, so it doesn't depend on the human-readable stage labels.
STAGE_KEYS = {
    getattr(main, name): name.lower()
    for name in (
        "MIC_OPEN", "FIRST_AUDIO", "SPEECH_START", "USER_STOPPED", "VAD_END", "TRANSCRIPT",
        "EXIT_CHECK", "LLM_REQUEST", "GOODBYE", "CALL_ENDED", "LLM_FIRST", "LLM_DONE", "SANITIZED",
        "TTS_FIRST", "PLAYING", "TTS_DONE", "PLAYBACK_DONE",
    )
}


def allowed_origins(port: int) -> set[str]:
    return {f"http://{HOST}:{port}", f"http://localhost:{port}"}


class CallSession:
    """Runs the call loop and fans its events out to every open page.

    One call at a time: there is one microphone. Events of the current (or last) call
    are kept, so a page opened or reloaded mid-call shows the conversation so far.
    """

    def __init__(self) -> None:
        self.state = "idle"  # idle | running | hanging_up
        self.history: list[dict] = []
        self._clients: set[asyncio.Queue] = set()
        self._call: asyncio.Task | None = None
        self._turn: asyncio.Task | None = None
        self._last_language: str | None = None
        self._conversation = Conversation()
        self._ops_id, self._ops_turn = "", 0

    # -- events ------------------------------------------------------------

    def publish(self, event: dict) -> None:
        """Pipeline event sink. Must never raise into the pipeline."""
        try:
            self._to_ops(event)
            if event["type"] == "stage":
                event = {**event, "key": STAGE_KEYS.get(event["stage"], "other")}
            elif event["type"] == "user":
                self._last_language = event.get("language")
            elif event["type"] == "hangup" and self.state == "running":
                # From here on the goodbye is playing; Stop must not cut it off.
                self._set_state("hanging_up")
            self._send(event, record=True)
        except Exception:
            logger.exception("Failed to publish event %r", event)

    def _to_ops(self, event: dict) -> None:
        """Mirror the call onto the ops dashboard, which the phone agent also feeds."""
        kind = event["type"]
        if kind == "call_started":
            self._ops_id, self._ops_turn = f"mic-{int(time.time())}", 0
            bus.call_started(self._ops_id, source="mic")
        elif not self._ops_id:
            return
        elif kind == "turn_started":
            self._ops_turn = event["turn"]
            bus.turn_started(self._ops_id, self._ops_turn)
        elif kind == "user":
            bus.turn_update(self._ops_id, self._ops_turn, transcript=event.get("text", ""),
                            stt_language=event.get("language") or "")
        elif kind == "facts":
            bus.turn_update(self._ops_id, self._ops_turn, facts=event.get("facts") or [])
        elif kind == "agent_done":
            spoken = event.get("spoken", "")
            bus.turn_update(self._ops_id, self._ops_turn, reply=spoken, raw=event.get("raw", ""),
                            used=default_store().used(self._ops_hits(), spoken),
                            guards=["token cap: trimmed to a whole sentence"] if event.get("truncated") else [])
        elif kind == "hangup":
            bus.turn_update(self._ops_id, self._ops_turn,
                            guards=[f"exit intent matched {event.get('phrase', '')!r}"]
                            if event.get("reason") == "voice" else ["hung up from the page"])
        elif kind == "call_ended":
            bus.call_ended(self._ops_id, event.get("reason", ""))
            self._ops_id = ""

    def _ops_hits(self) -> list:
        """The Hit objects behind the facts shown for this turn, to judge which were used."""
        call = bus.calls.get(self._ops_id)
        turn = next((t for t in call["turns"] if t["n"] == self._ops_turn), None) if call else None
        by_id = {f.id: f for f in default_store().facts}
        return [Hit(by_id[f["id"]], f.get("score", 0), f.get("matched", []))
                for f in (turn or {}).get("facts", []) if f["id"] in by_id]

    def _send(self, event: dict, record: bool) -> None:
        if record:
            self.history.append(event)
            del self.history[:-MAX_HISTORY]
        for queue in self._clients:
            queue.put_nowait(event)

    def _set_state(self, state: str) -> None:
        self.state = state
        self._send({"type": "state", "state": state}, record=False)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        queue.put_nowait({"type": "hello", "state": self.state})
        for event in self.history:
            queue.put_nowait(event)
        self._clients.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._clients.discard(queue)

    # -- control -----------------------------------------------------------

    def start(self) -> None:
        if self.state != "idle":
            return
        self.history.clear()
        self._last_language = None
        self._conversation = Conversation()  # every call starts with no memory
        self._ops_id, self._ops_turn = "", 0
        self._set_state("running")
        self.publish({"type": "call_started", "at": round(time.time() * 1000)})
        self._call = asyncio.create_task(self._run_call())

    def stop(self) -> None:
        """Hang up from the page: end the current turn, then say the cached goodbye."""
        if self.state != "running" or self._turn is None or self._turn.done():
            return
        self.publish({"type": "hangup", "reason": "button"})
        self._turn.cancel()

    async def shutdown(self) -> None:
        if self._call is not None and not self._call.done():
            self._call.cancel()
            await asyncio.gather(self._call, return_exceptions=True)

    async def _run_call(self) -> None:
        reason = "voice"
        try:
            turn = 0
            while True:
                turn += 1
                self.publish({"type": "turn_started", "turn": turn})
                self._turn = asyncio.create_task(
                    main.run_turn(emit=self.publish, conversation=self._conversation)
                )
                try:
                    keep_going = await self._turn
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise  # the server is shutting down, not the Stop button
                    # Cancelling the turn has already closed its mic, speaker, Sarvam and
                    # Cartesia connections (and told Cartesia to stop generating).
                    reason = "button"
                    await self._goodbye_after_stop()
                    break
                if not keep_going:
                    break  # the caller said a hang-up phrase; run_turn played the goodbye
        except asyncio.CancelledError:
            reason = "shutdown"
            raise
        except Exception as e:
            reason = "error"
            logger.exception("Call failed")
            self.publish({"type": "error", "message": f"{type(e).__name__}: {e}"})
        finally:
            self._turn = None
            self._set_state("idle")
            self.publish({"type": "call_ended", "reason": reason})

    async def _goodbye_after_stop(self) -> None:
        """The Stop button's hang-up, through the same play_goodbye() as a spoken one."""
        timeline = main.Timeline(self.publish)
        timeline.mark(main.EXIT_CHECK, "Stop button pressed -> ending call, LLM not called")
        # No phrase to take a language from, so the caller's last detected language decides.
        transcript = STTEvent("final", -1, "", self._last_language)
        async with SpeakerPlayer(sample_rate=SAMPLE_RATE) as speaker:
            await main.play_goodbye(transcript, ExitMatch("Stop button", "button", None), speaker, timeline)


session = CallSession()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await session.shutdown()


app = FastAPI(lifespan=lifespan)
mount_ops(app)  # the internal ops dashboard at /ops, the same page the phone agent serves
mount_ops(app)  # the internal ops dashboard at /ops, shared with the phone agent
app.state.allowed_origins = allowed_origins(DEFAULT_PORT)


@app.get("/")
async def page() -> FileResponse:
    return FileResponse(PAGE)


@app.websocket("/ws")
async def events(ws: WebSocket) -> None:
    # Any website open in the browser can try to connect to a localhost WebSocket, and
    # this one opens the microphone and spends API credit. Only this app's own page
    # may use it.
    if ws.headers.get("origin") not in app.state.allowed_origins:
        await ws.close(code=1008)
        return
    await ws.accept()
    queue = session.subscribe()

    async def forward() -> None:
        while True:
            await ws.send_json(await queue.get())

    sender = asyncio.create_task(forward())
    try:
        while True:
            message = await ws.receive_json()
            if message.get("action") == "start":
                session.start()
            elif message.get("action") == "stop":
                session.stop()
    except WebSocketDisconnect:
        pass
    finally:
        session.unsubscribe(queue)
        sender.cancel()


def run() -> None:
    parser = argparse.ArgumentParser(description="Local web UI for the voice agent.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    app.state.allowed_origins = allowed_origins(args.port)
    print(f"Voice agent UI: http://{HOST}:{args.port}  (Ctrl+C to quit)")
    uvicorn.run(app, host=HOST, port=args.port, log_level="warning")


if __name__ == "__main__":
    run()
