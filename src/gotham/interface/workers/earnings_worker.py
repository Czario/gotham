"""Redis consumer: process 8-K filings published by admin_backend.

Listens to the **dedicated** ``sec:filings:8k`` queue (set via
``REDIS_QUEUE_NAME`` env var, default ``sec:filings:8k``).
admin_backend publishes 8-K/6-K messages here and 10-K/10-Q/20-F messages to
``sec:filings:10kq`` consumed by gotham's ``worker-10kq``.  Each worker
only ever sees its own messages — no re-queue loops.

Pipeline mirrors ``uv run earnings --ticker X`` exactly:
  CLI    → ticker arg → EDGAR lookup → Exhibit 99.1 → pipeline
  Worker → Redis msg  → accession  → Exhibit 99.1 → pipeline
  Manual → Redis msg  → filing_url (PDF letter / press HTML) → pipeline
            (worker skips the EDGAR lookup when ``filing_url`` is present)

Progress events are published to the ``sec:worker:events`` Redis pub/sub
channel so admin_backend can stream them to the frontend in real time.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from gotham.infrastructure.storage.mongo.client import (
    create_mongo_client,
    get_database,
)
from redis import Redis

from gotham.harness.tools.sandbox import UnsafePathError, jailed_path
from gotham.interface.composition import company_profile_kwargs
from gotham.interface.workers.progress_text import elapsed_text
from gotham.interface.workers.base import (
    REQUEST_DELETED,
    add_queue_arguments,
    blocking_redis_client,
    consume,
    job_scope,
    record_run,
    requeue_delay_s,
    update_load_request_status,
)
from gotham.domain.forms import EARNINGS_RELEASE_FORMS
from gotham.harness.orchestration.failure_rules import job_is_retryable
from gotham.infrastructure.config.earnings import REDIS_URL, TARGET_STATEMENTS
from gotham.harness.tracing.hooks import (
    set_call_callback,
    set_detail_callback,
    set_node_callback,
)
from gotham.domain.forms import canonicalize_statement_type
from gotham.infrastructure.storage.redis.queue import ReliableQueue
from gotham.infrastructure.storage.redis.client import (
    serialize_message,
)
from gotham.interface.workers.earnings_progress import (
    EarningsProgressPublisher as WorkerProgressPublisher,
    WorkerHeartbeat,
    make_call_callback,
    make_node_callback,
)
from gotham.application.earnings.pipeline import build_graph
from gotham.infrastructure.observability.logging import configure_basic

configure_basic(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,  # override earnings.py which calls basicConfig(WARNING) on import
)
logger = logging.getLogger(__name__)

# Dedicated queue — admin_backend publishes earnings-filing messages here.
_DEFAULT_QUEUE = "sec:filings:8k"

# Source SEC forms this worker accepts: 8-K/8-K/A (US issuers) and 6-K/6-K/A
# (foreign private issuers such as ASML / TSM).  Any other form is skipped,
# never re-queued.
_SUPPORTED_FORMS: frozenset[str] = EARNINGS_RELEASE_FORMS

# Which failures skip the retry queue: harness/orchestration/failure_rules.py
# (job_is_retryable; text-based, KB-18).


# ── MongoDB helper ─────────────────────────────────────────────────────────────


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


#: The admin backend names uploads ``<randomUUID()>.pdf`` (SEC-3, D-71).
TEMP_FILING_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pdf",
    re.IGNORECASE,
)


def _temporary_filing_path(filing_id: Any) -> Path:
    """The uploaded PDF's path in ``IR_TEMP_FILINGS_DIR``.

    Raises ``UnsafePathError`` unless the id is ``<uuid>.pdf`` and the file
    (symlinks resolved) stays inside that directory (KB-8 fixed).
    """
    temp_dir = os.getenv("IR_TEMP_FILINGS_DIR", "/app/uploads/ir-filings")
    return jailed_path(temp_dir, filing_id, pattern=TEMP_FILING_ID)


def _cleanup_temporary_filing(payload: dict[str, Any]) -> None:
    """Delete an uploaded admin PDF directly from the shared worker mount."""
    filing_id = payload.get("temporary_filing_id")
    if not filing_id:
        return

    try:
        file_path = _temporary_filing_path(filing_id)
    except UnsafePathError as exc:
        logger.error("Refusing to delete temporary filing: %s", exc)
        return
    try:
        file_path.unlink(missing_ok=True)
        logger.info("Deleted temporary uploaded PDF %s", file_path)
    except Exception as exc:  # noqa: BLE001
        # The admin backend also has a six-hour expiry sweeper.
        logger.warning("Temporary PDF cleanup failed for %s: %s", filing_id, exc)


# ── Core processing — mirrors CLI's _build_initial_state + _run_company ───────


def _process_payload(
    graph,
    payload: dict[str, Any],
    default_statements: list[str] | None = None,
) -> bool:
    """Process one earnings filing message (8-K or 6-K) as the CLI does.

    Steps (identical to ``uv run earnings --ticker X``):
      1. Resolve company (cik, name) from normalize_data — same values the
         CLI derives from the SEC registry.
      2. Build the initial state via the SAME ``_build_initial_state`` the
         CLI uses (EDGAR → Exhibit 99.1 URL + accession + filing date).
      3. Run the SAME graph: period agent → check_period → concepts →
         extraction → save.  Period detection and every pipeline behavior
         are byte-for-byte the same code path as the CLI.

    ``graph`` is injected (built once in ``main``) so tests can substitute a
    recorder.
    """
    ticker = (payload.get("ticker") or "").upper()

    # Create publisher immediately so every exit path can report status.
    redis_url = os.getenv("REDIS_URL", REDIS_URL)
    pub = WorkerProgressPublisher(redis_url, ticker, payload.get("load_request_id"))

    # ── 1. Validate message ───────────────────────────────────────────────
    if not ticker:
        pub.publish(
            "skip", "Skipped: the job has no ticker, so the filing cannot be found"
        )
        pub.close()
        _cleanup_temporary_filing(payload)
        logger.warning("8-K message missing ticker — skipping")
        return True

    # ── 2. Resolve CIK + company name from DB (mirrors CLI path) ────────
    from gotham.infrastructure.storage.mongo.earnings_values import (
        get_company_by_ticker,
    )

    company = get_company_by_ticker(ticker)
    if company is None:
        pub.publish("skip", f"Skipped: no company data is stored for {ticker}")
        pub.close()
        _cleanup_temporary_filing(payload)
        logger.warning("8-K message for %s — company not in DB, skipping", ticker)
        return True

    cik = company["cik"]
    company_name = company.get("name", ticker)

    # ── 3. Build state via shared function (identical to CLI path) ──────────
    # Uploaded IR PDFs are mounted into worker-8k and read directly from
    # disk. They do not use requests, curl, or Playwright.
    temporary_filing_id = payload.get("temporary_filing_id")
    local_filing_path = None
    if temporary_filing_id:
        try:
            local_filing_path = str(_temporary_filing_path(temporary_filing_id))
        except UnsafePathError as exc:
            # Never read a file outside the upload directory (KB-8). A bad id
            # cannot become valid, so the job is not retried.
            payload["last_error"] = f"invalid temporary_filing_id: {exc}"
            pub.publish("skip", "The uploaded file reference is not valid", kind="skip")
            pub.close(summary="✗ Failed: the uploaded file could not be found")
            logger.error("8-K job for %s: %s", ticker, payload["last_error"])
            return False

    # Parse target statements from payload or default fallback
    raw_statements = (
        payload.get("statement")
        or payload.get("statements")
        or payload.get("target_statements")
    )
    target_statements: list[str] | None = None
    if raw_statements:
        if isinstance(raw_statements, str):
            raw_list = [
                s.strip().lower() for s in raw_statements.split(",") if s.strip()
            ]
        elif isinstance(raw_statements, list):
            raw_list = [
                str(s).strip().lower() for s in raw_statements if str(s).strip()
            ]
        else:
            raw_list = []
        if raw_list:
            target_statements = raw_list
    if target_statements is None:
        target_statements = default_statements or TARGET_STATEMENTS
    # Same canonical names as the CLI and XBRL worker (income / balancesheet /
    # cashflow); "in" is an extra alias this queue has always accepted.
    target_statements = [
        canonicalize_statement_type("income" if s == "in" else s)
        for s in target_statements
    ]

    # A manual trigger may carry a direct filing_url (press-release HTML or
    # shareholder-letter PDF from the admin panel). When present, the EDGAR
    # lookup is skipped inside _build_8k_state and the URL is used directly.
    # When absent, the behavior is the classic CLI auto-fetch.  The reporting
    # period is determined only by the period agent after fetching the filing.
    from gotham.interface.cli.earnings import _build_initial_state

    # Source form provenance: the publisher states it in the payload (the
    # dedicated queues are per-form in production).  It only selects which form
    # to auto-discover and is stored with the values — the period agent still
    # decides the reporting period from the document.
    # The publisher must state the source form; there is no default.  The
    # queue loop already rejected messages without a supported form.
    source_form_type = (
        str(payload.get("filing_type") or payload.get("form_type") or "")
        .strip()
        .upper()
    )

    # Optional target fiscal_year / quarter from manual trigger
    raw_fy = payload.get("fiscal_year")
    target_fy = (
        int(raw_fy) if raw_fy is not None and str(raw_fy).strip().isdigit() else None
    )
    raw_q = payload.get("quarter")
    target_q: int | None = None
    if raw_q is not None and str(raw_q).strip():
        q_s = str(raw_q).strip().upper().lstrip("Q")
        if q_s.isdigit() and int(q_s) in (1, 2, 3, 4):
            target_q = int(q_s)

    accession = payload.get("accession_number") or None
    manual_filing_url = payload.get("filing_url") if not temporary_filing_id else None
    # When fiscal_year (and optional quarter) is specified without a pinned URL
    # or accession, resolve the matching 8-K/6-K accession from the EDGAR manifest.
    if (
        target_fy is not None
        and not accession
        and not manual_filing_url
        and not local_filing_path
    ):
        try:
            from gotham.infrastructure.sec.edgar import build_earnings_manifest

            base_form = source_form_type.replace("/A", "") or "8-K"
            cands = build_earnings_manifest(
                cik,
                forms=(base_form,),
                fiscal_year=target_fy,
                fiscal_quarter=target_q,
                limit=1,
            )
            if cands and cands[0].get("accession"):
                accession = str(cands[0]["accession"])
                pub.publish(
                    "progress",
                    f"Found the {base_form} for FY{target_fy}"
                    + (f" Q{target_q}" if target_q else "")
                    + f": {accession}",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Manifest resolution failed for %s FY%s Q%s: %s",
                ticker,
                target_fy,
                target_q,
                exc,
            )

    state = _build_initial_state(
        {
            "ticker": ticker,
            "company_name": company_name,
            "cik": cik,
        },
        filing_url=manual_filing_url,
        local_filing_path=local_filing_path,
        accession=accession,
        source_form_type=source_form_type,
        # Optional per-job override: process reported quarterly periods only.
        quarterly_only=bool(payload.get("quarterly_only")),
        target_statements=target_statements,
    )
    if target_fy is not None:
        state["target_fiscal_year"] = target_fy
    if target_q is not None:
        state["target_fiscal_quarter"] = target_q
    job_mode = str(payload.get("mode") or "default").strip().lower()
    job_replace = bool(payload.get("replace")) or job_mode == "replace"
    job_upsert = bool(payload.get("upsert")) or job_mode == "upsert"
    state["replace"] = job_replace
    state["reload"] = job_upsert or job_replace

    # The reporting period is decided by the period agent INSIDE the graph —
    # the pre-graph state carries only URL/accession.
    # _build_8k_state already set status — honour skip/failed.
    if state.get("status") in ("skipped", "failed"):
        reason = state.get("error") or state.get("status")
        pub.publish("skip", f"Skipped: {reason}")
        pub.close()
        _cleanup_temporary_filing(payload)
        return True

    # Visible source differentiator: manual triggers carry a direct filing URL
    # (press-release HTML or PDF shareholder letter) and skipped the EDGAR
    # lookup inside _build_8k_state.  Publish an explicit event line so the
    # admin panel's live log shows WHY the URL differs from the EDGAR path.
    # The first line of every run; the panel restarts the job's log on it
    # when the job runs again (worker restart or retry).
    pub.publish(
        "start",
        f"Loading the {source_form_type or '8-K'} filing for {company_name}",
        kind="step_start",
    )
    manual_url = payload.get("filing_url")
    if temporary_filing_id:
        pub.publish(
            "progress",
            "Source: reading the uploaded investor-relations PDF",
        )
    elif manual_url:
        pub.publish(
            "progress",
            "Source: extracting from the filing URL provided (EDGAR lookup skipped)",
        )

    logger.info(
        "Processing %s for %s  url=%s",
        state.get("source_form_type") or source_form_type,
        ticker,
        state.get("discovered_file_url"),
    )

    # ── Set up progress callbacks using the shared worker_progress module ────────
    # make_node_callback fires on both start (▶ stage) and end (step summary),
    # mirroring the CLI's rich progress output exactly.
    # make_call_callback forwards every LLM/DB/HTTP call event so the UI shows
    # the same intermediate lines the CLI prints.
    llm_call_count: list[int] = [0]
    set_node_callback(make_node_callback(pub, ticker))
    set_call_callback(make_call_callback(pub, ticker, llm_call_count))
    set_detail_callback(None)  # spinner text — not needed in worker

    from datetime import datetime, timezone
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        save_run_report,
        snapshot_company_state,
    )

    started_utc = datetime.now(timezone.utc)
    try:
        report_db = get_database()
    except Exception:
        report_db = None
    snap_before = snapshot_company_state(report_db, cik)

    t0 = perf_counter()
    try:
        with WorkerHeartbeat(pub, ticker, interval_s=60):
            final = graph.invoke(state)
    except BaseException as exc:
        # Catches Exception (LLM errors etc.), KeyboardInterrupt, and SystemExit
        # (SIGTERM converted below) — publishes a visible failure line to the UI
        # so the user sees why the log stopped rather than an empty spinner.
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
        # The summary lands in the run log file's final line (LLM calls +
        # elapsed) and is published to the UI before the publisher closes.
        pub.close(summary=f"✗ {reason}  {elapsed_str}")
        raise
    finally:
        set_node_callback(None)
        set_call_callback(None)
        # NOTE: pub.close() is intentionally NOT here — the terminal paths
        # below close it WITH their summary line so the log file's last line
        # carries the run's outcome, LLM-call count, and elapsed time.
        # Keep temporary uploads available when the job is re-queued.  The
        # caller owns cleanup after terminal success/dead-letter handling.

    elapsed_s = perf_counter() - t0
    elapsed_str = elapsed_text(elapsed_s)
    status = final.get("status", "")
    n_llm = llm_call_count[0]
    llm_tag = f" ({n_llm} AI call{'' if n_llm == 1 else 's'})" if n_llm else ""

    # Period comes from the graph's canonical period-agent record.  Derive all
    # external status metadata from that record; never read a duplicate date
    # or period field from state.
    from gotham.domain.earnings.period import (
        format_period_label,
        require_detected_period,
    )

    try:
        detected_period = require_detected_period(final)
    except Exception:
        detected_period = None
    if final.get("_pending_replace"):
        label = final.get("_replace_period_label", "?")
        if status == "saved":
            # The deferred replace already ran atomically inside
            # mongodb_save → upsert_concept_values (write-first + stale
            # sweep) — report it in the past tense so it doesn't read like a
            # second save/extraction is still pending.
            pub.publish(
                "progress",
                f"Replaced the stored data for {label}",
            )
        else:
            pub.publish(
                "progress",
                f"{label} was not saved: the stored data was kept",
            )

    if status == "saved":
        n = len(final.get("concept_metrics") or {})
        period_out = (
            detected_period.period_end.isoformat()
            if detected_period is not None
            else ""
        )
        period_name = (
            format_period_label(detected_period)
            if detected_period is not None
            else "the latest period"
        )
        summary = (
            f"✓ Saved {ticker} {period_name}: {n} line item{'' if n == 1 else 's'} "
            f"in {elapsed_str}{llm_tag}"
        )
        log_path_str = str(getattr(getattr(pub, "_log_file", None), "path", "") or "")
        # Close the publisher now — the summary is the log file's final line.
        pub.close(summary=summary)
        # Persist structured run summary into normalize_data.gotham_run_reports
        try:
            _fy = detected_period.fiscal_year if detected_period else None
            _fq = (
                f"Q{detected_period.quarter}"
                if (detected_period and detected_period.quarter)
                else None
            )
            snap_after = snapshot_company_state(report_db, cik)
            stage = diff_stage(
                snap_before,
                snap_after,
                stage_name=source_form_type or "8-K",
                stage_forms=[source_form_type or "8-K"],
                duration_seconds=elapsed_s,
            )
            serial_tag = (
                Path(log_path_str).name.split("-")[0] if log_path_str else "0000"
            )
            rep = build_run_report(
                serial_number=serial_tag,
                ticker=ticker,
                cik=cik,
                forms_requested=source_form_type or "8-K",
                mode="replace" if payload.get("replace") else "upsert",
                log_file=log_path_str,
                started_at_utc=started_utc,
                finished_at_utc=datetime.now(timezone.utc),
                stages=[stage],
                target_fiscal_year=_fy,
                target_quarter=_fq,
                status="success",
            )
            save_run_report(report_db, rep)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to record gotham_run_reports for %s: %s", ticker, exc
            )
        # Best-effort continuous company_profiles sync after 8-K / 6-K saves
        try:
            from gotham.application.company_profile.agent import refresh_company_profile

            refresh_company_profile(
                cik, db=report_db, mode="default", **company_profile_kwargs()
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Post-save company profile refresh skipped for %s: %s", ticker, exc
            )
        # Keep the filing behind every value the company has, for audit (D-156).
        try:
            from gotham.infrastructure.documents.value_filings import (
                ensure_value_filings,
            )
            from gotham.infrastructure.sec.submissions import SECAPIClient

            ensure_value_filings(
                report_db, SECAPIClient(database=report_db), cik, ticker
            )
        except Exception as exc:  # noqa: BLE001 - the filing is already saved
            logger.warning("Storing cited filings failed for %s: %s", ticker, exc)
        # Use the exact canonical period context produced by the period agent.
        # Do not re-query the latest database row: another job could win that
        # race and relabel this filing with a different period.
        _period_label: str | None = None
        if detected_period is not None:
            from gotham.domain.earnings.period import format_period_label

            _period_label = format_period_label(detected_period)
        # Store in payload so main() passes it to _update_load_request_status.
        if _period_label:
            payload["_sec_period_label"] = _period_label
        logger.info(
            "8-K saved for %s — period=%s  concepts=%d  llm_calls=%d  elapsed=%s",
            ticker,
            period_out,
            n,
            llm_call_count[0],
            elapsed_str,
        )
        return True

    if status == "skipped":
        logger.info("8-K skipped for %s — %s", ticker, status)
        pub.close(summary=f"Skipped: {final.get('error') or status}")
        return True

    payload["last_error"] = str(
        final.get("error") or f"pipeline ended with status={status}"
    )
    logger.warning(
        "8-K pipeline ended with status=%s  error=%s  for %s",
        status,
        final.get("error"),
        ticker,
    )
    pub.close(
        summary=(
            f"✗ Failed after {elapsed_str}: "
            f"{str(final.get('error') or f'the pipeline ended with status {status}')[:160]}"
        )
    )
    return False


# ── CLI argument parsing ───────────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="earnings-8k-worker",
        description="Consume 8-K filing jobs from Redis and run the earnings extraction pipeline.",
    )
    add_queue_arguments(
        parser,
        redis_url_default=REDIS_URL,
        default_queue=_DEFAULT_QUEUE,
        default_dead_letter_queue="sec:filings:dlq:8k",
        max_attempts_default=int(os.getenv("REDIS_MAX_ATTEMPTS", "3")),
        max_attempts_help="Retry limit before moving a job to the dead-letter queue.",
    )
    parser.add_argument(
        "-s",
        "--statements",
        default=None,
        help="Default comma-separated financial statements to extract if not specified in the job payload.",
    )
    return parser.parse_args(argv)


# ── Main loop ──────────────────────────────────────────────────────────────────


def _make_client(redis_url: str, poll_timeout: int) -> Redis:
    """Create a Redis client suitable for blocking pops.

    socket_timeout must be None (no socket-level deadline) so the blocking
    BLMOVE command can wait the full poll_timeout seconds without the socket
    layer raising TimeoutError.  socket_connect_timeout is kept short so a
    bad URL fails fast at startup.
    """
    return blocking_redis_client(redis_url)


def main(argv: list[str] | None = None) -> None:
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    args = _parse_args(argv)
    queue_name: str = args.queue_name
    dead_letter_queue: str = args.dead_letter_queue
    redis_url: str = args.redis_url

    default_statements: list[str] | None = (
        [s.strip().lower() for s in args.statements.split(",") if s.strip()]
        if args.statements
        else None
    )

    # Convert SIGTERM (docker stop / docker-compose down) into SystemExit so it
    # propagates through finally blocks and the except BaseException handler in
    # _process_payload — this lets us publish a failure event and mark the DB
    # record as failed before the process exits.
    def _sigterm(_signum, _frame):  # noqa: ANN001
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _sigterm)

    client = _make_client(redis_url, args.poll_timeout)
    graph = build_graph()
    logging.getLogger("shared.sec_html_sign").setLevel(logging.INFO)
    logging.getLogger("earnings_agents.integrations.playwright").setLevel(logging.INFO)
    from gotham.infrastructure.verification.sec_html_gate import (
        log_chromium_sandbox_status,
    )

    log_chromium_sandbox_status("worker-8k", keep_warm=False)
    from gotham.interface.composition import (
        check_agent_provider,
        install_company_lock,
        install_tracing,
        install_run_records,
    )

    check_agent_provider("earnings")  # HAR-16: fail at startup, not per job
    install_run_records()  # OBS-1/OBS-2: llm_usage + agent_transcripts in Mongo
    install_company_lock()  # CONC-1a: one company's writes at a time, across workers
    install_tracing("earnings-worker")  # OBS-5: OTEL_TRACING=1 writes spans
    logger.info(
        "Gotham earnings worker (8-K, 8-K/A, 6-K, 6-K/A, IR PDFs) listening on Redis queue '%s'",
        queue_name,
    )

    def _dead_lettered(payload: dict[str, Any]) -> None:
        _update_load_request_status(payload, "failed")
        _cleanup_temporary_filing(payload)

    jobs = ReliableQueue(
        client,
        queue_name,
        dead_letter_queue,
        max_attempts=args.max_attempts,
        on_dead_letter=_dead_lettered,
    )

    def _handle(raw_message: Any, payload: dict[str, Any]) -> None:
        form_type = (
            payload.get("filing_type") or payload.get("form_type") or ""
        ).upper()

        # The source form is mandatory — a payload without one is rejected
        # rather than silently defaulting to 8-K.
        if form_type not in _SUPPORTED_FORMS:
            # Only earnings forms are processed here (8-K US issuers, 6-K
            # foreign private issuers).  Log and skip anything unexpected
            # without re-queuing.
            logger.warning(
                "Unexpected form_type %r on earnings queue — skipping", form_type
            )
            jobs.ack(raw_message)
            record_run(
                payload,
                pipeline="earnings",
                outcome="rejected",
                run_id=None,
                error=f"unsupported form_type {form_type!r}",
            )
            return

        # ── Process the filing ────────────────────────────────────────────────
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
            record_run(
                payload,
                pipeline="earnings",
                outcome="rejected",
                run_id=None,
                error=REQUEST_DELETED,
            )
            return
        # OBS-3: one run id for this attempt's usage, transcripts and run record
        run_id, started = uuid.uuid4().hex, datetime.now(timezone.utc)

        def finish(outcome: str, error: str | None = None) -> None:
            record_run(
                payload,
                pipeline="earnings",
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
                    "pipeline": "earnings",
                },
            ):
                success = _process_payload(
                    graph, payload, default_statements=default_statements
                )
        except (KeyboardInterrupt, SystemExit):
            # Worker is shutting down (Ctrl-C or docker stop) mid-job.
            # _process_payload already published the ✗ summary event; requeue
            # the job so the next worker runs it again.
            jobs.release(raw_message)
            logger.info(
                "Worker shutdown mid-job — requeued %s",
                payload.get("ticker"),
            )
            raise  # let the process exit normally
        except Exception as exc:  # noqa: BLE001
            payload["last_error"] = f"{type(exc).__name__}: {exc}"
            logger.exception(
                "Unhandled error processing 8-K job for %s — %s",
                payload.get("ticker"),
                payload["last_error"],
            )

        if success:
            # Write sec_period_of_report so the pipeline table shows the
            # period.  _sec_period_label (e.g. "FY2026 Q1" / "FY2026 Annual")
            # is set by _process_payload after reading the agent-selected
            # collection.
            # Do not fall back to EDGAR/report dates here; a completed job
            # without the agent label must remain unlabeled, not misclassified.
            _period = payload.pop("_sec_period_label", None) or ""
            _update_load_request_status(payload, "completed", period_of_report=_period)
            jobs.ack(raw_message)
            _cleanup_temporary_filing(payload)
            finish("completed", error="")
        else:
            # _process_payload already set payload["last_error"] from the
            # graph's final state. Copy it into the retry payload before
            # classifying retryability (there is no `final` in this scope —
            # _process_payload returns a bool, not the graph state).
            payload["last_error"] = str(payload.get("last_error") or "")
            # Billing/authentication/configuration failures are deterministic:
            # re-queuing the same PDF only repeats the provider error and can
            # exhaust retries while the temporary upload is already gone.
            # Leave the payload in the DLQ immediately for operator action.
            non_retryable = not job_is_retryable(payload["last_error"])
            payload["attempts"] = attempts + 1
            payload["failed_at"] = time.time()
            if non_retryable:
                logger.error(
                    "8-K job has non-retryable provider failure; moving directly "
                    "to dead-letter queue for %s: %s",
                    payload.get("ticker"),
                    payload.get("last_error"),
                )
                _update_load_request_status(payload, "failed")
                _cleanup_temporary_filing(payload)
                jobs.move_to(raw_message, dead_letter_queue, serialize_message(payload))
                finish("dead_lettered")
            elif payload["attempts"] < args.max_attempts:
                logger.warning(
                    "8-K job failed; retrying attempt %d/%d for %s",
                    payload["attempts"],
                    args.max_attempts,
                    payload.get("ticker"),
                )
                time.sleep(requeue_delay_s(args.retry_delay, payload["attempts"]))
                jobs.move_to(raw_message, queue_name, serialize_message(payload))
                finish("retrying")
            else:
                logger.error(
                    "8-K job exhausted %d retries; moving to dead-letter queue '%s' for %s",
                    args.max_attempts,
                    dead_letter_queue,
                    payload.get("ticker"),
                )
                _update_load_request_status(payload, "failed")
                _cleanup_temporary_filing(payload)
                jobs.move_to(raw_message, dead_letter_queue, serialize_message(payload))
                finish("dead_lettered")

    try:
        consume(
            jobs,
            poll_timeout=args.poll_timeout,
            once=args.once,
            reconnect=lambda: _make_client(redis_url, args.poll_timeout),
            decode=json.loads,
            decode_errors=(json.JSONDecodeError,),
            handle=_handle,
            log=logger,
        )
    finally:
        jobs.close()


if __name__ == "__main__":
    main()
