"""Did someone answer the reminder? (Roadmap step 9, docs/step9-schedule.md)

After a reminder announcement the robot is already awake: it listens for REMINDER_LISTEN_WINDOW_S,
and speech (or a key press, client.py) starts identification without the wake word. Speech is a
plain energy rule on the mic tap: enough loud 10 ms blocks within a short window. It runs only in
that window, after the speaker has gone quiet, so the robot's own voice does not count.
"""

import asyncio
from collections import deque
import math

import numpy as np


class SpeechGate:
    """Fed from the audio thread; wait() returns True once speech was heard."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        threshold_dbfs: float = -35.0,
        min_loud_ms: int = 300,
        window_ms: int = 600,
        block_ms: int = 10,
    ) -> None:
        self._loop = loop
        self._threshold = threshold_dbfs
        self._need = max(1, min_loud_ms // block_ms)
        self._recent: deque[bool] = deque(maxlen=max(self._need, window_ms // block_ms))
        self._loud = 0
        self._heard = asyncio.Event()
        self._fired = False

    @staticmethod
    def level_dbfs(block: np.ndarray) -> float:
        if block.size == 0:
            return -120.0
        rms = math.sqrt(float(np.mean(np.square(block.astype(np.float32)))))
        return 20 * math.log10(max(rms, 1e-3) / 32768.0)

    def feed(self, block: np.ndarray) -> None:
        if self._fired:
            return
        loud = self.level_dbfs(block) >= self._threshold
        if len(self._recent) == self._recent.maxlen and self._recent[0]:
            self._loud -= 1
        self._recent.append(loud)
        self._loud += loud
        if self._loud >= self._need:
            self._fired = True
            self._loop.call_soon_threadsafe(self._heard.set)

    async def wait(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._heard.wait(), timeout)
            return True
        except TimeoutError:
            return False
