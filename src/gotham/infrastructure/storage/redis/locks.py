"""Company write lock as a Redis lease (CONC-1a, D-102).

Uses redis-py's token-owned ``Lock``: only the holder can release it (a
compare-and-delete script), and the lease expires, so a crashed worker frees
the company after ``lease_s``. A busy key is waited on up to ``wait_s``, then
``LockUnavailableError`` (retryable) is raised.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from redis.exceptions import LockError

from gotham.domain.errors import LockUnavailableError

PREFIX = "gotham:lock:"
#: A write phase (gate verification + writes) must finish inside the lease.
DEFAULT_LEASE_S = 900.0
DEFAULT_WAIT_S = 120.0


class RedisCompanyLock:
    def __init__(
        self,
        client: Any,
        *,
        lease_s: float = DEFAULT_LEASE_S,
        wait_s: float = DEFAULT_WAIT_S,
    ) -> None:
        self.client = client
        self.lease_s = lease_s
        self.wait_s = wait_s

    def _acquire(self, key: str) -> Any:
        lock = self.client.lock(
            PREFIX + key,
            timeout=self.lease_s,
            sleep=0.05,
            blocking=self.wait_s > 0,
            blocking_timeout=self.wait_s if self.wait_s > 0 else None,
        )
        if not lock.acquire():
            raise LockUnavailableError(key)
        return lock

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        lock = self._acquire(key)
        try:
            yield
        finally:
            try:
                lock.release()
            except LockError:
                # The lease expired and another job may hold it now: never
                # release someone else's lock.
                pass
