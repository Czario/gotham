"""HAR-6 (D-86): the queue heartbeat stops once a job is past its deadline."""

from __future__ import annotations

import fakeredis

from gotham.infrastructure.storage.redis.queue import ReliableQueue


def test_heartbeat_stops_after_the_job_deadline(monkeypatch):
    import gotham.infrastructure.storage.redis.queue as q

    now = [1000.0]
    monkeypatch.setattr(q.time, "monotonic", lambda: now[0])
    queue = ReliableQueue(
        fakeredis.FakeRedis(decode_responses=True), "q", "dlq", max_attempts=2
    )
    try:
        assert queue._should_beat() is True
        queue.hold_until(1010.0)
        now[0] = 1010.0 + ReliableQueue.HEARTBEAT_TTL_S - 1
        assert queue._should_beat() is True
        now[0] = 1010.0 + ReliableQueue.HEARTBEAT_TTL_S + 1
        assert queue._should_beat() is False  # let another worker recover the job
        queue.hold_until(None)
        assert queue._should_beat() is True
    finally:
        queue.close()


def test_heartbeat_loop_skips_beats_past_the_deadline(monkeypatch, caplog):

    queue = ReliableQueue(
        fakeredis.FakeRedis(decode_responses=True), "q2", "dlq", max_attempts=2
    )
    queue.close()
    beats = []
    monkeypatch.setattr(queue, "_beat", lambda: beats.append(1))

    class _Stop:
        def __init__(self, rounds):
            self.rounds = rounds

        def wait(self, _timeout):
            self.rounds -= 1
            return self.rounds < 0

    plan = iter([True, False, True])
    monkeypatch.setattr(queue, "_should_beat", lambda: next(plan))
    queue._stop = _Stop(3)
    queue._heartbeat()
    assert beats == [1, 1]
    assert "heartbeat stopped" in caplog.text


def test_xbrl_worker_progress_manager_forwards_to_redis():
    from gotham.interface.workers.xbrl_worker import WorkerProgressManager

    sent = []

    class Pub:
        def publish(self, *args, **kw):
            sent.append((args, kw))

    pm = WorkerProgressManager(Pub(), "AAPL")
    pm.set_status("  loading  ")
    pm.status("done")
    pm.error("boom")
    pm.set_status("   ")
    pm.status("")
    pm.error(" ")
    assert [a for a, _ in sent] == [
        ("step", "► loading"),
        ("info", "done"),
        ("error", "boom"),
    ]
    assert [k["kind"] for _, k in sent] == ["step_start", "step_end", "call"]
