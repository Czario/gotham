"""CONC-1a (D-102): the Redis company lease, against a real Redis.

Workers in separate processes share company data, so the lock they use is a
Redis lease: token-owned (only the holder releases it), expiring (a crashed
holder frees it after the lease), and waiting up to ``wait_s`` for a busy key.
"""

from __future__ import annotations

import time

import pytest

from gotham.domain.errors import LockUnavailableError
from gotham.infrastructure.storage.redis.locks import RedisCompanyLock

pytestmark = [pytest.mark.requires_docker, pytest.mark.slow]


def test_second_holder_waits_then_gives_up(real_redis):
    a = RedisCompanyLock(real_redis, lease_s=30, wait_s=0.3)
    b = RedisCompanyLock(real_redis, lease_s=30, wait_s=0.3)
    with a.hold("company:0000320193"):
        started = time.monotonic()
        with pytest.raises(LockUnavailableError, match="company lock busy"):
            with b.hold("company:0000320193"):
                pass  # pragma: no cover
        assert time.monotonic() - started >= 0.25
        with b.hold("company:0000789019"):  # another company is free
            pass
    with b.hold("company:0000320193"):  # released
        pass


def test_lease_expires_when_the_holder_dies(real_redis):
    a = RedisCompanyLock(real_redis, lease_s=0.5, wait_s=0)
    b = RedisCompanyLock(real_redis, lease_s=30, wait_s=2)
    a._acquire("company:1")  # holder never releases (crashed process)
    with b.hold("company:1"):
        pass


def test_only_the_holder_releases(real_redis):
    a = RedisCompanyLock(real_redis, lease_s=0.3, wait_s=0)
    b = RedisCompanyLock(real_redis, lease_s=30, wait_s=2)
    with a.hold("company:1"):
        time.sleep(0.5)  # a's lease expired inside the block
        lock_b = b._acquire("company:1")  # b now holds it
    # a's release must not free b's lease
    assert real_redis.get("gotham:lock:company:1") is not None
    lock_b.release()
    assert real_redis.get("gotham:lock:company:1") is None


def test_keys_are_prefixed(real_redis):
    with RedisCompanyLock(real_redis).hold("company:9"):
        assert real_redis.exists("gotham:lock:company:9")
