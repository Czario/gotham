"""What the two queue workers share (C13, DUP-11, D-69).

The XBRL worker (10-K/10-Q/20-F) and the earnings worker (8-K/6-K) each
keep their own payload handling, retry rules and payload serialization:
those differ on purpose (pinned in
``tests/characterization/test_worker_queue_loop.py``). What was copied
between them lives here:

* ``update_load_request_status``: the ``stock_load_requests`` status write;
* ``blocking_redis_client``: the Redis connection for blocking pops (also
  used by the progress publisher and the supervisor, with a shorter connect
  timeout);
* ``add_queue_arguments``: the common CLI flags;
* ``consume``: the pop / reconnect / decode / ``--once`` skeleton.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import random
import time
from typing import Any, Callable, Iterator, Optional

from bson import ObjectId

from gotham.infrastructure.storage.redis.client import blocking_redis_client

#: Longest wait before a failed job's next attempt (CONC-4, D-106).
MAX_REQUEUE_DELAY_S = 300.0
#: ±share of the delay, so workers that failed together do not retry together.
REQUEUE_JITTER = 0.2
_jitter_source: Callable[[], float] = random.random


def requeue_delay_s(base_s: float, attempt: int) -> float:
    """Seconds to wait before re-queuing a job for its *attempt*-th retry.

    ``base_s × 2^(attempt-1)`` (``--retry-delay`` for the first retry, then
    doubling), capped at :data:`MAX_REQUEUE_DELAY_S`, with ±20% jitter.
    """
    if base_s <= 0:
        return 0.0
    delay = min(MAX_REQUEUE_DELAY_S, base_s * 2 ** (max(1, attempt) - 1))
    return delay * (1 - REQUEUE_JITTER + 2 * REQUEUE_JITTER * _jitter_source())


logger = logging.getLogger(__name__)

__all__ = [
    "add_queue_arguments",
    "blocking_redis_client",
    "consume",
    "update_load_request_status",
]


def update_load_request_status(
    payload: dict[str, Any],
    status: str,
    period_of_report: str | None = None,
    *,
    mongo_client: Callable[..., Any],
    log: logging.Logger = logger,
) -> Optional[bool]:
    """Update StockLoadRequest.status (and optionally sec_period_of_report) in MongoDB.

    Returns False when no request has that id (it was deleted), True when
    one was updated, and None when that is not known: no
    ``load_request_id``, or the write failed (logged, never raised).
    """
    load_request_id = payload.get("load_request_id")
    if not load_request_id:
        return None
    try:
        uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
        db_name = os.getenv("DATABASE_NAME", "normalize_data")
        fields: dict[str, Any] = {"status": status}
        if period_of_report:
            fields["sec_period_of_report"] = period_of_report
        with mongo_client(uri, server_selection_timeout_ms=5000) as mongo:
            result = mongo[db_name]["stock_load_requests"].update_one(
                {"_id": ObjectId(load_request_id)},
                {"$set": fields},
            )
        matched = getattr(result, "matched_count", None)
        return None if matched is None else matched > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to update load_request status → %s: %s", status, exc)
        return None


#: The run-record error for a job whose load request was deleted.
REQUEST_DELETED = "load request was deleted; job dropped"


def add_queue_arguments(
    parser: argparse.ArgumentParser,
    *,
    redis_url_default: str,
    default_queue: str,
    default_dead_letter_queue: str,
    max_attempts_default: int,
    max_attempts_help: str,
) -> None:
    """The flags both workers take, in their original order (``--once`` last)."""
    parser.add_argument(
        "--redis-url", default=os.getenv("REDIS_URL", redis_url_default)
    )
    parser.add_argument(
        "--queue-name", default=os.getenv("REDIS_QUEUE_NAME", default_queue)
    )
    parser.add_argument(
        "--dead-letter-queue",
        default=os.getenv("REDIS_DEAD_LETTER_QUEUE", default_dead_letter_queue),
    )
    parser.add_argument(
        "--poll-timeout",
        type=int,
        default=5,
        help="Seconds to block-wait for a Redis message.",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=max_attempts_default,
        help=max_attempts_help,
    )
    parser.add_argument(
        "--retry-delay",
        type=int,
        default=int(os.getenv("REDIS_RETRY_DELAY_SECONDS", "5")),
        help="Seconds before the first retry; doubles for each later one (max 300).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process one message then exit (useful for testing).",
    )


def consume(
    jobs: Any,
    *,
    poll_timeout: int,
    once: bool,
    reconnect: Callable[[], Any],
    decode: Callable[[Any], dict[str, Any]],
    decode_errors: tuple[type[BaseException], ...],
    handle: Callable[[Any, dict[str, Any]], None],
    log: logging.Logger = logger,
) -> None:
    """Pop messages from *jobs* until ``--once`` ends it (or an exception does).

    A pop error waits 5 s and reconnects (``jobs.client = reconnect()``; a
    failed reconnect is ignored); an empty poll continues; an undecodable
    message is acked and dropped. ``handle(raw, payload)`` does the rest and
    must ack, release or move the message itself.
    """
    while True:
        try:
            raw_message = jobs.pop(poll_timeout)
        except Exception as exc:
            log.warning("Redis pop error (%s) — reconnecting in 5s", exc)
            time.sleep(5)
            try:
                jobs.client = reconnect()
            except Exception:
                pass
            continue

        if raw_message is None:
            if once:
                break
            continue

        try:
            payload: Optional[dict[str, Any]] = decode(raw_message)
        except decode_errors:
            log.error("Could not decode queue message: %r", raw_message)
            jobs.ack(raw_message)
            if once:
                break
            continue

        handle(raw_message, payload)

        if once:
            break


def record_run(
    payload: dict[str, Any],
    *,
    pipeline: str,
    outcome: str,
    run_id: Optional[str],
    started: Any = None,
    error: Optional[str] = None,
) -> None:
    """Store the job's run record (OBS-3, D-82); never raises."""
    from gotham.application.reporting.run_records import build_run_record
    from gotham.interface import composition

    composition.store_run(
        build_run_record(
            payload,
            pipeline=pipeline,
            outcome=outcome,
            run_id=run_id,
            started=started,
            error=error,
        )
    )


@contextlib.contextmanager
def job_scope(
    jobs: Any, run_id: str, *, attributes: Optional[dict[str, Any]] = None
) -> Iterator[None]:
    """Run one job attempt under its run id and per-job limits (HAR-6, D-86).

    Limits come from ``JOB_DEADLINE_S`` (default 3600), ``JOB_MAX_TOKENS`` and
    ``JOB_MAX_COST_USD`` (0 = off; cost needs ``LLM_PRICES``). The queue's
    heartbeat is told the deadline, so a job stuck past it is recovered.
    The attempt is one ``gotham.job`` trace span (OBS-5, D-108), with
    *attributes* (ticker, form, attempt, pipeline) as ``gotham.*``; a no-op
    unless tracing is on.
    """
    from opentelemetry import trace

    from gotham.harness.orchestration.deadline import job_budget
    from gotham.harness.tracing.usage import run_context
    from gotham.infrastructure.config.settings import Settings, llm_prices
    from gotham.infrastructure.observability.usage_store import price_record

    settings = Settings.from_env()
    prices = llm_prices()

    def price(record: Any) -> Optional[float]:
        return price_record(record, prices).cost_usd

    hold = getattr(jobs, "hold_until", None)
    span_attributes = {"gotham.run_id": run_id}
    for key, value in (attributes or {}).items():
        if value is not None:
            span_attributes[f"gotham.{key}"] = value
    with (
        trace.get_tracer(__name__).start_as_current_span(
            "gotham.job", attributes=span_attributes
        ),
        run_context(run_id),
        job_budget(
            deadline_s=settings.job_deadline_s,
            max_tokens=settings.job_max_tokens,
            max_cost_usd=settings.job_max_cost_usd,
            price=price if prices else None,
        ),
    ):
        if hold is not None and settings.job_deadline_s:
            hold(time.monotonic() + settings.job_deadline_s)
        try:
            yield
        finally:
            if hold is not None:
                hold(None)
