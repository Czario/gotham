"""Shared Redis queue helpers for worker processes."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import uuid
from typing import Any, Callable

from redis import Redis

from gotham.infrastructure.storage.redis.client import (
    get_redis_client as _create_redis_client,
)

logger = logging.getLogger(__name__)


def get_redis_client(redis_url: str) -> Redis:
    """Connect to Redis with infinite socket timeout for BLPOP."""
    return _create_redis_client(
        redis_url,
        decode_responses=True,
        socket_timeout=None,
        socket_connect_timeout=10,
    )


def decode_message(raw_message: str) -> dict[str, Any]:
    """Parse JSON message payload from queue."""
    return json.loads(raw_message)


def normalize_queue_name(queue_name: str) -> str:
    """Validate and strip queue name."""
    queue = queue_name.strip()
    if not queue:
        raise ValueError("queue_name must not be empty")
    return queue


class ReliableQueue:
    """Redis list consumer that does not lose a job when a worker dies.

    ``pop`` atomically moves a job into this worker's processing list, where it
    stays until ``ack``, ``move_to`` or ``release``.  A heartbeat key marks the
    worker as alive; jobs held by a worker whose key is gone are recovered by
    the next consumer of the queue.  Delivery is at-least-once.
    """

    HEARTBEAT_TTL_S = 60
    HEARTBEAT_INTERVAL_S = 10
    RECOVERY_INTERVAL_S = 30

    def __init__(
        self,
        client: Redis,
        queue_name: str,
        dead_letter_queue: str,
        *,
        max_attempts: int,
        on_dead_letter: Callable[[dict[str, Any]], object] | None = None,
    ) -> None:
        self.client = client
        self.queue_name = queue_name
        self.dead_letter_queue = dead_letter_queue
        self.max_attempts = max_attempts
        self.on_dead_letter = on_dead_letter
        worker_id = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
        self.processing = f"{queue_name}:processing:{worker_id}"
        self._next_recovery = 0.0
        self._stop = threading.Event()
        self._hold_until: float | None = None  # HAR-6: current job's deadline
        self._beat()
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._thread.start()

    def _alive_key(self, processing: str) -> str:
        return processing.replace(":processing:", ":alive:", 1)

    def _beat(self) -> None:
        self.client.set(self._alive_key(self.processing), "1", ex=self.HEARTBEAT_TTL_S)

    def hold_until(self, deadline: float | None) -> None:
        """The held job's deadline (``time.monotonic()``), or None when idle.

        Past the deadline plus one heartbeat TTL the heartbeat stops, so a
        worker stuck in a job lets another worker recover it (HAR-6, D-86).
        """
        self._hold_until = deadline

    def _should_beat(self) -> bool:
        hold = self._hold_until
        return hold is None or time.monotonic() < hold + self.HEARTBEAT_TTL_S

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.HEARTBEAT_INTERVAL_S):
            if not self._should_beat():
                logger.error(
                    "job past its deadline; heartbeat stopped so it can be recovered"
                )
                continue
            try:
                self._beat()
            except Exception as exc:  # noqa: BLE001
                logger.warning("queue heartbeat failed: %s", exc)

    def pop(self, timeout: int) -> str | None:
        """Block up to *timeout* seconds for the next job."""
        if time.monotonic() >= self._next_recovery:
            self.recover()
            self._next_recovery = time.monotonic() + self.RECOVERY_INTERVAL_S
        return self.client.blmove(
            self.queue_name, self.processing, timeout, src="LEFT", dest="RIGHT"
        )

    def ack(self, raw: str) -> None:
        """Drop a job that is finished."""
        self.client.lrem(self.processing, 1, raw)

    def move_to(self, raw: str, destination: str, message: str) -> None:
        """Atomically push *message* to *destination* and drop *raw*."""
        pipe = self.client.pipeline(transaction=True)
        pipe.rpush(destination, message)
        pipe.lrem(self.processing, 1, raw)
        pipe.execute()

    def release(self, raw: str) -> None:
        """Return an unfinished job to the head of the queue (clean shutdown)."""
        pipe = self.client.pipeline(transaction=True)
        pipe.lpush(self.queue_name, raw)
        pipe.lrem(self.processing, 1, raw)
        pipe.execute()

    def recover(self) -> None:
        """Requeue jobs abandoned by dead workers.

        Each recovery counts as an attempt, so a job that keeps killing its
        worker ends up in the dead-letter queue instead of looping forever.
        """
        for key in list(self.client.scan_iter(match=f"{self.queue_name}:processing:*")):
            if key == self.processing or self.client.exists(self._alive_key(key)):
                continue
            # LMOVE claims one job at a time, so two recoverers cannot both take it.
            while (
                raw := self.client.lmove(key, self.processing, "LEFT", "RIGHT")
            ) is not None:
                self._requeue_abandoned(raw)

    def _requeue_abandoned(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
            payload["attempts"] = int(payload.get("attempts") or 0) + 1
        except (ValueError, TypeError, AttributeError):
            logger.error("Unreadable abandoned job moved to dead-letter queue: %r", raw)
            self.move_to(raw, self.dead_letter_queue, raw)
            return
        payload["last_error"] = "worker died while processing"
        payload["failed_at"] = time.time()
        dead = payload["attempts"] >= self.max_attempts
        destination = self.dead_letter_queue if dead else self.queue_name
        logger.warning(
            "Recovered abandoned job for %s (attempt %d/%d) -> %s",
            payload.get("ticker"),
            payload["attempts"],
            self.max_attempts,
            destination,
        )
        self.move_to(raw, destination, json.dumps(payload))
        if dead and self.on_dead_letter:
            self.on_dead_letter(payload)

    def close(self) -> None:
        """Stop the heartbeat so anything still held is recovered at once."""
        self._stop.set()
        self._thread.join(timeout=2)
        try:
            self.client.delete(self._alive_key(self.processing))
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not clear queue heartbeat: %s", exc)
