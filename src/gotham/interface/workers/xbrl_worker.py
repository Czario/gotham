"""Unified Redis consumer for annual and quarterly XBRL filing jobs.

Canonical worker implementation for sec-scraper queue processing.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import time
import uuid
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

from gotham.infrastructure.storage.mongo.client import (
    create_mongo_client,
    get_database,
)
from redis import Redis

from gotham.harness.orchestration.deadline import restart_deadline
from gotham.interface.composition import company_profile_kwargs
from gotham.interface.workers.progress_text import (
    elapsed_text,
    note_text,
    step_text,
)
from gotham.interface.workers.base import (
    add_queue_arguments,
    blocking_redis_client,
    consume,
    job_scope,
    requeue_delay_s,
    update_load_request_status,
)
from gotham.infrastructure.storage.redis.queue import (
    ReliableQueue,
    decode_message,
    normalize_queue_name,
)
from gotham.interface.cli.sec_scraper import (
    ProgressManager,
    SECDataScraperApp,
    parse_sec_filing_url,
)
from gotham.infrastructure.storage.redis.progress import (
    WorkerHeartbeat,
    WorkerProgressPublisher,
)

logger = logging.getLogger(__name__)

_DEFAULT_QUEUE = "sec:filings:10kq"
_HANDLED_TYPES = frozenset(
    {
        "10-K",
        "10-Q",
        "10-K/A",
        "10-Q/A",
        "20-F",
        "20-F/A",
        "10-K/10-Q",
        "10K-10Q",
    }
)


def _payload_flag(payload: dict[str, Any], key: str) -> bool:
    """A boolean queue flag; the queue may send true, "true" or "1"."""
    raw = payload.get(key)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes")
    return bool(raw)


def _start_console_recording(
    progress: Any,
    run_log: Any,
    *,
    ticker: str,
    form_type: str,
    mode: str,
    payload: dict[str, Any],
) -> Any:
    """Record this job's console output for the admin's Gotham console.

    The same output ``main`` records: what the job's progress manager prints
    (step lines, ``[source]`` lines), the current progress bar, and the RUN
    SUMMARY block. Returns the recorder (call ``finish``), or None.
    """
    from gotham.infrastructure.observability.cli_run_recorder import (
        start_worker_recording,
    )
    from gotham.interface.cli.cli_setup import show_source_lines
    from gotham.interface.cli.progress_ui import _RecordingConsole

    parts = ["worker", ticker, form_type]
    for key in ("fiscal_year", "quarter", "statement"):
        if payload.get(key):
            parts.append(f"{key}={payload[key]}")
    for key in (
        "profile_only",
        "fill_revised",
        "fill_aliases",
        "cal_q4",
        "latest",
        "no_new_concept",
    ):
        if _payload_flag(payload, key):
            parts.append(key)
    recorder = start_worker_recording(
        serial_number=run_log.serial_number,
        log_file=str(run_log.path),
        started_at_utc=run_log.started_at_utc,
        ticker=ticker,
        command=" ".join(str(p) for p in parts),
        forms_requested=form_type,
        mode=mode,
    )
    if recorder is not None:
        if isinstance(progress.console, _RecordingConsole):
            progress.console.sink = recorder.add_text
        progress.progress_sink = recorder.set_progress
        show_source_lines(progress)
    return recorder


def _run_single_mode(
    app: Any,
    payload: dict[str, Any],
    *,
    cik: str,
    ticker: str,
    label: str,
    pub: Any,
) -> bool:
    """The admin's ``--profile-only``, ``--fill-revised``, ``--fill-aliases`` and ``--cal-q4``: no filing is loaded.

    ``profile_only`` refreshes the company profile; ``fill_revised`` re-checks
    the stored filings (and amendments) for revised values.  Same as the CLI
    modes of the same name.
    """
    profile_only = _payload_flag(payload, "profile_only")
    mode = str(payload.get("mode") or "default").strip().lower()
    profile_mode = (
        "replace"
        if _payload_flag(payload, "replace") or mode == "replace"
        else "upsert"
        if _payload_flag(payload, "upsert") or mode == "upsert"
        else "default"
    )
    original_pm = app.progress
    t0 = perf_counter()
    from pathlib import Path
    from gotham.infrastructure.observability.run_logger import RunLogSession

    run_log = RunLogSession(
        ticker or cik,
        log_dir=Path(
            os.getenv("RUN_LOGS_DIR")
            or (Path(__file__).resolve().parent.parent / "logs")
        ),
    )
    run_log.attach()
    app.progress = WorkerProgressManager(pub, ticker or cik)
    recorder = _start_console_recording(
        app.progress,
        run_log,
        ticker=ticker or cik,
        form_type="profile-only"
        if profile_only
        else "cal-q4"
        if _payload_flag(payload, "cal_q4")
        else "fill-aliases"
        if _payload_flag(payload, "fill_aliases")
        else "fill-revised",
        mode=profile_mode,
        payload=payload,
    )
    try:
        with WorkerHeartbeat(pub, ticker or cik, interval_s=60):
            if _payload_flag(payload, "cal_q4"):
                text = _run_cal_q4(
                    payload, cik=cik, label=label, mode=profile_mode, pub=pub
                )
            elif profile_only:
                from gotham.application.company_profile.agent import (
                    refresh_company_profile,
                )

                pub.publish(
                    "start",
                    f"Refreshing the company profile for {label}",
                    kind="step_start",
                )
                res = refresh_company_profile(
                    cik,
                    db=get_database(),
                    mode=profile_mode,
                    **company_profile_kwargs(html_dir=app.html_download_path),
                )
                text = (
                    f"✓ Profile updated for {label}: v{res.get('profile_version')}"
                    f" - {res.get('changes_count', 0)} change(s)"
                )
            elif _payload_flag(payload, "fill_aliases"):
                from gotham.application.normalization.revisions.backfill import (
                    backfill_revised_values_for_company,
                )

                pub.publish(
                    "start",
                    f"Recording concept names for {label}",
                    kind="step_start",
                )
                res = backfill_revised_values_for_company(
                    app, cik, ticker=ticker or cik, aliases_only=True
                )
                if res.get("skipped"):
                    text = (
                        f"⏭ Skipped for {label}: {res.get('reason') or 'nothing to do'}"
                    )
                else:
                    info = res.get("aliases") or {}
                    text = (
                        f"✓ Concept names for {label}: scanned "
                        f"{res.get('filings_scanned', 0)} filing(s), "
                        f"{info.get('rows_named', 0)} row(s) got names, "
                        f"{len(info.get('unmatched') or [])} name(s) match no stored row"
                    )
            else:
                from gotham.application.normalization.revisions.backfill import (
                    backfill_revised_values_for_company,
                )

                pub.publish(
                    "start",
                    f"Backfilling revised values for {label}",
                    kind="step_start",
                )
                res = backfill_revised_values_for_company(
                    app, cik, ticker=ticker or cik
                )
                if res.get("skipped"):
                    text = (
                        f"⏭ Skipped for {label}: {res.get('reason') or 'nothing to do'}"
                    )
                else:
                    fys = res.get("revised_fiscal_years") or []
                    fy_note = f" [FY: {', '.join(map(str, fys))}]" if fys else ""
                    text = (
                        f"✓ Revised values for {label}: scanned "
                        f"{res.get('filings_scanned', 0)} filing(s), "
                        f"{res.get('revised_count', 0)} value(s) updated{fy_note}"
                    )
    except BaseException as exc:
        pub.publish(
            "summary",
            f"✗ Stopped after {elapsed_text(perf_counter() - t0)}: {str(exc)[:120]}",
            kind="summary",
        )
        app.progress = original_pm
        pub.close()
        if recorder is not None:
            recorder.finish(
                "interrupted"
                if isinstance(exc, (KeyboardInterrupt, SystemExit))
                else "failed",
                1,
            )
        run_log.close()
        raise
    app.progress = original_pm
    pub.publish(
        "summary", f"{text} ({elapsed_text(perf_counter() - t0)})", kind="summary"
    )
    pub.close()
    if recorder is not None:
        recorder.finish("completed", 0)
    run_log.close()
    return True


def _run_cal_q4(
    payload: dict[str, Any], *, cik: str, label: str, mode: str, pub: Any
) -> str:
    """``--cal-q4`` from the admin: Q4 from stored values, for the year asked or all (D-207)."""
    from gotham.application.xbrl_ingest.q4 import calculate_q4_for_company
    from gotham.domain.forms import canonicalize_statement_type

    quarter = str(payload.get("quarter") or "").strip().upper().lstrip("Q")
    if quarter and quarter != "4":
        raise ValueError("cal_q4 calculates Q4 only: leave the quarter blank or use Q4")
    raw_fy = payload.get("fiscal_year")
    fiscal_years = [int(raw_fy)] if raw_fy not in (None, "") else None
    raw_stmt = payload.get("statement")
    stmt = canonicalize_statement_type(str(raw_stmt).strip()) if raw_stmt else None
    statements = [stmt] if stmt else None
    scope = f"FY{fiscal_years[0]} Q4" if fiscal_years else "every year"
    pub.publish(
        "start",
        f"Calculating Q4 for {label} ({scope}, mode={mode})",
        kind="step_start",
    )
    res = calculate_q4_for_company(
        get_database(),
        cik,
        mode=mode,
        fiscal_years=fiscal_years,
        statement_types=statements,
    )
    parts = [
        f"{name} {res.get(key, 0)}"
        for key, name in (
            ("deleted", "deleted"),
            ("inserted", "inserted"),
            ("updated", "updated"),
            ("skipped", "kept (already stored)"),
        )
        if res.get(key)
    ]
    years = res.get("fiscal_years") or []
    span = (
        (f"FY{years[0]}" if len(years) == 1 else f"FY{years[0]}-FY{years[-1]}")
        if years
        else "no annual data"
    )
    text = f"✓ Q4 for {label} {span}: {', '.join(parts) or 'no changes'}"
    return text


def _target_forms_for_payload(form_type: str) -> list[str]:
    ft = (form_type or "").strip().upper()
    if ft in {"10-K/10-Q", "10K-10Q"}:
        return ["10-K", "10-Q"]
    if ft in {"20-F", "20-F/A"}:
        return ["20-F", "20-F/A"]
    if ft in {"10-K", "10-K/A"}:
        return ["10-K", "10-K/A"]
    if ft in {"10-Q", "10-Q/A"}:
        return ["10-Q", "10-Q/A"]
    return ["10-K", "10-Q", "20-F", "20-F/A"]


def _resolve_cik_for_ticker(ticker: str) -> str | None:
    if not ticker:
        return None
    try:
        from gotham.infrastructure.sec.ticker_resolver import get_ticker_to_cik

        mapped = {k.upper(): v for k, v in get_ticker_to_cik().items()}.get(
            ticker.upper()
        )
        if mapped:
            return str(mapped).zfill(10)
    except Exception:
        pass
    try:
        uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
        db_name = os.getenv("DATABASE_NAME", "normalize_data")
        with create_mongo_client(uri, server_selection_timeout_ms=5000) as mongo:
            doc = mongo[db_name]["companies"].find_one(
                {"ticker_symbol": ticker.upper()}, {"cik": 1}
            )
            if doc and doc.get("cik"):
                return str(doc["cik"]).zfill(10)
    except Exception:
        pass
    return None


class WorkerProgressManager(ProgressManager):
    """ProgressManager subclass that forwards every set_status / status / error
    call to Redis instead of tqdm.
    """

    def __init__(self, pub: WorkerProgressPublisher, ticker: str) -> None:
        super().__init__(verbose=False, parallel=False)
        self._pub = pub
        self._ticker = ticker
        self._last_step: str | None = None

    def set_status(self, msg: str) -> None:  # type: ignore[override]
        from gotham.harness.tracing.hooks import is_chatter

        clean = msg.strip()
        if not clean:
            return
        super().set_status(clean)  # the company bar, like the CLI
        # Per-call chatter is a transient status for the job header, not a
        # log line; a repeated milestone is published once (D-158).
        if is_chatter(clean):
            self._pub.publish("step", clean, kind="status")
            return
        text = step_text(clean)
        if not text or text == self._last_step:
            return
        self._last_step = text
        self._pub.publish("step", text, kind="step_start")

    def status(self, msg: str) -> None:  # type: ignore[override]
        super().status(msg)  # printed (and recorded) like the CLI
        text = note_text(msg)
        if text:
            self._pub.publish("info", text, kind="step_end")

    def error(self, msg: str) -> None:  # type: ignore[override]
        super().error(msg)
        text = note_text(msg)
        if text:
            self._pub.publish("error", text, kind="call")


def _update_load_request_status(
    payload: dict[str, Any],
    status: str,
    period_of_report: str | None = None,
) -> bool | None:
    """Update StockLoadRequest.status (shared: ``workers.base``, D-69).

    False means the request was deleted (see ``update_load_request_status``).
    """
    return update_load_request_status(
        payload, status, period_of_report, mongo_client=create_mongo_client, log=logger
    )


def _build_app() -> SECDataScraperApp:
    """Build and initialise the SECDataScraperApp."""
    progress = ProgressManager(verbose=False, parallel=False)
    app = SECDataScraperApp(
        start_year=2010,
        end_year=None,
        enable_dimensions=True,
        target_fiscal_year=None,
        target_fiscal_quarter=None,
        reload=False,
        latest=False,
        html_download_path=os.getenv("SEC_HTML_DOWNLOAD_PATH") or None,
        enable_reconciliation=True,
        progress=progress,
    )
    if not app.setup_database():
        raise RuntimeError("Failed to set up database")
    return app


def _latest_for_payload(payload: dict[str, Any], fiscal_year: Any) -> bool:
    """The job's --latest: the payload's ``latest`` flag when given."""
    raw = payload.get("latest")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return not bool(fiscal_year)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes")
    return bool(raw)


def _load_succeeded(entry: Any, *, full_history: bool) -> bool:
    """Whether a company load counts as done.

    A ``--latest`` load is one filing, so any failed filing fails the job and
    it is retried. A complete-history load counts as done when the company
    load ran: filings that cannot be loaded (e.g. pre-iXBRL ones whose values
    cannot be verified) are logged, and retrying would only re-run every
    filing to fail the same way.
    """
    if not isinstance(entry, dict):
        return bool(entry)
    if not entry.get("success", False):
        return False
    left = entry.get("left") or []
    if left:
        # filings the SEC did not serve, or that the job's limits cut off: the
        # job is not done, it is retried and then loads only these
        logger.warning("%s; the job will be retried", _left_text(left))
        return False
    failed = int(entry.get("failed", 0) or 0)
    if failed and full_history:
        logger.warning(
            "Complete-history load: %d of %d filing(s) could not be loaded",
            failed,
            entry.get("total_filings") or failed + int(entry.get("processed", 0) or 0),
        )
        return True
    return not failed


def _start_text(form_type: str, label: str, acc_desc: str) -> str:
    """'Loading the latest 10-K/10-Q filing for Example Corp.'"""
    if acc_desc == "latest":
        what = f"the latest {form_type} filing"
    elif acc_desc == "all filings":
        what = f"all {form_type} filings"
    else:
        what = f"{form_type} filing {acc_desc}"
    return f"Loading {what} for {label}"


def _saved_text(
    period_label: Any, report_date: Any, form_type: str, elapsed: str
) -> str:
    """'✓ Saved FY2026 Q3 (10-Q) in 19.9s'; the period is left out when unknown."""
    period = str(period_label or "").replace("FY ", "FY").strip()
    if period.startswith("FY?"):
        period = ""
    if not period and report_date:
        period = f"the period ending {str(report_date)[:10]}"
    what = f"{period} ({form_type})" if period else form_type
    return f"\u2713 Saved {what} in {elapsed}"


def _full_load_text(counts: dict[str, Any], elapsed: str) -> str | None:
    """'✓ Loaded all filings in 3m 12s: 5 saved, 20 already stored, 1 not loaded'."""
    try:
        saved = int(counts.get("processed") or 0)
        stored = int(counts.get("skipped") or 0)
        failed = int(counts.get("failed") or 0)
    except (TypeError, ValueError):
        return None
    if not saved and not failed:
        total = int(counts.get("total_filings") or stored)
        return (
            f"\u2713 Already up to date: all {total} filing"
            f"{'' if total == 1 else 's'} are stored ({elapsed})"
        )
    parts = [f"{saved} saved"]
    if stored:
        parts.append(f"{stored} already stored")
    if failed:
        parts.append(f"{failed} not loaded")
    return f"\u2713 Loaded all filings in {elapsed}: {', '.join(parts)}"


def _nothing_new_text(counts: dict[str, Any], elapsed: str) -> str | None:
    """A latest load that found its filing already stored saved nothing; say so.

    '✓ Nothing new in 1.7s: the latest filing is already stored. To load it again,
    use Upsert (fill gaps) or Replace (reload it)'
    """
    try:
        saved = int(counts.get("processed") or 0)
        stored = int(counts.get("skipped") or 0)
        failed = int(counts.get("failed") or 0)
    except (TypeError, ValueError):
        return None
    if saved or failed or not stored:
        return None
    return (
        f"\u2713 Nothing new in {elapsed}: the latest filing is already stored, so "
        "no values were written. To load it again use Upsert (fill gaps) or "
        "Replace (reload it)"
    )


def _failure_detail(outcome: Any) -> str:
    """Why the filing agent's last run did not save, in one sentence.

    'The persist step failed: Cannot run a pre-write replacement ...'
    'The filing was not written (decision: skip): 3 blocking findings'
    """
    if not isinstance(outcome, dict) or not outcome:
        return "the run stopped before the filing agent ran (see the worker log)"
    reason = str(outcome.get("reason") or "no reason was recorded")[:300]
    step = str(outcome.get("step") or "").removesuffix("_node").replace("_", " ")
    if outcome.get("status") == "failed":
        where = f"the {step} step failed" if step else "the filing agent failed"
        return f"{where}: {reason}"
    action = outcome.get("action")
    decided = f" (decision: {action})" if action else ""
    return f"the filing was not written{decided}: {reason}"


#: the worker's retry limit (set from ``--max-attempts`` when it starts)
_MAX_ATTEMPTS = 3


def _left_text(left: list[dict[str, Any]]) -> str:
    """'2 filings are still not loaded (the SEC did not answer): FY2024 Q1 10-Q, ...'"""
    names = ", ".join(
        f"{item.get('period') or '?'} {item.get('form') or ''}".strip()
        for item in left[:6]
    )
    more = f" and {len(left) - 6} more" if len(left) > 6 else ""
    why = "; ".join(
        dict.fromkeys(
            str(item.get("reason") or "the SEC did not answer") for item in left
        )
    )
    noun = "filing is" if len(left) == 1 else "filings are"
    return f"{len(left)} {noun} still not loaded ({why}): {names}{more}"


def _process_payload(app: SECDataScraperApp, payload: dict[str, Any]) -> bool:
    """Process one XBRL filing message (10-K, 10-Q, 20-F, 10-K/10-Q, amendments)."""
    from pathlib import Path
    from gotham.infrastructure.observability.run_logger import RunLogSession
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        format_run_report_text,
        save_run_report,
        snapshot_company_state,
    )

    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    load_request_id = payload.get("load_request_id")
    ticker = (payload.get("ticker") or "").upper()
    form_type = (
        payload.get("filing_type") or payload.get("form_type") or "10-K/10-Q"
    ).upper()

    # Resolve (cik, accession_number) from filing_url, filing_href, or explicit payload fields
    cik: str | None = None
    accession_number: str | None = None
    raw_url = payload.get("filing_url") or payload.get("filing_href")
    if raw_url:
        filing_info = parse_sec_filing_url(str(raw_url))
        if filing_info:
            cik = filing_info["cik"]
            accession_number = filing_info["accession_number"]

    if not cik and payload.get("cik"):
        digits = "".join(ch for ch in str(payload["cik"]) if ch.isdigit())
        if digits:
            cik = digits.zfill(10)
    if not cik and ticker:
        cik = _resolve_cik_for_ticker(ticker)
    if not accession_number and payload.get("accession_number"):
        accession_number = str(payload["accession_number"]).strip() or None

    if not cik:
        logger.error(
            "Queue message could not resolve CIK (ticker=%r, url=%r): %s",
            ticker,
            raw_url,
            payload,
        )
        return False

    label = payload.get("company_name") or ticker or cik
    pub = WorkerProgressPublisher(redis_url, ticker or cik, load_request_id)

    # The app lives across jobs: forget what the last job (or data deleted since
    # it ran) left in memory, so concepts are looked up in the database again.
    reset_caches = getattr(app, "reset_job_caches", None)
    if callable(reset_caches):
        reset_caches()

    if any(
        _payload_flag(payload, key)
        for key in ("profile_only", "fill_revised", "fill_aliases", "cal_q4")
    ):
        return _run_single_mode(
            app, payload, cik=cik, ticker=ticker, label=label, pub=pub
        )

    if not load_request_id and ticker:
        _cv_q = getattr(app, "_cv_quarterly_col", None)
        _cv_a = getattr(app, "_cv_annual_col", None)
        has_data = False
        for col in [c for c in [_cv_q, _cv_a] if c is not None]:
            if col.count_documents({"cik": cik}, limit=1):
                has_data = True
                break
        if not has_data:
            pub.publish(
                "skip",
                f"Skipped: no financial data is stored for {ticker} yet",
                kind="skip",
            )
            pub.close()
            logger.info(
                "10-K/Q skipped for %s (CIK %s) — no prior normalize_data", ticker, cik
            )
            return True

    # KB-19 (D-114): validate the statement before the long-lived app is
    # changed; raising after the changes below (and before the try/restore)
    # left this job's progress manager and write mode on the app.
    raw_stmt = payload.get("statement") or payload.get("target_statement")
    target_statement = None
    if raw_stmt and str(raw_stmt).strip():
        from gotham.domain.forms import canonicalize_statement_type

        try:
            target_statement = canonicalize_statement_type(str(raw_stmt).strip())
        except ValueError:
            pub.close()
            raise

    original_pm = app.progress
    original_reload = getattr(app, "reload", False)
    original_replace = getattr(app, "replace", False)
    original_latest = getattr(app, "latest", False)
    original_target_forms = getattr(app, "target_forms", None)
    original_fy = getattr(app, "target_fiscal_year", None)
    original_fq = getattr(app, "target_fiscal_quarter", None)
    original_no_new_concept = getattr(app, "no_new_concept", False)
    original_target_statement = getattr(app, "target_statement", None)

    app.progress = WorkerProgressManager(pub, ticker or cik)
    # Respect explicit write mode:
    # - default: resume mode (skip filings already stored in MongoDB)
    # - upsert:  reprocess & update differing values / fill gaps non-destructively
    # - replace: delete all existing values for target period first, then insert fresh
    mode = str(payload.get("mode") or "default").strip().lower()
    # A retry after the SEC did not serve some filings loads only those: the
    # others are stored, so a replace or upsert would redo them for nothing.
    resume_left = _payload_flag(payload, "resume_left")
    if resume_left:
        mode = "default"
    app.replace = (
        bool(payload.get("replace")) or mode == "replace"
    ) and not resume_left
    app.reload = (
        bool(payload.get("upsert")) or app.replace or mode == "upsert"
    ) and not resume_left
    app.no_new_concept = bool(payload.get("no_new_concept"))
    app.target_statement = target_statement
    app.target_forms = _target_forms_for_payload(form_type)
    raw_fy = payload.get("fiscal_year")
    app.target_fiscal_year = (
        int(raw_fy) if raw_fy is not None and str(raw_fy).strip().isdigit() else None
    )
    raw_q = payload.get("quarter")
    if raw_q is not None and str(raw_q).strip():
        q_clean = str(raw_q).strip().upper()
        app.target_fiscal_quarter = (
            q_clean if q_clean.startswith("Q") else f"Q{q_clean}"
        )
    else:
        app.target_fiscal_quarter = None

    started_utc = datetime.now(timezone.utc)
    logs_dir = Path(
        os.getenv("RUN_LOGS_DIR") or (Path(__file__).resolve().parent.parent / "logs")
    )
    run_log = RunLogSession(ticker or cik, log_dir=logs_dir)
    run_log.attach()
    recorder = _start_console_recording(
        app.progress,
        run_log,
        ticker=ticker or cik,
        form_type=form_type,
        mode=mode,
        payload=payload,
    )

    try:
        report_db = get_database()
    except Exception:
        report_db = None
    snap_before = snapshot_company_state(
        report_db,
        cik,
        fiscal_year=app.target_fiscal_year,
        quarter=app.target_fiscal_quarter,
    )

    acc_desc = accession_number or (
        "latest"
        if _latest_for_payload(payload, app.target_fiscal_year)
        else "all filings"
    )
    pub.publish("start", _start_text(form_type, label, acc_desc), kind="step_start")
    if resume_left:
        pub.publish(
            "info",
            "↻ Continuing: only the filings that were not loaded last time are loaded",
            kind="step_end",
        )
    logger.info(
        "Processing %s filing for %s (CIK %s) accession=%s mode=%s no_new_concept=%s statement=%s",
        form_type,
        label,
        cik,
        acc_desc,
        mode,
        app.no_new_concept,
        app.target_statement,
    )

    # this job's outcome and saved period only (the app is reused across jobs)
    app._last_agent_outcome = None
    app._last_period_label = None
    app._last_report_date = None
    app._last_form_type = None
    full_load_counts: dict[str, Any] | None = None
    left_filings: list[dict[str, Any]] = []
    latest_counts: dict[str, Any] | None = None
    t0 = perf_counter()
    try:
        with WorkerHeartbeat(pub, ticker or cik, interval_s=60):
            if accession_number:
                success = bool(
                    app.process_single_filing_from_url(cik, accession_number)
                )
            else:
                # Manual trigger with no accession/URL. ``latest`` true is the
                # CLI's --latest (most recent filing only); false loads every
                # filing since the start year, like the CLI without --latest.
                # Absent: latest unless a fiscal year was asked for.
                app.latest = _latest_for_payload(payload, app.target_fiscal_year)
                res_map = app.process_multiple_companies([cik], resume=True)
                entry = res_map.get(cik) if isinstance(res_map, dict) else None
                if not app.latest and isinstance(entry, dict):
                    full_load_counts = entry
                if app.latest and isinstance(entry, dict):
                    latest_counts = entry
                if isinstance(entry, dict):
                    left_filings = list(entry.get("left") or [])
                success = _load_succeeded(entry, full_history=not app.latest)
                # Filings load oldest first, so revised values are recorded
                # as they load; --fill-revised re-checks stored filings.
    except BaseException as exc:
        elapsed_s = perf_counter() - t0
        elapsed_str = elapsed_text(elapsed_s)
        reason = (
            "worker stopped (SIGTERM)"
            if isinstance(exc, SystemExit)
            else "interrupted"
            if isinstance(exc, KeyboardInterrupt)
            else str(exc)[:120]
        )
        pub.publish(
            "summary", f"✗ Stopped after {elapsed_str}: {reason}", kind="summary"
        )
        app.progress = original_pm
        app.reload = original_reload
        app.replace = original_replace
        app.latest = original_latest
        app.target_forms = original_target_forms
        app.target_fiscal_year = original_fy
        app.target_fiscal_quarter = original_fq
        app.no_new_concept = original_no_new_concept
        app.target_statement = original_target_statement
        pub.close()
        if recorder is not None:
            recorder.finish(
                "interrupted"
                if isinstance(exc, (KeyboardInterrupt, SystemExit))
                else "failed",
                1,
            )
        run_log.close()
        raise

    elapsed_s = perf_counter() - t0
    elapsed_str = elapsed_text(elapsed_s)

    # Keep the filing behind every value the company has, for audit (D-156).
    restart_deadline()  # this and the profile are not the last filing's time
    try:
        from gotham.infrastructure.documents.value_filings import (
            ensure_value_filings,
        )

        ensure_value_filings(
            app.db,
            app.sec_client,
            cik,
            app.sec_client.get_ticker_from_cik(cik) or ticker or cik,
        )
    except Exception as exc:  # noqa: BLE001 - the filing itself already processed
        logger.warning("Storing cited filings failed for %s: %s", cik, exc)

    # Persist structured run summary into normalize_data.gotham_run_reports
    try:
        snap_after = snapshot_company_state(
            report_db,
            cik,
            fiscal_year=app.target_fiscal_year,
            quarter=app.target_fiscal_quarter,
        )
        stage = diff_stage(
            snap_before,
            snap_after,
            stage_name=form_type,
            stage_forms=app.target_forms or [form_type],
            duration_seconds=elapsed_s,
        )
        rep = build_run_report(
            serial_number=run_log.serial_number,
            ticker=ticker or cik,
            cik=cik,
            forms_requested=form_type,
            mode=mode,
            log_file=str(run_log.path),
            started_at_utc=started_utc,
            finished_at_utc=datetime.now(timezone.utc),
            stages=[stage],
            target_fiscal_year=app.target_fiscal_year,
            target_quarter=app.target_fiscal_quarter,
            status="success" if success else "failed",
        )
        save_run_report(report_db, rep)
        # D-173: the summary table only; the full report is saved in the DB
        summary_text = format_run_report_text(rep, details=False)
        run_log.write_raw(summary_text)
        if recorder is not None:
            recorder.add_text(summary_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to record gotham_run_reports for %s: %s", label, exc)

    if success:
        # Best-effort continuous profile update after official XBRL filing saves
        try:
            from gotham.application.company_profile.agent import refresh_company_profile

            refresh_company_profile(
                cik,
                db=get_database(),
                mode="default",
                **company_profile_kwargs(html_dir=app.html_download_path),
            )
        except Exception as _prof_exc:  # noqa: BLE001
            logger.debug(
                "Post-save profile refresh skipped for %s: %s", label, _prof_exc
            )

        summary = (
            (
                _full_load_text(full_load_counts, elapsed_str)
                if full_load_counts is not None
                else None
            )
            or (
                _nothing_new_text(latest_counts, elapsed_str)
                if latest_counts is not None
                else None
            )
            or _saved_text(
                getattr(app, "_last_period_label", None),
                getattr(app, "_last_report_date", None)
                or payload.get("period_of_report"),
                getattr(app, "_last_form_type", None) or form_type,
                elapsed_str,
            )
        )
        pub.publish("summary", summary, kind="summary")
        logger.info(
            "✅ Saved filing %s for %s  elapsed=%s", acc_desc, label, elapsed_str
        )
    elif left_filings:
        # remembered for the retry: the next try loads only these
        detail = _left_text(left_filings)
        if full_load_counts is not None and full_load_counts.get("total_filings"):
            done = int(full_load_counts.get("processed") or 0) + int(
                full_load_counts.get("skipped") or 0
            )
            total = full_load_counts["total_filings"]
            detail = f"{done} of {total} filings are loaded. {detail}"
        payload["resume_left"] = True
        payload["left_filings"] = [
            str(item.get("accession") or "") for item in left_filings
        ]
        payload["last_error"] = detail
        tried = int(payload.get("attempts") or 0) + 1
        if tried < _MAX_ATTEMPTS:
            next_step = (
                f"It is tried again automatically (try {tried} of {_MAX_ATTEMPTS} "
                "done); filings already loaded are kept."
            )
        else:
            next_step = (
                f"All {_MAX_ATTEMPTS} automatic tries are used. Nothing was lost: "
                "load this company again and only these are loaded."
            )
        pub.publish(
            "summary",
            f"↻ Not complete after {elapsed_str}: {detail[:200]}. {next_step}",
            kind="summary",
        )
        if recorder is not None:
            recorder.add_text(f"↻ Not complete after {elapsed_str}: {detail[:300]}")
        logger.warning("↻ Incomplete load for %s: %s", label, detail)
    else:
        detail = _failure_detail(getattr(app, "_last_agent_outcome", None))
        pub.publish(
            "summary",
            f"✗ Failed after {elapsed_str}: {detail[:160]}",
            kind="summary",
        )
        if recorder is not None:
            recorder.add_text(f"✗ Failed after {elapsed_str}: {detail[:300]}")
        logger.warning("❌ Failed filing %s for %s: %s", acc_desc, label, detail)

    app.progress = original_pm
    app.reload = original_reload
    app.replace = original_replace
    app.latest = original_latest
    app.target_forms = original_target_forms
    app.target_fiscal_year = original_fy
    app.target_fiscal_quarter = original_fq
    app.no_new_concept = original_no_new_concept
    app.target_statement = original_target_statement
    pub.close()
    if recorder is not None:
        recorder.finish("completed" if success else "failed", 0 if success else 1)
    run_log.close()
    return success


def _decode(raw_message: Any) -> dict[str, Any]:
    return decode_message(
        raw_message.decode("utf-8")
        if isinstance(raw_message, bytes)
        else str(raw_message)
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sec-scraper-worker",
        description="Consume annual/quarterly filing jobs from Redis and run the XBRL pipeline.",
    )
    add_queue_arguments(
        parser,
        redis_url_default="redis://localhost:6379/0",
        default_queue=_DEFAULT_QUEUE,
        default_dead_letter_queue="sec:filings:dlq:10kq",
        max_attempts_default=min(3, max(1, int(os.getenv("REDIS_MAX_ATTEMPTS", "3")))),
        max_attempts_help="Retry limit before moving a job to the dead-letter queue (max 3).",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Enable info-level logging."
    )
    return parser.parse_args(argv)


def _make_client(redis_url: str, poll_timeout: int) -> Redis:
    return blocking_redis_client(redis_url)


def main(argv: list[str] | None = None) -> None:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    args = _parse_args(argv)
    global _MAX_ATTEMPTS
    _MAX_ATTEMPTS = args.max_attempts

    root = logging.getLogger()
    root.handlers.clear()
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root.addHandler(_handler)
    root.setLevel(logging.WARNING)
    logging.getLogger("worker_10kq").setLevel(logging.INFO)
    logging.getLogger("workers.queue_worker").setLevel(logging.INFO)
    logging.getLogger("shared.sec_html_sign").setLevel(logging.INFO)
    logging.getLogger("earnings_agents.integrations.playwright").setLevel(logging.INFO)
    # D-172: where each filing's numbers come from and how they were checked
    logging.getLogger("filing.source").setLevel(logging.INFO)
    logger.setLevel(logging.INFO)

    if args.verbose:
        for _noisy in ("sec_scraper_cli",):
            logging.getLogger(_noisy).setLevel(logging.INFO)

    from gotham.infrastructure.verification.sec_html_gate import (
        log_chromium_sandbox_status,
    )

    log_chromium_sandbox_status("worker-10kq", keep_warm=True)
    from gotham.interface.composition import (
        check_agent_provider,
        install_company_lock,
        install_tracing,
    )

    check_agent_provider("filings")  # HAR-16: fail at startup, not per job
    install_company_lock()  # CONC-1a: one company's writes at a time, across workers
    install_tracing("xbrl-worker")  # OBS-5: OTEL_TRACING=1 writes spans

    queue_name = normalize_queue_name(args.queue_name)
    dead_letter_queue = normalize_queue_name(args.dead_letter_queue)
    client: Redis = _make_client(args.redis_url, args.poll_timeout)

    app = _build_app()
    logger.info(
        "Gotham XBRL worker (10-K, 10-Q, 20-F, 10-K/10-Q, amendments) listening on Redis queue '%s'",
        queue_name,
    )

    def _sigterm(_signum, _frame):  # noqa: ANN001
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _sigterm)

    jobs = ReliableQueue(
        client,
        queue_name,
        dead_letter_queue,
        max_attempts=args.max_attempts,
        on_dead_letter=lambda p: _update_load_request_status(p, "failed"),
    )

    def _handle(raw_message: Any, payload: dict[str, Any]) -> None:
        form_type = (
            payload.get("filing_type") or payload.get("form_type") or ""
        ).upper()

        if form_type not in _HANDLED_TYPES:
            logger.warning(
                "Unsupported form_type %r on annual/quarterly queue — skipping",
                form_type,
            )
            jobs.ack(raw_message)
            return

        attempts = int(payload.get("attempts") or 0)
        success = False
        if _update_load_request_status(payload, "processing") is False:
            # The request was deleted in the admin panel: the job is
            # cancelled, so it is dropped instead of run (or run again after
            # a worker restart).
            logger.warning(
                "Load request %s for %s was deleted; dropping its job",
                payload.get("load_request_id"),
                payload.get("ticker"),
            )
            jobs.ack(raw_message)
            return
        run_id = uuid.uuid4().hex  # one id for this attempt's traces and limits

        try:
            with job_scope(
                jobs,
                run_id,
                attributes={
                    "ticker": payload.get("ticker"),
                    "form": payload.get("form_type") or payload.get("filing_type"),
                    "attempt": attempts + 1,
                    "pipeline": "xbrl",
                },
            ):
                success = _process_payload(app, payload)
        except (KeyboardInterrupt, SystemExit):
            jobs.release(raw_message)
            logger.info(
                "Worker shutdown mid-job — requeued %s",
                payload.get("ticker"),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            payload["last_error"] = str(exc)
            logger.exception(
                "Unhandled error processing filing for %s", payload.get("ticker")
            )

        if success:
            _update_load_request_status(
                payload,
                "completed",
                period_of_report=getattr(app, "_last_period_label", None)
                or getattr(app, "_last_report_date", None),
            )
            jobs.ack(raw_message)
        else:
            payload["attempts"] = attempts + 1
            payload["failed_at"] = time.time()
            if payload["attempts"] < args.max_attempts:
                logger.warning(
                    "Filing job failed; retrying attempt %d/%d for %s",
                    payload["attempts"],
                    args.max_attempts,
                    payload.get("ticker"),
                )
                time.sleep(requeue_delay_s(args.retry_delay, payload["attempts"]))
                jobs.move_to(
                    raw_message,
                    queue_name,
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                )
            else:
                logger.error(
                    "Filing job exhausted %d retries; moving to dead-letter queue '%s' for %s",
                    args.max_attempts,
                    dead_letter_queue,
                    payload.get("ticker"),
                )
                _update_load_request_status(payload, "failed")
                jobs.move_to(
                    raw_message,
                    dead_letter_queue,
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                )

    try:
        consume(
            jobs,
            poll_timeout=args.poll_timeout,
            once=args.once,
            reconnect=lambda: _make_client(args.redis_url, args.poll_timeout),
            decode=_decode,
            decode_errors=(json.JSONDecodeError, ValueError),
            handle=_handle,
            log=logger,
        )

    finally:
        jobs.close()
        try:
            app.cleanup()
        except Exception:
            logger.exception("App cleanup failed")


if __name__ == "__main__":
    main()
