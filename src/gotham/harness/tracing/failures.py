"""Failures a step degraded instead of raising (HAR-10, D-90).

Some steps keep a run going when a part of it fails (the filings hierarchy
agent falls back to the stored placement). Such a failure used to reach only
a log line. ``record_failure`` sends a ``FailureRecord`` to every registered
sink (the workers store them in Mongo ``agent_failures``) and logs it at
WARNING, so how often each component degrades can be counted per run.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from gotham.harness.tracing.usage import current_run_id

logger = logging.getLogger(__name__)

MAX_ERROR_CHARS = 2000

FailureSink = Callable[["FailureRecord"], None]
_SINKS: list[FailureSink] = []
_SINKS_LOCK = threading.Lock()


@dataclass
class FailureRecord:
    run_id: Optional[str]
    component: str
    error_type: str
    error: str
    degraded: bool
    ticker: Optional[str] = None
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_doc(self) -> dict[str, Any]:
        return asdict(self)


def add_failure_sink(sink: FailureSink) -> Callable[[], None]:
    """Register *sink*; returns a function that removes it again."""
    with _SINKS_LOCK:
        _SINKS.append(sink)

    def remove() -> None:
        with _SINKS_LOCK:
            if sink in _SINKS:
                _SINKS.remove(sink)

    return remove


def record_failure(
    component: str,
    exc: BaseException,
    *,
    degraded: bool,
    ticker: Optional[str] = None,
) -> FailureRecord:
    """Record that *component* failed with *exc* (``degraded``: the run went
    on without it). Never raises."""
    record = FailureRecord(
        run_id=current_run_id(),
        component=component,
        error_type=type(exc).__name__,
        error=str(exc)[:MAX_ERROR_CHARS],
        degraded=degraded,
        ticker=ticker,
    )
    logger.warning(
        "component failure: %s %s: %s (degraded=%s, run=%s)",
        component,
        record.error_type,
        record.error[:200],
        degraded,
        record.run_id,
    )
    with _SINKS_LOCK:
        sinks = list(_SINKS)
    for sink in sinks:
        try:
            sink(record)
        except Exception as sink_exc:  # noqa: BLE001 — recording never breaks a run
            logger.warning("failure sink %r failed: %s", sink, sink_exc)
    return record


__all__ = [
    "MAX_ERROR_CHARS",
    "FailureRecord",
    "add_failure_sink",
    "record_failure",
]
