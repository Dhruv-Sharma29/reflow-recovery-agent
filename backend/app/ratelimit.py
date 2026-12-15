"""Per-client request limits and a cap on concurrent batch runs.

# ponytail: in-memory and per process. Behind a proxy that uvicorn does not
# trust, every caller shares the proxy's address, so the limit becomes global
# for that route. Move to Redis or the edge if the API scales out.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.config import settings


class RateLimit:
    """Sliding window: at most ``limit`` calls per ``window`` seconds per client."""

    def __init__(self, limit: int, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def __call__(self, request: Request) -> None:
        if not settings.rate_limit_enabled:
            return
        client = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with self._lock:
            calls = self._calls[client]
            while calls and now - calls[0] >= self.window:
                calls.popleft()
            if len(calls) >= self.limit:
                retry = int(self.window - (now - calls[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests; try again shortly",
                    headers={"Retry-After": str(retry)},
                )
            calls.append(now)

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()


# Batches run up to hundreds of events (and live model calls with explain or
# A/B), so they get a far smaller budget than single events.
single_event_limit = RateLimit(limit=30)
batch_limit = RateLimit(limit=5)

# Batches past this many at once are refused rather than queued.
MAX_CONCURRENT_BATCHES = 2
_batch_slots = threading.BoundedSemaphore(MAX_CONCURRENT_BATCHES)


def acquire_batch_slot() -> None:
    """Take a batch slot or refuse with 429. The caller must release it."""
    if not _batch_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="Too many batch runs in progress; try again shortly",
            headers={"Retry-After": "10"},
        )


def release_batch_slot() -> None:
    _batch_slots.release()
