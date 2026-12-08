"""The reported runs of ``main``: earnings only, and XBRL filings (D-145)."""

import argparse
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from gotham.interface.composition import company_profile_kwargs
from gotham.interface.cli.progress_ui import (
    ProgressManager,
)
from gotham.domain.forms import (
    canonicalize_statement_type,
    normalize_quarter,
)
from gotham.interface.cli.scraper_base import logger
from gotham.interface.cli.scraper_app import SECDataScraperApp
from gotham.interface.cli.cli_earnings import (
    _dispatch_earnings_cli,
    _run_mode_label,
    _safe_get_report_db,
)


def run_earnings_only(
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    form_spec: Dict[str, Any],
    run_log: Any,
) -> None:
    """Pure 8-K/6-K runs, with the unified log and DB/console report."""
    import time as _time
    from datetime import timezone as _tz
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        print_run_report,
        save_run_report,
        snapshot_company_state,
    )

    try:
        _e_started = datetime.now(_tz.utc)
        _e_db = _safe_get_report_db() if not args.dry_run else None
        _e_q = normalize_quarter(args.fiscal_quarter) if args.fiscal_quarter else None
        _e_stmt = (
            canonicalize_statement_type(args.statement) if args.statement else None
        )
        _e_targets: list[tuple[str, str]] = []
        if _e_db is not None and args.companies:
            try:
                from gotham.infrastructure.sec.ticker_resolver import (
                    get_ticker_to_cik as _g2c,
                )

                _tmap = {k.upper(): v for k, v in _g2c().items()}
            except Exception:
                _tmap = {}
            for tok in args.companies:
                tok_s = str(tok).strip()
                if not tok_s:
                    continue
                if tok_s.isdigit():
                    _e_targets.append((tok_s.zfill(10), tok_s.zfill(10)))
                elif tok_s.upper() in _tmap:
                    _e_targets.append((_tmap[tok_s.upper()], tok_s.upper()))

        _snaps_before = {
            cik: snapshot_company_state(
                _e_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=_e_q,
                statement_type=_e_stmt,
            )
            for cik, _lbl in _e_targets
        }
        _t0 = _time.perf_counter()
        _dispatch_earnings_cli(
            args,
            raw_argv,
            earnings_forms=form_spec["earnings_forms"],
        )
        _elapsed = _time.perf_counter() - _t0
        if _e_db is not None and _e_targets and not args.dry_run:
            _e_finished = datetime.now(_tz.utc)
            from gotham.infrastructure.sec.submissions import SECAPIClient

            _e_sec = SECAPIClient(database=_e_db)
            for cik, lbl in _e_targets:
                store_value_filings_after_load(_e_db, _e_sec, cik, lbl)
                if not args.guidance_only:
                    try:
                        from gotham.application.company_profile.agent import (
                            refresh_company_profile,
                        )

                        refresh_company_profile(
                            cik,
                            db=_e_db,
                            mode="default",
                            **company_profile_kwargs(),
                        )
                    except Exception as _prof_exc:  # noqa: BLE001
                        logger.debug(
                            "Post-run company profile refresh skipped for %s: %s",
                            lbl,
                            _prof_exc,
                        )
                _snap_after = snapshot_company_state(
                    _e_db,
                    cik,
                    fiscal_year=args.fiscal_year,
                    quarter=_e_q,
                    statement_type=_e_stmt,
                )
                _stage = diff_stage(
                    _snaps_before[cik],
                    _snap_after,
                    stage_name="/".join(form_spec["earnings_forms"]),
                    stage_forms=form_spec["earnings_forms"],
                    duration_seconds=_elapsed,
                )
                _rep = build_run_report(
                    serial_number=run_log.serial_number,
                    ticker=lbl,
                    cik=cik,
                    forms_requested=str(args.form or ""),
                    mode=_run_mode_label(args),
                    log_file=str(run_log.path),
                    started_at_utc=_e_started,
                    finished_at_utc=_e_finished,
                    stages=[_stage],
                    target_fiscal_year=args.fiscal_year,
                    target_quarter=_e_q,
                    target_statement=_e_stmt,
                )
                save_run_report(_e_db, _rep)
                _rendered = print_run_report(_rep)
                run_log.write_raw(_rendered)
        return
    finally:
        run_log.close()


def collect_revised_after_load(
    args: argparse.Namespace, app: Any, cik: str, ticker: str
) -> None:
    """Collect revised values after a company load (D-150).

    A load goes newest year first, and comparative columns only update years
    already stored, so a fresh multi-year load records no revisions. This pass
    scans the same filings oldest first and writes only genuine revisions.
    Skipped where it cannot add anything: ``--no-revised``, ``--latest`` (the
    prior years are already stored), one fiscal year or quarter, ``--dry-run``
    and ``--guidance-only``.
    """
    if (
        args.no_revised
        or args.latest
        or args.fiscal_year
        or args.fiscal_quarter
        or args.dry_run
        or args.guidance_only
    ):
        return
    from gotham.application.normalization.revisions import backfill

    try:
        res = backfill.backfill_revised_values_for_company(app, cik, ticker=ticker)
    except Exception as exc:  # noqa: BLE001 - the load itself already succeeded
        logger.warning("Revised-value pass failed for %s: %s", ticker, exc)
        return
    count = res.get("revised_count", 0)
    if count:
        print(f"  ↻ {ticker}: {count} revised value(s) recorded")


def store_value_filings_after_load(
    db: Any, sec_client: Any, cik: str, label: str, *, dry_run: bool = False
) -> dict[str, Any]:
    """Store the filing behind every value the company has (D-156).

    Covers every write path at once (XBRL, comparatives, derived Q4,
    revisions, earnings, guidance), because it reads the accessions the
    stored values cite rather than the filings this run fetched.
    """
    if dry_run or db is None or sec_client is None:
        return {}
    from gotham.infrastructure.documents.value_filings import ensure_value_filings

    try:
        ticker = sec_client.get_ticker_from_cik(cik) or label
        res = ensure_value_filings(db, sec_client, cik, ticker)
    except Exception as exc:  # noqa: BLE001 - the load itself already succeeded
        logger.warning("Storing cited filings failed for %s: %s", label, exc)
        return {}
    if res.get("stored"):
        print(f"  ⤓ {label}: {res['stored']} cited filing(s) stored for audit")
    if res.get("missing"):
        print(
            f"  ⚠ {label}: {len(res['missing'])} cited filing(s) could not be "
            f"stored: {', '.join(res['missing'][:5])}"
        )
    return res


def run_xbrl(
    args: argparse.Namespace,
    app: SECDataScraperApp,
    companies: List[str],
    progress: ProgressManager,
    form_spec: Dict[str, Any],
    *,
    fiscal_quarter: Optional[str],
    target_statement: Optional[str],
    html_download_path: str,
    run_log: Any,
) -> None:
    """XBRL filings, with before/after snapshots for the run report."""
    # Process companies with before/after DB snapshots for run summary report
    import time as _time
    from datetime import timezone as _tz
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        print_run_report,
        save_run_report,
        snapshot_company_state,
    )

    _xbrl_started = datetime.now(_tz.utc)
    _report_db = _safe_get_report_db()
    _snaps_before = {
        cik: snapshot_company_state(
            _report_db,
            cik,
            fiscal_year=args.fiscal_year,
            quarter=fiscal_quarter,
            statement_type=target_statement,
        )
        for cik in companies
    }
    _t0 = _time.perf_counter()
    results = app.process_multiple_companies(companies, resume=True)
    _xbrl_elapsed = _time.perf_counter() - _t0
    _xbrl_finished = datetime.now(_tz.utc)

    # Save & print exact per-company run summary report
    _stage_name = "/".join(form_spec["xbrl_forms"])
    for cik in companies:
        entry = results.get(cik) if isinstance(results, dict) else None
        lbl = (
            (entry.get("ticker") if isinstance(entry, dict) else None)
            or progress.cik_labels.get(cik)
            or cik
        )
        _ok = (
            bool(entry.get("success", False)) and not entry.get("failed", 0)
            if isinstance(entry, dict)
            else bool(entry)
        )
        # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
        if _ok and _report_db is not None and not args.guidance_only:
            try:
                from gotham.application.company_profile.agent import (
                    refresh_company_profile,
                )

                refresh_company_profile(
                    cik,
                    db=_report_db,
                    mode="default",
                    **company_profile_kwargs(html_dir=html_download_path or None),
                )
            except Exception as _prof_exc:  # noqa: BLE001
                logger.debug(
                    "Post-run company profile refresh skipped for %s: %s",
                    lbl,
                    _prof_exc,
                )
        if _ok:
            collect_revised_after_load(args, app, cik, lbl)
        store_value_filings_after_load(
            getattr(app, "db", None),
            getattr(app, "sec_client", None),
            cik,
            lbl,
            dry_run=bool(args.dry_run),
        )
        _snap_after = snapshot_company_state(
            _report_db,
            cik,
            fiscal_year=args.fiscal_year,
            quarter=fiscal_quarter,
            statement_type=target_statement,
        )
        _stage = diff_stage(
            _snaps_before[cik],
            _snap_after,
            stage_name=_stage_name,
            stage_forms=form_spec["xbrl_forms"],
            duration_seconds=_xbrl_elapsed,
        )
        _rep = build_run_report(
            serial_number=run_log.serial_number,
            ticker=lbl,
            cik=cik,
            forms_requested=str(args.form or ""),
            mode=_run_mode_label(args),
            log_file=str(run_log.path),
            started_at_utc=_xbrl_started,
            finished_at_utc=_xbrl_finished,
            stages=[_stage],
            target_fiscal_year=args.fiscal_year,
            target_quarter=fiscal_quarter,
            target_statement=target_statement,
            status="success" if _ok else "partial_or_failed",
        )
        save_run_report(_report_db, _rep)
        _rendered = print_run_report(_rep, console=progress.console)
        run_log.write_raw(_rendered)

    # Cleanup
    if app is not None:
        app.cleanup()
