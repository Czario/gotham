"""Status loggers: messages that always reach the console (moved from
``infrastructure/observability/logging.py`` in F2, D-138; that module
re-exports them).

A status logger prints once to stdout (through ``tqdm.write`` when available,
so progress bars stay intact) and does not propagate; its records still go
to the root logger's file handlers (OBS-4, D-107).
"""

from __future__ import annotations

import logging
import sys


class StatusLoggingHandler(logging.Handler):
    """Handler for status messages that always appear in console."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            from tqdm import tqdm

            msg = self.format(record)
            tqdm.write(msg, file=sys.stdout)
        except ImportError:
            sys.stdout.write(self.format(record) + "\n")
            sys.stdout.flush()
        except Exception:
            self.handleError(record)


class _ToRootFileHandlers(logging.Handler):
    """Hands status records to the root logger's file handlers (OBS-4, D-107).

    Status loggers do not propagate, so the console prints them once (their
    own handler); this handler still writes them to the run log and the other
    log files attached to the root.
    """

    def emit(self, record: logging.LogRecord) -> None:
        for handler in logging.getLogger().handlers:
            if (
                isinstance(handler, logging.FileHandler)
                and record.levelno >= handler.level
            ):
                handler.handle(record)


def get_status_logger(name: str) -> logging.Logger:
    """Get a status logger that always shows messages in console (idempotent)."""
    logger_name = f"{name}.status"
    logger = logging.getLogger(logger_name)
    has_status_handler = any(
        isinstance(handler, StatusLoggingHandler) for handler in logger.handlers
    )
    if not has_status_handler:
        status_handler = StatusLoggingHandler()
        status_handler.setLevel(logging.INFO)
        status_handler.setFormatter(logging.Formatter("📊 %(message)s"))
        logger.addHandler(status_handler)
        logger.addHandler(_ToRootFileHandlers())
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
