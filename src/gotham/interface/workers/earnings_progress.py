"""Earnings-worker progress: the run-log mirror and the pipeline callbacks.

Was ``earnings_agents/progress.py`` (C13, D-69). The publisher itself is the
shared ``infrastructure/storage/redis/progress.WorkerProgressPublisher``;
this module adds what is specific to the earnings worker: mirroring every
line into ``Logs/<date-time>.log`` when ``RUN_LOGS_ENABLED``, and turning
pipeline node/call events into CLI-identical progress lines.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from gotham.infrastructure.config import earnings as config
from gotham.infrastructure.observability.cli_run_recorder import (
    CliRunRecorder,
    start_worker_recording,
)
from gotham.infrastructure.observability.run_log_file import RunLogFile
from gotham.infrastructure.storage.redis.progress import (
    WorkerHeartbeat,
    WorkerProgressPublisher,
)
from gotham.interface.cli.earnings_ui import (
    NODE_LABELS as _NODE_LABELS,
    format_step_line as _format_step_line,
)
from gotham.interface.workers.progress_text import (
    earnings_line_text,
    earnings_node_text,
)

logger = logging.getLogger(__name__)

#: Transient events the admin panel does not show as log lines.
_NOT_CONSOLE_LINES = frozenset({"heartbeat", "status"})


class EarningsProgressPublisher(WorkerProgressPublisher):
    """The shared publisher plus the earnings run-log mirror (when
    ``RUN_LOGS_ENABLED``), created before the Redis connection as before."""

    def __init__(
        self,
        redis_url: str,
        ticker: str,
        load_request_id: str | None,
    ) -> None:
        run_log = (
            RunLogFile(ticker, load_request_id) if config.RUN_LOGS_ENABLED else None
        )
        super().__init__(redis_url, ticker, load_request_id, run_log=run_log)
        self.log_path: str = (run_log.path or "") if run_log is not None else ""
        #: Set while the job is recorded for the admin's Gotham console; None
        #: again once ``close`` has written the job's last line.
        self.recorder: Optional[CliRunRecorder] = None

    def publish(
        self,
        node_name: str,
        message: str,
        elapsed_ms: float | None = None,
        kind: str = "step_end",
    ) -> None:
        if self.recorder is not None and kind not in _NOT_CONSOLE_LINES:
            self.recorder.add_text(message)
        super().publish(node_name, message, elapsed_ms, kind)

    def close(self, summary: str | None = None) -> None:
        if self.recorder is not None and summary:
            self.recorder.add_text(summary)
        self.recorder = None
        super().close(summary)


def start_console_recording(
    pub: Any, ticker: str, payload: dict[str, Any]
) -> Optional[CliRunRecorder]:
    """Record this job's published lines for the admin's Gotham console (D-226).

    The caller must call ``finish`` on the returned recorder on every path: its
    heartbeat shows the run as running until then. None when not recorded.
    """
    if not ticker or not isinstance(pub, EarningsProgressPublisher):
        return None
    form = str(payload.get("filing_type") or payload.get("form_type") or "").upper()
    mode = str(payload.get("mode") or "default").strip().lower()
    if payload.get("replace"):
        mode = "replace"
    elif payload.get("upsert") and mode != "replace":
        mode = "upsert"
    parts = ["worker", ticker, form]
    for key in ("accession_number", "fiscal_year", "quarter", "statement"):
        if payload.get(key):
            parts.append(f"{key}={payload[key]}")
    recorder = start_worker_recording(
        serial_number=Path(pub.log_path).name.split("-")[0] or "0000",
        log_file=pub.log_path,
        started_at_utc=datetime.now(timezone.utc),
        ticker=ticker,
        command=" ".join(parts),
        forms_requested=form,
        mode=mode,
    )
    pub.recorder = recorder
    return recorder


def make_node_callback(
    pub: WorkerProgressPublisher,
    ticker: str,
) -> Callable:
    """Return a node lifecycle callback compatible with ``set_node_callback``.

    Fires ``step_start`` on node entry and ``step_end`` on node exit, from
    the same ``_format_step_line`` output as the CLI, reworded for the admin
    panel (``progress_text``); the run log keeps the CLI wording.

    Signature mirrors what ``with_hooks`` passes::

        callback(node_name, event, ticker, node_state=None, elapsed_ms=None)
    """

    def _callback(
        node_name: str,
        event: str,
        _ticker: str,
        node_state: dict | None = None,
        elapsed_ms: float | None = None,
    ) -> None:
        if event == "start":
            stage = _NODE_LABELS.get(
                node_name, node_name.replace("_node", "").replace("_", " ")
            )
            pub.publish(node_name, earnings_node_text(node_name), kind="step_start")
            logger.info("[%s]  ► %s", ticker, stage)
            return

        if event != "end" or node_state is None:
            return

        msg = _format_step_line(node_name, node_state)
        if not msg:
            return
        lines = msg.splitlines()
        for i, line in enumerate(lines):
            stripped = line.strip()
            text = earnings_line_text(stripped) if stripped else None
            if text:
                # Only attach elapsed_ms to the last line (same as CLI duration display)
                ms = elapsed_ms if i == len(lines) - 1 else None
                pub.publish(node_name, text, ms, kind="step_end")
                logger.info("[%s]  %s", ticker, stripped)

    return _callback


def make_call_callback(
    pub: WorkerProgressPublisher,
    ticker: str,
    llm_call_count: list[int],
) -> Callable:
    """Return a callback for ``set_call_callback`` that publishes every
    LLM/DB/HTTP call event as it fires.

    ``llm_call_count`` is a single-element list used as a mutable counter so
    the caller can read the total after the pipeline finishes.

    LLM call messages (containing ``[llm]`` or ``→ calling llm``) are
    published with ``kind="call_llm"``; industry-tracking messages
    (``[industry]``) with ``kind="call_industry"``; everything else with
    ``kind="call"``.
    """

    from gotham.harness.tracing.hooks import is_chatter

    def _callback(msg: str) -> None:
        stripped = msg.strip()
        if not stripped:
            return
        is_llm = " [llm]" in stripped or (
            "llm" in stripped.lower() and "\u2192" in stripped
        )
        if stripped.startswith("[industry]"):
            kind = "call_industry"
        elif is_llm:
            kind = "call_llm"
        else:
            kind = "call"
        if is_llm and "\u2192 calling llm" in stripped:
            llm_call_count[0] += 1
        # Per-call chatter is a transient status, not a log line (D-158).
        if is_chatter(stripped):
            kind = "status"
            text = stripped
        else:
            text = earnings_line_text(stripped) or stripped
        pub.publish("call", text, kind=kind)
        logger.info("[%s]  %s", ticker, stripped)

    return _callback


__all__ = [
    "EarningsProgressPublisher",
    "WorkerHeartbeat",
    "make_call_callback",
    "make_node_callback",
    "start_console_recording",
]
