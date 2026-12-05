"""Wake word "hey jarvis" with openWakeWord (Roadmap step 8, docs/step8-wakeword.md).

The mic tap hands 10 ms blocks at 48 kHz from the audio thread (feed). A worker thread resamples
them to 16 kHz, cuts 80 ms frames (1280 samples) and scores them. A wake counts when the score is
>= threshold for `patience` frames in a row (DetectionRule); on_wake is then called on the event
loop. The controller decides whether a wake counts (only in IDLE).

Audio heard while idle is kept only in memory, and only the last few seconds. With debug_save it
writes the 3 s before each detection to robot-client/wakeword_debug/, locally, for tuning.

The model is never downloaded here: if it is missing the client falls back to the key press.
Download it once with `python client.py --download-model`.
"""

import asyncio
import collections
import logging
import os
import queue
import threading
import wave
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import numpy as np
from livekit import rtc

from audio_io import SAMPLE_RATE

log = logging.getLogger("robot.wakeword")

RATE = 16000
FRAME = 1280  # 80 ms at 16 kHz, what openWakeWord scores
DEBUG_DIR = Path(__file__).resolve().parent / "wakeword_debug"
DEBUG_SECONDS = 3.0
_RESET = object()  # queue sentinel: reset in the worker thread, never under a running predict


class WakeWordUnavailable(Exception):
    """The model could not be loaded: the client falls back to the key press."""


class DetectionRule:
    """A wake = score >= threshold for `patience` consecutive frames. Fires once per run of
    high scores: the scores must drop below the threshold before the next wake."""

    def __init__(self, threshold: float, patience: int) -> None:
        if not 0 < threshold <= 1:
            raise ValueError(f"threshold must be in (0, 1], not {threshold}")
        if patience < 1:
            raise ValueError(f"patience must be >= 1, not {patience}")
        self.threshold = threshold
        self.patience = patience
        self._run = 0

    def update(self, score: float) -> bool:
        if score < self.threshold:
            self._run = 0
            return False
        self._run += 1
        return self._run == self.patience

    def reset(self) -> None:
        self._run = 0


class FrameCutter:
    """48 kHz int16 blocks in, 16 kHz frames of FRAME samples out. Stateful resampler, so
    the block edges leave no clicks."""

    def __init__(self, in_rate: int = SAMPLE_RATE) -> None:
        self._in_rate = in_rate
        self._resampler = rtc.AudioResampler(in_rate, RATE, num_channels=1)
        self._buf = np.zeros(0, dtype=np.int16)

    def push(self, block: np.ndarray) -> list[np.ndarray]:
        if self._in_rate == RATE:
            parts = [block]
        else:
            frame = rtc.AudioFrame(block.tobytes(), self._in_rate, 1, len(block))
            parts = [np.frombuffer(bytes(f.data), dtype=np.int16) for f in self._resampler.push(frame)]
        if parts:
            self._buf = np.concatenate([self._buf, *parts])
        frames = []
        while len(self._buf) >= FRAME:
            frames.append(self._buf[:FRAME])
            self._buf = self._buf[FRAME:]
        return frames

    def reset(self) -> None:
        self._buf = np.zeros(0, dtype=np.int16)


def load_model(model: str, speex_ns: bool = False, vad_threshold: float = 0.0):
    """model: a pre-trained name (hey_jarvis) or the path of an .onnx file.
    Raises WakeWordUnavailable with the reason."""
    try:
        from openwakeword.model import Model
    except ImportError as e:
        raise WakeWordUnavailable(f"openwakeword is not installed ({e})") from e
    if model.endswith(".onnx") and not os.path.exists(model):
        raise WakeWordUnavailable(f"model file {model} not found")
    try:
        return Model(
            wakeword_models=[model],
            inference_framework="onnx",  # tflite has no Windows build
            enable_speex_noise_suppression=speex_ns,
            vad_threshold=vad_threshold,
        )
    except Exception as e:  # missing file, unknown name, broken onnx, missing speexdsp ...
        raise WakeWordUnavailable(
            f"cannot load wake word model {model!r}: {e}. "
            "Download it with: python client.py --download-model"
        ) from e


def download_model(model: str) -> None:
    from openwakeword.utils import download_models

    download_models([f"{model}_v0.1" if model == "hey_jarvis" else model])


class WakeWordDetector:
    def __init__(
        self,
        model,
        name: str,
        rule: DetectionRule,
        loop: asyncio.AbstractEventLoop,
        on_wake: Callable[[float], None],
        debug_save: bool = False,
    ) -> None:
        self._model = model
        self._name = name
        self._key = next(iter(model.models))  # the one loaded model's key in predict()'s result
        self._rule = rule
        self._loop = loop
        self._on_wake = on_wake
        self._debug_save = debug_save
        self._cutter = FrameCutter()
        self._recent: collections.deque[np.ndarray] = collections.deque(
            maxlen=int(DEBUG_SECONDS * RATE / FRAME)
        )
        self._queue: queue.Queue = queue.Queue(maxsize=500)  # 5 s of blocks
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, name="wakeword", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(None)

    def feed(self, block: np.ndarray) -> None:
        """The mic tap: from the audio thread, must not block."""
        try:
            self._queue.put_nowait(block)
        except queue.Full:
            pass  # the worker is behind; dropping audio only delays a wake

    def reset(self) -> None:
        """Forget buffered audio and scores (after COOLDOWN), so the next wake starts clean."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(_RESET)

    def _work(self) -> None:
        while not self._stop.is_set():
            item = self._queue.get()
            if item is None:
                return
            if item is _RESET:
                self._model.reset()
                self._rule.reset()
                self._cutter.reset()
                self._recent.clear()
                continue
            for frame in self._cutter.push(item):
                self._score(frame)

    def _score(self, frame: np.ndarray) -> None:
        if self._debug_save:
            self._recent.append(frame)
        try:
            score = float(self._model.predict(frame)[self._key])
        except Exception:
            log.exception("wake word scoring failed")
            return
        if self._rule.update(score):
            log.info("wake word %r detected, score %.2f", self._name, score)
            if self._debug_save:
                self._save(list(self._recent))
            self._loop.call_soon_threadsafe(self._on_wake, score)

    def _save(self, frames: list[np.ndarray]) -> None:
        try:
            DEBUG_DIR.mkdir(exist_ok=True)
            path = DEBUG_DIR / f"wake-{datetime.now():%Y%m%d-%H%M%S-%f}.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(np.concatenate(frames).tobytes())
            log.info("debug: saved %s", path.name)
        except Exception:
            log.exception("debug save failed")
