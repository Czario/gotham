"""Thread-safe token-bucket rate limiter shared by all SEC API callers.

SEC EDGAR guidelines: no more than 10 requests/second from a single IP.
One bucket per process (KB-27, D-131): the filings clients, the earnings
EDGAR client, the URL detector, the ticker list, the XBRL directory probes and
the document fetcher (for sec.gov URLs) all draw from it, so running both
pipelines in one process cannot exceed the rate. Rate: ``EDGAR_RATE_LIMIT``,
default 8 req/s.
"""

import threading
import time

from gotham.infrastructure.config.settings import sec_rate_limit


class RateLimiter:
    """Token-bucket rate limiter.  Thread-safe; all callers share one bucket."""

    def __init__(self, rate: float = 8.0) -> None:
        self._rate = rate  # tokens (requests) refilled per second
        self._tokens = float(rate)  # start full
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until one token is available, then consume it."""
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(
                    self._rate,
                    self._tokens + (now - self._last) * self._rate,
                )
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                sleep_for = (1.0 - self._tokens) / self._rate
            time.sleep(sleep_for)


# The one process-wide SEC bucket.
_global_rate_limiter = RateLimiter(rate=sec_rate_limit())
