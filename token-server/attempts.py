"""Wrong ID codes per robot: after `max_failures` within `window_s`, that robot is refused until
the oldest failure leaves the window. Kept in memory, so a restart clears it, and it assumes one
uvicorn worker process (the default)."""

from collections import deque
import math
import threading
import time


class Attempts:
    def __init__(self, max_failures: int, window_s: float) -> None:
        self.max_failures = max_failures
        self.window_s = window_s
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, robot: str, now: float) -> deque[float]:
        failures = self._failures.setdefault(robot, deque())
        while failures and failures[0] <= now - self.window_s:
            failures.popleft()
        return failures

    def retry_after(self, robot: str) -> int:
        """Seconds until this robot may try again; 0 if it may try now."""
        now = time.monotonic()
        with self._lock:
            failures = self._prune(robot, now)
            if len(failures) < self.max_failures:
                return 0
            return max(1, math.ceil(failures[0] + self.window_s - now))

    def fail(self, robot: str) -> int:
        """Record a wrong code; returns how many tries are left before the lockout."""
        now = time.monotonic()
        with self._lock:
            failures = self._prune(robot, now)
            failures.append(now)
            return max(0, self.max_failures - len(failures))

    def reset(self, robot: str) -> None:
        with self._lock:
            self._failures.pop(robot, None)
