"""Local microphone capture and speaker playback (sounddevice)."""

import asyncio
import threading
import time

import sounddevice as sd


class MicrophoneStream:
    """Captures 16-bit mono PCM from an input device and yields it as byte chunks.

    Usage:
        async with MicrophoneStream() as mic:
            async for chunk in mic:
                ...
    """

    def __init__(self, sample_rate: int = 16000, chunk_ms: int = 50, device: int | str | None = None) -> None:
        self.sample_rate = sample_rate
        self._blocksize = sample_rate * chunk_ms // 1000
        self._device = device
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream: sd.RawInputStream | None = None

    async def __aenter__(self) -> "MicrophoneStream":
        self._loop = asyncio.get_running_loop()
        self._stream = sd.RawInputStream(
            samplerate=self.sample_rate,
            blocksize=self._blocksize,
            channels=1,
            dtype="int16",
            device=self._device,
            callback=self._on_audio,
        )
        self._stream.start()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def _on_audio(self, indata, frames, time_info, status) -> None:
        # Runs on PortAudio's thread; hand the data over to the event loop.
        self._loop.call_soon_threadsafe(self._queue.put_nowait, bytes(indata))

    def __aiter__(self) -> "MicrophoneStream":
        return self

    async def __anext__(self) -> bytes:
        return await self._queue.get()


class SpeakerPlayer:
    """Plays 16-bit mono PCM on an output device as chunks arrive.

    play() only appends to a buffer; PortAudio's callback pulls from it, so audio
    starts as soon as the first chunk lands and the event loop never blocks.
    When the buffer runs dry the callback outputs silence.

    Usage:
        async with SpeakerPlayer(sample_rate=24000) as speaker:
            speaker.play(chunk)
            await speaker.wait_until_done()
    """

    def __init__(self, sample_rate: int = 24000, device: int | str | None = None) -> None:
        self.sample_rate = sample_rate
        self._device = device
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._drained = asyncio.Event()
        self._drained.set()
        self._started = asyncio.Event()
        self._playing = False  # Guarded by _lock: True from first audio pulled until the buffer drains
        self.started_at: float | None = None  # time.perf_counter() when playback last started
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream: sd.RawOutputStream | None = None

    async def __aenter__(self) -> "SpeakerPlayer":
        self._loop = asyncio.get_running_loop()
        self._stream = sd.RawOutputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            device=self._device,
            callback=self._on_output,
        )
        self._stream.start()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def play(self, chunk: bytes) -> None:
        """Queue PCM bytes for playback. Returns immediately."""
        with self._lock:
            self._buffer.extend(chunk)
        self._drained.clear()

    @property
    def output_latency(self) -> float:
        """Seconds between audio leaving our buffer and reaching the speaker (device buffering)."""
        return self._stream.latency

    async def wait_until_started(self) -> float:
        """Wait until queued audio is actually being pulled by the device; return time.perf_counter() then."""
        await self._started.wait()
        return self.started_at

    async def wait_until_done(self) -> None:
        """Wait until everything queued so far has been played."""
        await self._drained.wait()
        # The device still holds its own buffer of audio after ours is empty.
        await asyncio.sleep(self.output_latency)

    def _on_output(self, outdata, frames, time_info, status) -> None:
        # Runs on PortAudio's thread.
        n = len(outdata)
        with self._lock:
            k = min(n, len(self._buffer))
            outdata[:k] = self._buffer[:k]
            del self._buffer[:k]
            just_started = k > 0 and not self._playing
            if just_started:
                self._playing = True
                self.started_at = time.perf_counter()
            just_drained = k > 0 and not self._buffer
            if just_drained:
                self._playing = False
        if k < n:
            outdata[k:] = b"\x00" * (n - k)
        if just_started:
            self._loop.call_soon_threadsafe(self._started.set)
        if just_drained:
            self._loop.call_soon_threadsafe(self._set_drained_if_empty)

    def _set_drained_if_empty(self) -> None:
        # Re-check: play() may have queued more audio after the callback ran.
        with self._lock:
            if not self._buffer:
                self._drained.set()
                self._started.clear()
