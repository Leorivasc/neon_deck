"""Limits repeated failed logins. Kept in memory: a restart clears it."""

import threading
import time

WINDOW_SECONDS = 600
MAX_KEYS = 10_000


class LoginLimiter:
    """Blocks a key after too many failures inside the time window.

    While blocked, even correct credentials are refused; otherwise the answer
    would still tell an attacker which guess was right.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._failures: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, limits: list[tuple[tuple, int]]) -> bool:
        with self._lock:
            return any(len(self._recent(key)) >= limit for key, limit in limits)

    def failed(self, limits: list[tuple[tuple, int]]) -> None:
        now = self._clock()
        with self._lock:
            if len(self._failures) > MAX_KEYS:
                for key in list(self._failures):
                    self._recent(key)
                while len(self._failures) > MAX_KEYS:
                    del self._failures[next(iter(self._failures))]
            for key, limit in limits:
                self._failures[key] = [*self._recent(key), now][-limit:]

    def clear(self, limits: list[tuple[tuple, int]]) -> None:
        with self._lock:
            for key, _ in limits:
                self._failures.pop(key, None)

    def _recent(self, key: tuple) -> list[float]:
        oldest = self._clock() - WINDOW_SECONDS
        recent = [moment for moment in self._failures.get(key, ()) if moment > oldest]
        if not recent:
            self._failures.pop(key, None)
        return recent
