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

from gotham.interface.composition import company_profile_kwargs
from gotham.interface.workers.base import (
    add_queue_arguments,
    blocking_redis_client,
    consume,
    job_scope,
    record_run,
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
        # Per-call chatter is a transient status for the job header, not a
        # log line; a repeated milestone is published once (D-158).
        if is_chatter(clean):
            self._pub.publish("step", clean, kind="status")
            return
        if clean == self._last_step:
            return
        self._last_step = clean
        self._pub.publish("step", f"► {clean}", kind="step_start")

    def status(self, msg: str) -> None:  # type: ignore[override]
        clean = msg.strip()
        if clean:
            self._pub.publish("info", clean, kind="step_end")

    def error(self, msg: str) -> None:  # type: ignore[override]
        clean = msg.strip()
        if clean:
            self._pub.publish("error", clean, kind="call")


def _update_load_request_status(
    payload: dict[str, Any],
    status: str,
    period_of_report: str | None = None,
) -> None:
    """Update StockLoadRequest.status (shared: ``workers.base``, D-69)."""
    update_load_request_status(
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
    failed = int(entry.get("failed", 0) or 0)
    if failed and full_history:
        logger.warning(
            "Complete-history load: %d of %d filing(s) could not be loaded",
            failed,
            entry.get("total_filings") or failed + int(entry.get("processed", 0) or 0),
        )
        return True
    return not failed


def _collects_revisions(app: Any) -> bool:
    """A full load (not --latest, no fiscal year or quarter) collects revisions."""
    return not (
        getattr(app, "latest", False)
        or getattr(app, "target_fiscal_year", None)
        or getattr(app, "target_fiscal_quarter", None)
    )


def _collect_revised_values(app: Any, cik: str, ticker: str) -> None:
    """The CLI's after-load revised-value pass (D-150) for a full load."""
    from gotham.application.normalization.revisions import backfill

    try:
        res = backfill.backfill_revised_values_for_company(app, cik, ticker=ticker)
    except Exception as exc:  # noqa: BLE001 - the load itself already succeeded
        logger.warning("Revised-value pass failed for %s: %s", ticker, exc)
        return
    count = (res or {}).get("revised_count", 0)
    if count:
        logger.info("%s: %d revised value(s) recorded", ticker, count)


def _process_payload(app: SECDataScraperApp, payload: dict[str, Any]) -> bool:
    """Process one XBRL filing message (10-K, 10-Q, 20-F, 10-K/10-Q, amendments)."""
    from datetime import datetime, timezone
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
                f"skipped — no existing normalize_data for {ticker}",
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
    app.replace = bool(payload.get("replace")) or mode == "replace"
    app.reload = bool(payload.get("upsert")) or app.replace or mode == "upsert"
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
    pub.publish(
        "start", f"► processing  {form_type}  {label}  ({acc_desc})", kind="step_start"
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
                success = _load_succeeded(entry, full_history=not app.latest)
                if success and _collects_revisions(app):
                    _collect_revised_values(app, cik, ticker or cik)
    except BaseException as exc:
        elapsed_s = perf_counter() - t0
        elapsed_str = (
            f"{elapsed_s:.1f}s"
            if elapsed_s < 60
            else f"{int(elapsed_s // 60)}m {elapsed_s % 60:.0f}s"
        )
        reason = (
            "worker stopped (SIGTERM)"
            if isinstance(exc, SystemExit)
            else "interrupted"
            if isinstance(exc, KeyboardInterrupt)
            else str(exc)[:120]
        )
        pub.publish("summary", f"✗ {reason}  {elapsed_str}", kind="summary")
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
        run_log.close()
        raise

    elapsed_s = perf_counter() - t0
    elapsed_str = (
        f"{elapsed_s:.1f}s"
        if elapsed_s < 60
        else f"{int(elapsed_s // 60)}m {elapsed_s % 60:.0f}s"
    )

    # Keep the filing behind every value the company has, for audit (D-156).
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
        run_log.write_raw(format_run_report_text(rep))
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

        period_label = (
            getattr(app, "_last_period_label", None)
            or f"FY {(getattr(app, '_last_report_date', None) or payload.get('period_of_report') or '')[:4] or '?'}"
        )
        summary = f"\u2713 {period_label} saved  ({form_type})  {elapsed_str}"
        pub.publish("summary", summary, kind="summary")
        logger.info(
            "✅ Saved filing %s for %s  elapsed=%s", acc_desc, label, elapsed_str
        )
    else:
        pub.publish("summary", f"✗ failed  {elapsed_str}", kind="summary")
        logger.warning("❌ Failed filing %s for %s", acc_desc, label)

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
        install_run_records,
    )

    check_agent_provider("filings")  # HAR-16: fail at startup, not per job
    install_run_records()  # OBS-1/OBS-2: llm_usage + agent_transcripts in Mongo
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
            record_run(
                payload,
                pipeline="filings",
                outcome="rejected",
                run_id=None,
                error=f"unsupported form_type {form_type!r}",
            )
            return

        attempts = int(payload.get("attempts") or 0)
        success = False
        _update_load_request_status(payload, "processing")
        # OBS-3: one run id for this attempt's usage, transcripts and run record
        run_id, started = uuid.uuid4().hex, datetime.now(timezone.utc)

        def finish(outcome: str, error: str | None = None) -> None:
            record_run(
                payload,
                pipeline="filings",
                outcome=outcome,
                run_id=run_id,
                started=started,
                error=error,
            )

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
            finish("completed", error="")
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
                finish("retrying")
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
                finish("dead_lettered")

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
