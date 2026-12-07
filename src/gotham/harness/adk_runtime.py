"""Run ADK on a helper thread while gotham code runs on the caller's thread.

ADK's event loop drives agents asynchronously; gotham's steps, tools, model
calls and progress hooks are synchronous and must run on the thread that
started the run, as before ADK:

- progress hooks (``harness/tracing/hooks.py``) are thread-local;
- the caller's thread may already have an asyncio loop marked running
  (Playwright's sync API leaves one), where ``asyncio.run`` is refused and
  sync Playwright calls inside a running loop fail.

``run_on_adk(drive)`` runs ``drive(caller)`` on a helper thread's event loop;
everything ``drive`` needs from gotham goes through ``await caller.call(fn,
...)``, which runs ``fn`` on the caller's thread. Exceptions (including
``KeyboardInterrupt``) come back out of ``run_on_adk`` unchanged.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
from typing import Any, Awaitable, Callable

from gotham.harness.tracing.context import bind_context


class CallerThread:
    """Runs functions on the thread that called ``run_on_adk``.

    The ADK side awaits ``call``; the caller's thread sits in ``serve`` and
    runs each function as it arrives, until ``close``.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._abandoned = False

    async def call(self, fn: Any, *args: Any) -> Any:
        if self._abandoned:
            raise asyncio.CancelledError("the caller's thread stopped serving")
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, args, future))
        return await asyncio.wrap_future(future)

    def abandon(self) -> None:
        """The caller's thread was interrupted: fail everything still queued."""
        self._abandoned = True
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            if item is not None:
                item[2].cancel()

    def close(self) -> None:
        self._queue.put(None)

    def serve(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, args, future = item
            try:
                future.set_result(fn(*args))
            except BaseException as exc:  # noqa: BLE001 — re-raised on the ADK side
                future.set_exception(exc)


def run_on_adk(drive: Callable[[CallerThread], Awaitable[Any]]) -> Any:
    """Run ``drive`` on a helper thread's event loop; serve its calls here."""
    caller = CallerThread()
    outcome: dict[str, Any] = {}

    def adk_thread() -> None:
        try:
            outcome["value"] = asyncio.run(_as_coroutine(drive(caller)))
        except BaseException as exc:  # noqa: BLE001 — re-raised on the caller's thread
            outcome["error"] = exc
        finally:
            caller.close()

    # CONC-2 (D-104): the ADK side runs in the caller's context (hooks, job
    # budget, usage attribution), as the caller-thread side already does.
    helper = threading.Thread(
        target=bind_context(adk_thread), name="gotham-adk", daemon=True
    )
    helper.start()
    try:
        caller.serve()
    except BaseException:
        # e.g. Ctrl-C while waiting: let the ADK thread unwind, then re-raise
        caller.abandon()
        raise
    helper.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


async def _as_coroutine(awaitable: Awaitable[Any]) -> Any:
    return await awaitable
