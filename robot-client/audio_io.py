"""Full-duplex mic/speaker I/O with WebRTC echo cancellation + noise suppression.

One sounddevice stream runs both directions in 10 ms blocks (what the WebRTC
APM requires). Every block:
  speaker: pull agent audio from the playback buffer -> APM reverse stream -> speaker
  mic:     mic block -> APM (AEC/NS/AGC/HPF) -> handed to the LiveKit AudioSource
Feeding the APM what we play is what lets it cancel the robot's own voice.
"""

import asyncio
import threading

import numpy as np
import sounddevice as sd
from livekit import rtc

SAMPLE_RATE = 48000
CHANNELS = 1
BLOCK = SAMPLE_RATE // 100  # 10 ms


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

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


class DuplexAudio:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        source: rtc.AudioSource,
        input_device: int | str | None = None,
        output_device: int | str | None = None,
        stream_delay_ms: int = 50,
    ) -> None:
        self._loop = loop
        self._source = source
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
        )

    def start(self) -> None:
        self._stream.start()

    def stop(self) -> None:
        self._stream.stop()
        self._stream.close()
        self.playback.clear()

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
        near = rtc.AudioFrame(indata[:, 0].tobytes(), SAMPLE_RATE, CHANNELS, frames)
        self._apm.set_stream_delay_ms(self._delay_ms)
        self._apm.process_stream(near)  # in place
        self._loop.call_soon_threadsafe(self._push, near)

    def _push(self, frame: rtc.AudioFrame) -> None:
        asyncio.ensure_future(self._source.capture_frame(frame))
