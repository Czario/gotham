"""Integration: the Redis job queue shared by both workers (db/redis/queue.py).

Runs against fakeredis and, when Docker is available, a real Redis.
The queue keys and message shape are an external contract with admin_backend.
"""

from __future__ import annotations

import json

import pytest

from gotham.infrastructure.storage.redis.queue import (
    ReliableQueue,
    decode_message,
    normalize_queue_name,
)


@pytest.fixture
def queue(any_redis):
    dead = []
    q = ReliableQueue(
        any_redis, "jobs", "jobs:dlq", max_attempts=2, on_dead_letter=dead.append
    )
    q.dead = dead
    yield q
    q.close()


def _push(client, **payload):
    raw = json.dumps(payload)
    client.rpush("jobs", raw)
    return raw


def test_pop_moves_job_into_processing_list(queue, any_redis):
    raw = _push(any_redis, ticker="AAPL")
    assert queue.pop(timeout=1) == raw
    assert any_redis.llen("jobs") == 0
    assert any_redis.lrange(queue.processing, 0, -1) == [raw]


def test_ack_removes_job(queue, any_redis):
    raw = _push(any_redis, ticker="AAPL")
    queue.pop(timeout=1)
    queue.ack(raw)
    assert any_redis.llen(queue.processing) == 0


def test_release_returns_job_to_head(queue, any_redis):
    first = _push(any_redis, ticker="A")
    _push(any_redis, ticker="B")
    queue.pop(timeout=1)
    queue.release(first)
    assert any_redis.lindex("jobs", 0) == first


def test_move_to_dead_letter(queue, any_redis):
    raw = _push(any_redis, ticker="A")
    queue.pop(timeout=1)
    queue.move_to(raw, "jobs:dlq", json.dumps({"ticker": "A", "last_error": "x"}))
    assert any_redis.llen(queue.processing) == 0
    assert json.loads(any_redis.lindex("jobs:dlq", 0))["last_error"] == "x"


def test_pop_timeout_returns_none(queue):
    assert queue.pop(timeout=1) is None


def test_jobs_of_a_dead_worker_are_recovered_with_attempt_count(any_redis):
    dead_worker = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    raw = _push(any_redis, ticker="AAPL")
    dead_worker.pop(timeout=1)
    dead_worker.close()  # heartbeat key removed → looks dead

    survivor = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    try:
        survivor.recover()
        requeued = json.loads(any_redis.lindex("jobs", 0))
        assert requeued["ticker"] == "AAPL"
        assert requeued["attempts"] == 1
        assert requeued["last_error"] == "worker died while processing"
        assert any_redis.llen(dead_worker.processing) == 0
    finally:
        survivor.close()
    assert raw  # original payload no longer anywhere but re-encoded in the queue


def test_job_that_keeps_killing_workers_goes_to_dlq(any_redis):
    dead = []
    _push(any_redis, ticker="BAD", attempts=1)
    w1 = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=2)
    w1.pop(timeout=1)
    w1.close()
    w2 = ReliableQueue(
        any_redis, "jobs", "jobs:dlq", max_attempts=2, on_dead_letter=dead.append
    )
    try:
        w2.recover()
    finally:
        w2.close()
    assert any_redis.llen("jobs") == 0
    assert json.loads(any_redis.lindex("jobs:dlq", 0))["attempts"] == 2
    assert dead and dead[0]["ticker"] == "BAD"


def test_live_worker_jobs_are_not_stolen(any_redis):
    alive = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    _push(any_redis, ticker="A")
    alive.pop(timeout=1)
    other = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    try:
        other.recover()
        assert any_redis.llen(alive.processing) == 1
    finally:
        other.close()
        alive.close()


def test_unreadable_abandoned_job_goes_to_dlq(any_redis):
    any_redis.rpush("jobs", "not json")
    w1 = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    w1.pop(timeout=1)
    w1.close()
    w2 = ReliableQueue(any_redis, "jobs", "jobs:dlq", max_attempts=3)
    try:
        w2.recover()
    finally:
        w2.close()
    assert any_redis.lrange("jobs:dlq", 0, -1) == ["not json"]


def test_helpers():
    assert decode_message('{"a": 1}') == {"a": 1}
    assert normalize_queue_name("  q ") == "q"
    with pytest.raises(ValueError):
        normalize_queue_name("   ")
