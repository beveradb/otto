"""Rolling-hour rate limiter for Pushbullet emissions.

State is just a list of timestamps. Persisted across daemon restarts via
the tick journal (`runtime/daemon.jsonl`) — on startup the daemon reads
the latest tick entry's `push_timestamps` field and seeds the limiter.
"""
from __future__ import annotations

import time
from typing import Callable

WINDOW_SECONDS = 3600


class RollingHourLimiter:
    """At most `limit` consume() calls within any rolling 3600-second window."""

    def __init__(
        self,
        *,
        limit: int,
        now_fn: Callable[[], float] = time.time,
        load: list[float] | None = None,
    ):
        self.limit = limit
        self.now_fn = now_fn
        self._timestamps: list[float] = list(load or [])

    def _prune(self) -> None:
        cutoff = self.now_fn() - WINDOW_SECONDS
        self._timestamps = [t for t in self._timestamps if t >= cutoff]

    def try_consume(self) -> bool:
        self._prune()
        if len(self._timestamps) >= self.limit:
            return False
        self._timestamps.append(self.now_fn())
        return True

    def dump(self) -> list[float]:
        self._prune()
        return list(self._timestamps)
