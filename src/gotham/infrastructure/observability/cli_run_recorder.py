"""Record a CLI run's short console output in MongoDB for the admin's log view.

The console output of ``main`` (``[source]``, ``[persist]``, ``[auto-q4]`` lines,
the current progress bar and the RUN SUMMARY block) is saved as it is printed:

* ``gotham_cli_runs``: one document per run (status, heartbeat, progress);
* ``gotham_cli_run_output``: numbered batches of lines (``run_id``, ``seq``).

The admin only reads these. Every line is masked with
:func:`gotham.harness.tracing.redaction.redact` first. Recording is best effort:
a database error is logged once and turns recording off, it never fails a run.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from gotham.harness.tracing.redaction import redact

logger = logging.getLogger(__name__)

RUNS_COLLECTION = "gotham_cli_runs"
OUTPUT_COLLECTION = "gotham_cli_run_output"

#: Output kept per run; later lines are dropped, except the RUN SUMMARY block.
MAX_OUTPUT_BYTES = 5 * 1024 * 1024
#: One line is cut to this many characters.
MAX_LINE_CHARS = 2000
#: Seconds between writes (and heartbeats).
FLUSH_INTERVAL_S = 1.0
#: Recorded runs and their output are removed after this long.
RETENTION_DAYS = 90

# Connection strings with a password, in case a line carries one.
_URI_PASSWORD = re.compile(
    r"(?i)\b((?:mongodb(?:\+srv)?|redis|rediss|postgres(?:ql)?)://[^\s:/@]*:)[^\s@/]+@"
)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def mask_line(line: str) -> str:
    """Strip colour codes and mask secrets in one console line."""
    text = _ANSI.sub("", line)
    text = _URI_PASSWORD.sub(r"\1[REDACTED]@", text)
    return redact(text)[:MAX_LINE_CHARS]


class CliRunRecorder:
    """Collects console lines and writes them to MongoDB about once a second."""

    def __init__(
        self,
        db: Any,
        *,
        serial_number: str,
        tickers: list[str],
        command: str,
        forms_requested: str = "",
        mode: str = "",
        log_file: str = "",
        started_at_utc: Optional[datetime] = None,
    ) -> None:
        self._db = db
        self.run_id = uuid.uuid4().hex[:12]
        self._serial = serial_number
        self._tickers = tickers
        self._command = command
        self._forms = forms_requested
        self._mode = mode
        self._log_file = log_file
        self._started = started_at_utc or datetime.now(timezone.utc)
        self._lock = threading.Lock()
        self._pending: list[str] = []
        self._seq = 0  # lines handed out so far
        self._flushed_seq = 0  # lines written so far
        self._bytes = 0
        self._truncated = False
        self._progress: Optional[dict[str, Any]] = None
        self._progress_dirty = False
        self._enabled = db is not None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if not self._enabled:
            return
        try:
            self._ensure_indexes()
            self._db[RUNS_COLLECTION].insert_one(
                {
                    "run_id": self.run_id,
                    "serial_number": self._serial,
                    "tickers": self._tickers,
                    "command": mask_line(self._command),
                    "forms_requested": self._forms,
                    "mode": self._mode,
                    "log_file": self._log_file,
                    "status": "running",
                    "started_at_utc": self._started,
                    "heartbeat_at_utc": self._started,
                    "line_count": 0,
                    "truncated": False,
                    "progress": None,
                    "expires_at": self._started + timedelta(days=RETENTION_DAYS),
                }
            )
        except Exception as exc:  # noqa: BLE001 - never fail a run
            self._disable(exc)
            return
        self._thread = threading.Thread(
            target=self._loop, name="cli-run-recorder", daemon=True
        )
        self._thread.start()

    def finish(
        self, status: str = "completed", exit_code: Optional[int] = None
    ) -> None:
        """Write what is left and mark the run finished. Safe to call twice."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if not self._enabled:
            return
        self._flush()
        now = datetime.now(timezone.utc)
        try:
            self._db[RUNS_COLLECTION].update_one(
                {"run_id": self.run_id},
                {
                    "$set": {
                        "status": status,
                        "exit_code": exit_code,
                        "finished_at_utc": now,
                        "heartbeat_at_utc": now,
                        "duration_seconds": round(
                            (now - self._started).total_seconds(), 2
                        ),
                        "progress": None,
                    }
                },
            )
        except Exception as exc:  # noqa: BLE001
            self._disable(exc)
        self._enabled = False

    # -- input --------------------------------------------------------------
    def add_text(self, text: str) -> None:
        """Record printed text, one stored line per line."""
        if not self._enabled or not text:
            return
        is_summary = "RUN SUMMARY" in text
        with self._lock:
            for raw in str(text).splitlines():
                line = mask_line(raw.rstrip())
                size = len(line.encode("utf-8", "replace")) + 1
                if self._bytes + size > MAX_OUTPUT_BYTES and not is_summary:
                    if not self._truncated:
                        self._truncated = True
                        self._pending.append(
                            "... [output truncated: size limit reached; "
                            "the full log is in the run's log file]"
                        )
                        self._seq += 1
                    continue
                self._bytes += size
                self._pending.append(line)
                self._seq += 1

    def set_progress(self, description: str, completed: int, total: int) -> None:
        """The current progress bar (kept as one value, not as lines)."""
        if not self._enabled:
            return
        with self._lock:
            self._progress = {
                "description": mask_line(description),
                "completed": int(completed),
                "total": int(total),
            }
            self._progress_dirty = True

    # -- writing ------------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.wait(FLUSH_INTERVAL_S):
            self._flush()

    def _flush(self) -> None:
        if not self._enabled:
            return
        with self._lock:
            lines, self._pending = self._pending, []
            start = self._flushed_seq
            self._flushed_seq += len(lines)
            progress = self._progress
            progress_dirty = self._progress_dirty
            self._progress_dirty = False
            truncated = self._truncated
            total = self._flushed_seq
        try:
            if lines:
                self._db[OUTPUT_COLLECTION].insert_one(
                    {
                        "run_id": self.run_id,
                        "seq": start,
                        "lines": lines,
                        "expires_at": self._started + timedelta(days=RETENTION_DAYS),
                    }
                )
            fields: dict[str, Any] = {
                "heartbeat_at_utc": datetime.now(timezone.utc),
                "line_count": total,
                "truncated": truncated,
            }
            if progress_dirty:
                fields["progress"] = progress
            self._db[RUNS_COLLECTION].update_one(
                {"run_id": self.run_id}, {"$set": fields}
            )
        except Exception as exc:  # noqa: BLE001
            self._disable(exc)

    def _disable(self, exc: Exception) -> None:
        if self._enabled:
            logger.warning("CLI run recording turned off: %s", exc)
        self._enabled = False
        self._stop.set()

    def _ensure_indexes(self) -> None:
        runs = self._db[RUNS_COLLECTION]
        out = self._db[OUTPUT_COLLECTION]
        runs.create_index("run_id", unique=True)
        runs.create_index([("started_at_utc", -1)])
        runs.create_index("expires_at", expireAfterSeconds=0)
        out.create_index([("run_id", 1), ("seq", 1)])
        out.create_index("expires_at", expireAfterSeconds=0)


def start_worker_recording(
    *,
    serial_number: str,
    log_file: str,
    started_at_utc: datetime,
    ticker: str,
    command: str,
    forms_requested: str,
    mode: str,
) -> Optional[CliRunRecorder]:
    """Start recording one queue worker job for the admin's Gotham console.

    Returns the recorder (call ``finish``), or None when MongoDB is not
    available. Never raises.
    """
    try:
        from gotham.infrastructure.storage.mongo.client import get_database

        recorder = CliRunRecorder(
            get_database(),
            serial_number=serial_number,
            tickers=[ticker.upper()],
            command=command,
            forms_requested=forms_requested,
            mode=mode,
            log_file=log_file,
            started_at_utc=started_at_utc,
        )
        recorder.start()
        recorder.add_text("$ " + command)
        return recorder
    except Exception:  # noqa: BLE001 - recording must never stop a job
        logger.warning("Worker run recording could not start", exc_info=True)
        return None
