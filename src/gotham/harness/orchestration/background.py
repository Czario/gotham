"""Background work for a workflow step (HAR-9, D-89).

A ``BackgroundTask`` runs one function in a daemon thread with a COPY of the
caller's context, so the run id (OBS-1) and the job budget (HAR-6) apply in
the thread too. ``cancel()`` sets the task's stop event; the work sees it at
its next ``deadline.check_budget()`` (every model call and workflow step
makes one) as ``BackgroundCancelledError``. ``result(timeout)`` joins with a
timeout and cancels the task when it runs out.
"""

from __future__ import annotations

import contextvars
import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Callable, Generic, Optional, TypeVar

from gotham.domain.errors import GothamError

T = TypeVar("T")


class BackgroundCancelledError(GothamError):
    """The background task was cancelled (its run ended or timed out)."""

    retryable = False


class BackgroundTimeoutError(GothamError):
    """``BackgroundTask.result`` ran out of time; the task was cancelled."""

    retryable = False


_STOP: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "gotham_background_stop", default=None
)


def check_cancelled() -> None:
    """Raise ``BackgroundCancelledError`` inside a cancelled task."""
    stop = _STOP.get()
    if stop is not None and stop.is_set():
        raise BackgroundCancelledError("background task cancelled")


class BackgroundTask(Generic[T]):
    def __init__(
        self, fn: Callable[[Any], T], arg: Any, *, name: str = "gotham-background"
    ) -> None:
        self._stop = threading.Event()
        self._future: Future[T] = Future()
        context = contextvars.copy_context()
        self._thread = threading.Thread(
            target=context.run, args=(self._run, fn, arg), name=name, daemon=True
        )
        self._thread.start()

    def _run(self, fn: Callable[[Any], T], arg: Any) -> None:
        _STOP.set(self._stop)
        try:
            self._future.set_result(fn(arg))
        except BaseException as exc:  # noqa: BLE001 - handed to result()
            self._future.set_exception(exc)

    def cancel(self) -> None:
        self._stop.set()

    @property
    def cancelled(self) -> bool:
        return self._stop.is_set()

    def done(self) -> bool:
        return self._future.done()

    def result(self, timeout: Optional[float] = None) -> T:
        try:
            return self._future.result(timeout=timeout)
        except FutureTimeoutError:
            self.cancel()
            raise BackgroundTimeoutError(
                f"background task timed out after {timeout}s"
            ) from None


__all__ = [
    "BackgroundCancelledError",
    "BackgroundTask",
    "BackgroundTimeoutError",
    "check_cancelled",
]
