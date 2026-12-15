"""Per-run setup of ``main``: logging, run log, progress UI, HTML path (D-145)."""

import argparse
import logging
import os
from pathlib import Path
from typing import Any

from gotham.interface.cli.progress_ui import (
    ProgressManager,
    _RecordingConsole,
)
from gotham.domain.forms import (
    parse_sec_filing_url,
)
from gotham.interface.cli.scraper_base import logger


def configure_logging(args: argparse.Namespace) -> None:
    # Configure logging
    if args.debug:
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="DEBUG", detailed=True, console_output=True)
        logger.info("Debug logging enabled")
    elif args.verbose:
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="INFO", detailed=True, console_output=True)
        logger.info("Verbose logging enabled")
    else:
        # Clean mode: suppress logger console output; detailed logs go to the run log file
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="INFO", console_output=False)


def open_run_log(args: argparse.Namespace) -> Any:
    """Attach the full detailed log file of this run."""
    # Always write full detailed logs for every run into:
    #   <repo>/logs/<serialnumber>-<ticker>-<timestamp_utc>.log
    from gotham.infrastructure.observability.run_logger import RunLogSession

    _log_ticker_tokens: list[str] = []
    if args.companies:
        _log_ticker_tokens = list(args.companies)
    elif args.file:
        _log_ticker_tokens = [Path(args.file).stem]
    elif args.url:
        _url_info = parse_sec_filing_url(args.url)
        if _url_info and _url_info.get("cik"):
            _log_ticker_tokens = [_url_info["cik"]]
    _run_logs_dir = Path(__file__).resolve().parent / "logs"
    run_log = RunLogSession(
        _log_ticker_tokens or "RUN", log_dir=_run_logs_dir, debug=args.debug
    )
    run_log.attach()
    return run_log


class _SourceLineHandler(logging.Handler):
    """Prints ``filing.source`` lines on the console as ``[source]`` lines (D-172)."""

    def __init__(self, progress: ProgressManager):
        super().__init__(level=logging.INFO)
        self.progress = progress

    def emit(self, record: logging.LogRecord) -> None:
        try:
            mark = "  ⚠ " if record.levelno >= logging.WARNING else "  "
            self.progress.status(f"{mark}[source]  {record.getMessage()}")
        except Exception:  # noqa: BLE001 - a console line must never fail a run
            pass


def show_source_lines(progress: ProgressManager) -> None:
    """Show where each filing's numbers come from on the console (D-172).

    In verbose mode ``progress.status`` prints nothing: the logger's console
    output already shows these lines.
    """
    from gotham.harness.tracing.hooks import SOURCE_LOGGER_NAME

    source = logging.getLogger(SOURCE_LOGGER_NAME)
    source.setLevel(logging.INFO)
    for old in [h for h in source.handlers if isinstance(h, _SourceLineHandler)]:
        source.removeHandler(old)
    source.addHandler(_SourceLineHandler(progress))


def start_run_recording(
    args: argparse.Namespace,
    raw_argv: Any,
    run_log: Any,
    progress: ProgressManager,
) -> Any:
    """Record the console output of this run for the admin's Gotham log view.

    Returns the recorder (call ``finish`` when the run ends), or None for a dry
    run or when MongoDB is not available. Never raises.
    """
    if getattr(args, "dry_run", False):
        return None
    try:
        from gotham.infrastructure.observability.cli_run_recorder import (
            CliRunRecorder,
        )
        from gotham.infrastructure.storage.mongo.client import get_database

        tickers = list(args.companies or []) or [
            Path(args.file).stem if args.file else "RUN"
        ]
        command = "main " + " ".join(str(a) for a in raw_argv)
        recorder = CliRunRecorder(
            get_database(),
            serial_number=run_log.serial_number,
            tickers=[str(t).upper() for t in tickers],
            command=command,
            forms_requested=str(getattr(args, "form", "") or ""),
            mode=(
                "replace" if args.replace else "upsert" if args.upsert else "default"
            ),
            log_file=str(run_log.path),
            started_at_utc=run_log.started_at_utc,
        )
        recorder.start()
        recorder.add_text("$ " + command)
        if isinstance(progress.console, _RecordingConsole):
            progress.console.sink = recorder.add_text
        progress.progress_sink = recorder.set_progress
        return recorder
    except Exception:  # noqa: BLE001 - recording must never stop a run
        logger.warning("CLI run recording could not start", exc_info=True)
        return None


def start_progress(args: argparse.Namespace, is_verbose: bool) -> ProgressManager:
    """The progress UI, its SIGINT handler, and the startup log lines."""
    # Build the Rich progress manager (verbose=True disables live bars)
    progress = ProgressManager(verbose=is_verbose, parallel=False)

    # Install a SIGINT handler so the first Ctrl+C immediately tears down the
    # progress bars (stopping any half-drawn refresh) before the normal
    # KeyboardInterrupt unwinding runs the graceful shutdown path below.
    import signal as _signal

    def _handle_sigint(signum, frame):
        try:
            progress.close_all()
        except Exception:
            pass
        raise KeyboardInterrupt

    _signal.signal(_signal.SIGINT, _handle_sigint)
    show_source_lines(progress)

    # Log startup information
    logger.info("=" * 80)
    logger.info("SEC Data Scraper v9 - Enhanced with DRY Principles")
    logger.info("=" * 80)
    logger.info(f"Arguments: {vars(args)}")
    if not getattr(args, "only_download_files", False) and not getattr(
        args, "dry_run", False
    ):
        from gotham.infrastructure.verification.sec_html_gate import (
            log_chromium_sandbox_status,
        )

        log_chromium_sandbox_status("cli", keep_warm=True)
    return progress


def resolve_html_download_path(
    args: argparse.Namespace, progress: ProgressManager, is_verbose: bool
) -> str:
    """Directory for filing HTML, or "" when downloads are disabled."""
    # HTML download: enabled by default; disabled only with --no-download-html-filings.
    html_download_path = ""
    if not args.no_download_html_filings:
        raw_download_path = os.getenv("SEC_HTML_DOWNLOAD_PATH") or str(
            Path.home() / "sec_html_filings"
        )
        try:
            html_path = Path(raw_download_path)
            html_path.mkdir(parents=True, exist_ok=True)
            if not html_path.is_dir():
                print(
                    f"⚠️  HTML download path is not a directory: {raw_download_path} — HTML downloads disabled"
                )
                html_download_path = ""
            else:
                html_download_path = str(html_path.resolve())
                if is_verbose:
                    progress.write(
                        f"📁 HTML filings will be saved to: {html_download_path}"
                    )
        except Exception as e:
            print(f"⚠️  Invalid HTML download path: {e} — HTML downloads disabled")
            html_download_path = ""
    return html_download_path
