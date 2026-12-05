"""Full-duplex mic/speaker I/O with WebRTC echo cancellation + noise suppression.

One sounddevice stream runs both directions in 10 ms blocks (what the WebRTC
APM requires). It is opened once and stays open while the client runs; what the
mic feeds depends on the client's state (Roadmap step 8):
  speaker: pull audio from the playback buffer -> APM reverse stream -> speaker
  mic:     mic block -> tap (wake word, identify(); raw or after the APM, see TAP_*)
                     -> APM (AEC/NS/AGC/HPF) -> LiveKit AudioSource, only during a session
Feeding the APM what we play is what lets it cancel the robot's own voice.
"""

import asyncio
import logging
import threading
from collections.abc import Callable

import numpy as np
import sounddevice as sd
from livekit import rtc

SAMPLE_RATE = 48000
CHANNELS = 1
BLOCK = SAMPLE_RATE // 100  # 10 ms

TAP_RAW = "raw"  # the tap gets the mic as recorded (default: NS/AGC can blur the wake word)
TAP_APM = "apm"  # the tap gets the mic after echo cancellation and noise suppression
log = logging.getLogger("robot.audio")


class PlaybackBuffer:
    """Thread-safe int16 FIFO between the asyncio side and the audio callback."""

    def __init__(self, max_seconds: float = 30.0) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._max = int(max_seconds * SAMPLE_RATE) * 2

    def write(self, pcm: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm)
            if len(self._buf) > self._max:
                del self._buf[: len(self._buf) - self._max]

    def read(self, n_samples: int) -> np.ndarray:
        n_bytes = n_samples * 2
        with self._lock:
            chunk = bytes(self._buf[:n_bytes])
            del self._buf[:n_bytes]
        out = np.zeros(n_samples, dtype=np.int16)
        if chunk:
            out[: len(chunk) // 2] = np.frombuffer(chunk, dtype=np.int16)
        return out

    def pending_s(self) -> float:
        with self._lock:
            return len(self._buf) / 2 / SAMPLE_RATE

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


class DuplexAudio:
    """Owns the mic and the speaker. The mic goes to at most two places at a time:
    the tap (set_tap) and the LiveKit source of the current session (set_source)."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        input_device: int | str | None = None,
        output_device: int | str | None = None,
        stream_delay_ms: int = 50,
        tap_point: str = TAP_RAW,
    ) -> None:
        if tap_point not in (TAP_RAW, TAP_APM):
            raise ValueError(f"tap point must be {TAP_RAW!r} or {TAP_APM!r}, not {tap_point!r}")
        self._loop = loop
        self._source: rtc.AudioSource | None = None
        self._tap: Callable[[np.ndarray], None] | None = None
        self._tap_point = tap_point
        self._error: str | None = None
        self.playback = PlaybackBuffer()
        self._apm = rtc.AudioProcessingModule(
            echo_cancellation=True,
            noise_suppression=True,
            high_pass_filter=True,
            auto_gain_control=True,
        )
        self._delay_ms = stream_delay_ms
        self._stream = sd.Stream(
            samplerate=SAMPLE_RATE,
            blocksize=BLOCK,
            channels=CHANNELS,
            dtype="int16",
            device=(input_device, output_device),
            callback=self._callback,
            finished_callback=self._finished,
        )

    def start(self) -> None:
        self._stream.start()

    def stop(self) -> None:
        self._source = None
        self._tap = None
        try:
            self._stream.stop()
            self._stream.close()
        except sd.PortAudioError:
            pass  # the device is already gone
        self.playback.clear()

    @property
    def healthy(self) -> bool:
        """False once the stream stopped by itself (device unplugged, driver error)."""
        return self._error is None and self._stream.active

    def set_source(self, source: rtc.AudioSource | None) -> None:
        """Send the processed mic to this LiveKit source (a session), or to nowhere."""
        self._source = source

    def set_tap(self, tap: Callable[[np.ndarray], None] | None) -> None:
        """Hand every 10 ms mic block (int16, 48 kHz mono) to tap, from the audio thread.
        tap must return at once (put the block in a queue)."""
        self._tap = tap

    def _finished(self) -> None:
        if self._error is None:
            self._error = "stream finished"

    def _callback(self, indata, outdata, frames, _time, status) -> None:
        if frames != BLOCK:  # APM needs exact 10 ms frames
            outdata.fill(0)
            return

        # --- speaker path (reverse stream for AEC) ---
        out = self.playback.read(frames)
        far = rtc.AudioFrame(out.tobytes(), SAMPLE_RATE, CHANNELS, frames)
        self._apm.process_reverse_stream(far)
        outdata[:, 0] = out

        # --- mic path ---
        tap = self._tap
        if tap is not None and self._tap_point == TAP_RAW:
            tap(indata[:, 0].copy())
        near = rtc.AudioFrame(indata[:, 0].tobytes(), SAMPLE_RATE, CHANNELS, frames)
        self._apm.set_stream_delay_ms(self._delay_ms)
        self._apm.process_stream(near)  # in place
        if tap is not None and self._tap_point == TAP_APM:
            tap(np.frombuffer(bytes(near.data), dtype=np.int16).copy())
        source = self._source
        if source is not None:
            self._loop.call_soon_threadsafe(self._push, source, near)

    @staticmethod
    def _push(source: rtc.AudioSource, frame: rtc.AudioFrame) -> None:
        asyncio.ensure_future(source.capture_frame(frame))
