"""One usage record per model call (OBS-1, D-80).

The agent engine (``harness/loop/agent.py``) times every model call and
emits a ``UsageRecord`` to each registered sink. ``run_context`` sets the
run id the records carry; ``Workflow.invoke`` opens one per run. Sinks are
plain callables; one that raises is logged and skipped, never breaking a run.
Without a sink installed by the interface layer, records go to the
``gotham.usage`` logger at DEBUG.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)
_usage_logger = logging.getLogger("gotham.usage")

_RUN_ID: ContextVar[Optional[str]] = ContextVar("gotham_run_id", default=None)

UsageSink = Callable[["UsageRecord"], None]
_SINKS: list[UsageSink] = []
_SINKS_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class UsageRecord:
    """One model call: who asked, which model, tokens, time, outcome."""

    run_id: Optional[str]
    agent: str
    ticker: Optional[str]
    step: int
    model: Optional[str]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    cached_tokens: Optional[int]
    latency_ms: float
    ok: bool
    error: Optional[str] = None
    cost_usd: Optional[float] = None
    ts: datetime = field(default_factory=_now)

    def to_doc(self) -> dict[str, Any]:
        return asdict(self)


def current_run_id() -> Optional[str]:
    return _RUN_ID.get()


@contextlib.contextmanager
def run_context(run_id: Optional[str]) -> Iterator[Optional[str]]:
    """Tag the model calls made inside the block with *run_id*."""
    token = _RUN_ID.set(run_id)
    try:
        yield run_id
    finally:
        _RUN_ID.reset(token)


def add_usage_sink(sink: UsageSink) -> Callable[[], None]:
    """Register *sink*; returns a function that removes it again."""
    with _SINKS_LOCK:
        _SINKS.append(sink)

    def remove() -> None:
        with _SINKS_LOCK:
            if sink in _SINKS:
                _SINKS.remove(sink)

    return remove


def _cached_tokens(usage: dict[str, Any]) -> int:
    details = usage.get("input_token_details") or {}
    return sum(int(v or 0) for k, v in details.items() if str(k).endswith("cache_read"))


def record_from_response(
    response: Any,
    *,
    agent: str,
    ticker: Optional[str],
    step: int,
    latency_ms: float,
    fallback_model: Optional[str],
) -> UsageRecord:
    usage = getattr(response, "usage_metadata", None) or {}
    metadata = getattr(response, "response_metadata", None) or {}
    return UsageRecord(
        run_id=current_run_id(),
        agent=agent,
        ticker=ticker,
        step=step,
        model=metadata.get("model_name") or fallback_model,
        input_tokens=usage.get("input_tokens") if usage else None,
        output_tokens=usage.get("output_tokens") if usage else None,
        cached_tokens=_cached_tokens(usage) if usage else None,
        latency_ms=latency_ms,
        ok=True,
    )


def failed_record(
    exc: BaseException,
    *,
    agent: str,
    ticker: Optional[str],
    step: int,
    latency_ms: float,
    fallback_model: Optional[str],
) -> UsageRecord:
    return UsageRecord(
        run_id=current_run_id(),
        agent=agent,
        ticker=ticker,
        step=step,
        model=fallback_model,
        input_tokens=None,
        output_tokens=None,
        cached_tokens=None,
        latency_ms=latency_ms,
        ok=False,
        error=f"{type(exc).__name__}: {exc}"[:500],
    )


def emit(record: UsageRecord) -> None:
    """Send *record* to every sink (or the usage logger when there is none)."""
    with _SINKS_LOCK:
        sinks = list(_SINKS)
    if not sinks:
        _usage_logger.debug("usage %s", record.to_doc())
        return
    for sink in sinks:
        try:
            sink(record)
        except Exception as exc:  # noqa: BLE001 — usage never breaks a run
            logger.warning("usage sink %r failed: %s", sink, exc)


__all__ = [
    "UsageRecord",
    "UsageSink",
    "add_usage_sink",
    "current_run_id",
    "emit",
    "failed_record",
    "record_from_response",
    "run_context",
]
