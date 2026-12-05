"""Log-handler snapshot tests for C2 unified logging bootstrap."""

from __future__ import annotations

import logging
from pathlib import Path

from gotham.infrastructure.observability.logging import (
    LoggerConfig,
    StatusLoggingHandler,
    configure,
    get_module_logger,
    get_status_logger,
)
from gotham.interface.composition import build_container, configure_logging


def _snapshot_handlers(logger: logging.Logger) -> list[tuple[str, int]]:
    return [(type(h).__name__, h.level) for h in logger.handlers]


def test_configure_console_and_quiet_handler_snapshots(tmp_path: Path) -> None:
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        configure(level="INFO", console_output=True, log_dir=str(tmp_path))
        assert root.level == logging.INFO
        assert _snapshot_handlers(root) == [("StreamHandler", logging.INFO)]

        configure(level="WARNING", console_output=False, log_dir=str(tmp_path))
        assert root.level == logging.WARNING
        assert _snapshot_handlers(root) == [("NullHandler", logging.NOTSET)]

        configure(
            level="DEBUG",
            detailed=True,
            console_output=True,
            file_output=True,
            log_file="test.log",
            log_dir=str(tmp_path),
        )
        assert root.level == logging.DEBUG
        assert _snapshot_handlers(root) == [
            ("StreamHandler", logging.DEBUG),
            ("RotatingFileHandler", logging.DEBUG),
        ]
        assert (tmp_path / "test.log").exists()
    finally:
        for h in root.handlers:
            if h not in saved_handlers:
                h.close()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_configure_with_custom_format_matches_basic_config(tmp_path: Path) -> None:
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        configure_logging(
            level="WARNING",
            fmt="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
            log_dir=str(tmp_path),
        )
        assert root.level == logging.WARNING
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0], logging.StreamHandler)
        assert root.handlers[0].formatter is not None
        assert root.handlers[0].formatter._fmt == (
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
        )
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_status_logger_is_idempotent_and_does_not_propagate() -> None:
    name = "gotham.test.status_snapshot"
    log = get_status_logger(name)
    log2 = get_status_logger(name)
    assert log is log2
    assert log.propagate is False
    status_handlers = [h for h in log.handlers if isinstance(h, StatusLoggingHandler)]
    assert len(status_handlers) == 1
    assert get_module_logger(name) is logging.getLogger(name)
    assert LoggerConfig.get_logger(name) is logging.getLogger(name)
    assert build_container().settings is None
