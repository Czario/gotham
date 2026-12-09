"""Pre/post node lifecycle hooks for the LangGraph earnings pipeline.

``with_hooks`` wraps any node function and fires structured log events at entry
and exit, measures wall-clock duration, and converts unhandled exceptions into a
``status: "failed"`` state so the graph can short-circuit cleanly.

Usage in ``workflow.py``::

    from gotham.harness.tracing.hooks import with_hooks

    graph.add_node("discover_earnings_release",
                   with_hooks(discover_earnings_release_node))
"""

from __future__ import annotations

import re

import logging
import contextvars as _contextvars
import time
from functools import wraps
from typing import Any, Callable

logger = logging.getLogger(__name__)
_trace_logger = logging.getLogger("pipeline.trace")
#: where a filing's numbers come from and how they were checked (D-172);
#: shown at INFO in the CLI and the workers
SOURCE_LOGGER_NAME = "filing.source"
_source_logger = logging.getLogger(SOURCE_LOGGER_NAME)

# Callbacks live in context variables (CONC-2, D-104): a plain new thread
# starts with none, as before, and work a run hands to a thread carries them
# when it is wrapped with ``gotham.harness.tracing.context.bind_context``.
_NODE_CB: _contextvars.ContextVar[Callable[..., Any] | None] = _contextvars.ContextVar(
    "gotham_node_callback", default=None
)
_DETAIL_CB: _contextvars.ContextVar[Callable[[str], Any] | None] = (
    _contextvars.ContextVar("gotham_detail_callback", default=None)
)
_CALL_CB: _contextvars.ContextVar[Callable[[str], Any] | None] = (
    _contextvars.ContextVar("gotham_call_callback", default=None)
)

_FAILURE_MARKERS = ("_raised_exception", "_failure")


def set_node_callback(callback) -> None:
    """Register a callback for this run (context-local) invoked on node events.

    The callback receives
    ``(node_name: str, event: str, ticker: str, node_state=None, elapsed_ms: float | None = None)``
    where *event* is ``"start"``, ``"end"``, or ``"error"``.
    *elapsed_ms* is populated on ``"end"`` and ``"error"`` events.
    Pass ``None`` to clear.
    """
    _NODE_CB.set(callback)


def set_detail_callback(callback) -> None:
    """Register a callback for this run (context-local) for sub-node progress detail.

    The callback receives a single ``detail`` string (e.g. ``"chunk 3/8"``).
    Pass ``None`` to clear.
    """
    _DETAIL_CB.set(callback)


def get_detail_callback():
    """Return the current context's detail callback, if one is registered."""
    return _DETAIL_CB.get()


def get_node_callback():
    """Return the current context's node callback, if one is registered."""
    return _NODE_CB.get()


_CHATTER_PREFIXES = ("calling ", "tool: ", "finalizing")
_CHATTER_RX = re.compile(
    r"^\[(?:llm|timing)\]\s|^\[tool\]\s+step \d+ \u2192"
    # Earnings internal detail; a result line follows each (D-160).
    r"|^\[(?:http|agent doc|prescan|industry)\]\s"
    r"|^\[db\]\s+query\s"
    r"|^\[pipeline\]\s+\U0001f9e0 AGENT extraction"
    r"|^\[period\]\s+agent period detection"
    r"|^\[check\]\s+new period"
    r"|^\[load concepts\]\s+loaded "
    r"|^\[save\]\s+.*upserting "
    r"|^\[fetch\]\s+.*\u2192 lines "
    r"|^\[guidance\]\s+\d+ guidance record\(s\) extracted"
)


def is_chatter(message: str) -> bool:
    """A per-call progress line: one LLM call, tool call or timing (D-158).

    Chatter only updates the live status; the progress log keeps milestones.
    A line carrying a warning (⚠) or failure (✗) is never chatter.
    """
    text = str(message or "").strip()
    if not text or "\u2717" in text or "\u26a0" in text:
        return False
    return text.startswith(_CHATTER_PREFIXES) or bool(_CHATTER_RX.match(text))


def report_detail(detail: str) -> None:
    """Fire the context's detail callback if one is registered."""
    cb = _DETAIL_CB.get()
    if cb:
        cb(detail)


def set_call_callback(callback) -> None:
    """Register a callback for this run (context-local) for LLM/tool call events.

    Unlike ``report_detail`` (which drives the spinner), these messages are
    always printed as a new line above the progress bar so every LLM invoke
    and DB operation is visible in the scrollback.
    Pass ``None`` to clear.
    """
    _CALL_CB.set(callback)


def get_call_callback():
    """Return the current context's call callback, if one is registered."""
    return _CALL_CB.get()


def report_call(msg: str) -> None:
    """Fire the context's call callback — for LLM and tool call visibility."""
    if msg:
        _trace_logger.info("%s", str(msg).strip())
    cb = _CALL_CB.get()
    if cb:
        cb(msg)


def report_source(msg: str, *, level: int = logging.INFO) -> None:
    """Say where a filing's numbers come from, or how they were checked (D-172).

    Logged on ``filing.source``: the run log, every worker log, and the CLI
    console (``cli_setup.show_source_lines``) show it.
    """
    if msg:
        _source_logger.log(level, "%s", msg)


def with_hooks(
    node_fn: Callable[[Any], Any],
) -> Any:
    """Return *node_fn* wrapped with pre/post structured log events and timing.

    On entry:  logs ``node_start`` with ticker and incoming status.
    On exit:   logs ``node_end`` with outgoing status and duration in ms.
    On error:  logs ``node_error``, sets ``status="failed"`` and ``error=<msg>``,
               and returns without re-raising so the graph's routing helpers can
               short-circuit to ``END`` as normal.
    """
    node_name = node_fn.__name__

    @wraps(node_fn)
    def _wrapper(state: Any) -> Any:
        ticker = state.get("ticker", "?")
        t0 = time.perf_counter()

        cb = _NODE_CB.get()
        if cb:
            cb(node_name, "start", ticker, state)

        logger.debug(
            '{"event":"node_start","node":"%s","ticker":"%s","status_in":"%s"}',
            node_name,
            ticker,
            state.get("status", "?"),
        )

        # HAR-7: an earlier failure's markers never leak into this node's result
        state = {k: v for k, v in state.items() if k not in _FAILURE_MARKERS}
        try:
            new_state = node_fn(state)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = (time.perf_counter() - t0) * 1000
            logger.exception(
                '{"event":"node_error","node":"%s","ticker":"%s","error":"%s","duration_ms":%.1f}',
                node_name,
                ticker,
                str(exc).replace('"', "'"),
                elapsed_ms,
            )
            # Surface node exceptions through the same worker/admin progress
            # channel as LLM/tool calls. This is important when an LLM provider
            # failure is converted into a failed state by the hook wrapper.
            report_call(f"  [error]  {node_name} failed: {type(exc).__name__}: {exc}")
            cb = _NODE_CB.get()
            if cb:
                cb(node_name, "error", ticker, None, elapsed_ms)
            from gotham.harness.orchestration.failure_rules import (
                classify_exception,
            )

            return {
                **state,
                "status": "failed",
                "error": f"{node_name} raised: {exc}",
                "_raised_exception": True,
                # HAR-7: the type decides retry/escalate, not the message
                "_failure": {
                    "type": type(exc).__name__,
                    **(classify_exception(exc) or {"action": None}),
                },
            }

        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            '{"event":"node_end","node":"%s","ticker":"%s","status_out":"%s","duration_ms":%.1f}',
            node_name,
            ticker,
            new_state.get("status", "?"),
            elapsed_ms,
        )
        cb = _NODE_CB.get()
        if cb:
            cb(node_name, "end", ticker, new_state, elapsed_ms)
        return new_state

    return _wrapper
