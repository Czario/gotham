"""Combined XBRL + earnings forms, e.g. ``--form 8k-10k-10q`` (D-145)."""

import argparse
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from gotham.interface.composition import company_profile_kwargs
from gotham.infrastructure.sec.submissions import SECAPIClient
from gotham.interface.cli.progress_ui import (
    ProgressManager,
)
from gotham.interface.cli.scraper_base import logger
from gotham.interface.cli.cli_app import build_scraper_app
from gotham.interface.cli.cli_runs import (
    collect_revised_after_load,
    store_value_filings_after_load,
)
from gotham.interface.cli.cli_earnings import (
    _dispatch_earnings_cli,
    _run_mode_label,
    _safe_get_report_db,
)


def load_xbrl_forms(
    args: argparse.Namespace,
    cik: str,
    label: str,
    xbrl_forms: List[str],
    **build_kwargs: Any,
) -> None:
    """Load one company's XBRL forms, then collect its revised values (D-153)."""
    app = build_scraper_app(args, latest=False, target_forms=xbrl_forms, **build_kwargs)
    if not app.setup_database():
        return
    res = app.process_multiple_companies([cik], resume=True)
    entry = res.get(cik) if isinstance(res, dict) else None
    ok = (
        bool(entry.get("success", False)) and not entry.get("failed", 0)
        if isinstance(entry, dict)
        else bool(entry)
    )
    if ok:
        collect_revised_after_load(args, app, cik, label)
    store_value_filings_after_load(
        getattr(app, "db", None),
        getattr(app, "sec_client", None),
        cik,
        label,
        dry_run=bool(args.dry_run),
    )
    app.cleanup()


def _run_mixed_forms_cli(
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    form_spec: Dict[str, Any],
    companies: List[str],
    *,
    fiscal_quarter: Optional[str],
    target_statement: Optional[str],
    html_download_path: str,
    progress: "ProgressManager",
    run_log: Any = None,
) -> None:
    """Process combined XBRL + earnings forms (e.g. ``--form 8k-10k-10q``, ``--form 20f-6k``)."""
    import time as _time
    from datetime import timezone as _tz
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        print_run_report,
        save_run_report,
        snapshot_company_state,
    )

    sec_client = SECAPIClient()
    report_db = _safe_get_report_db() if not getattr(args, "dry_run", False) else None

    for cik in companies:
        label = (
            progress.cik_labels.get(cik) or sec_client.get_ticker_from_cik(cik) or cik
        )
        xbrl_forms = list(form_spec["xbrl_forms"])
        earnings_forms = list(form_spec["earnings_forms"])
        company_started_utc = datetime.now(_tz.utc)
        stages: list[dict[str, Any]] = []

        # With --latest, pick the SINGLE newest filing across all selected forms
        if args.latest:
            company_data, filings_list = sec_client.get_company_submissions(
                cik, start_year=args.year, end_year=args.end_year
            )
            if not company_data:
                print(f"❌ Failed to fetch SEC submissions for {label} ({cik})")
                continue
            allowed = set(xbrl_forms) | set(earnings_forms)
            candidates = [f for f in filings_list if f.get("form") in allowed]
            candidates.sort(key=lambda f: f.get("filingDate", ""), reverse=True)
            if not candidates:
                print(
                    f"⚠️  No matching filings found for {label} ({', '.join(sorted(allowed))})"
                )
                continue
            newest = candidates[0]
            newest_form = str(newest.get("form") or "")
            snap_before = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            t0 = _time.perf_counter()
            if newest_form in earnings_forms:
                _dispatch_earnings_cli(
                    args,
                    raw_argv,
                    earnings_forms=[newest_form],
                    override_tokens=[cik],
                    force_latest_single=True,
                )
            else:
                app = build_scraper_app(
                    args,
                    fiscal_quarter=fiscal_quarter,
                    target_statement=target_statement,
                    html_download_path=html_download_path,
                    progress=progress,
                    latest=True,
                    target_forms=[newest_form],
                )
                if app.setup_database():
                    app.process_multiple_companies([cik], resume=True)
                    app.cleanup()
            snap_after = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            stages.append(
                diff_stage(
                    snap_before,
                    snap_after,
                    stage_name=newest_form,
                    stage_forms=[newest_form],
                    duration_seconds=_time.perf_counter() - t0,
                )
            )
            # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
            if (
                report_db is not None
                and not args.guidance_only
                and not getattr(args, "dry_run", False)
            ):
                try:
                    from gotham.application.company_profile.agent import (
                        refresh_company_profile,
                    )

                    refresh_company_profile(
                        cik,
                        db=report_db,
                        mode="default",
                        **company_profile_kwargs(html_dir=html_download_path or None),
                    )
                except Exception as _prof_exc:  # noqa: BLE001
                    logger.debug(
                        "Post-run company profile refresh skipped for %s: %s",
                        label,
                        _prof_exc,
                    )

            report = build_run_report(
                serial_number=getattr(run_log, "serial_number", "0000"),
                ticker=label,
                cik=cik,
                forms_requested=str(args.form or ""),
                mode=_run_mode_label(args),
                log_file=str(getattr(run_log, "path", "")),
                started_at_utc=company_started_utc,
                finished_at_utc=datetime.now(_tz.utc),
                stages=stages,
                target_fiscal_year=args.fiscal_year,
                target_quarter=fiscal_quarter,
                target_statement=target_statement,
            )
            save_run_report(report_db, report)
            rendered = print_run_report(report, console=progress.console)
            if run_log is not None:
                run_log.write_raw(rendered)
            continue

        # Determine execution order for combined XBRL + earnings runs:
        # - Foreign (20-F + 6-K): run annual 20-F FIRST, then 6-K SECOND.
        # - US (8-K + 10-K/10-Q): run 8-K FIRST, then 10-K/10-Q SECOND so official
        #   XBRL updates matching concepts in place while retaining any extra
        #   statement/guidance values that were only reported in the 8-K.
        is_foreign_combo = bool(set(xbrl_forms) & {"20-F", "20-F/A"})

        def _run_xbrl_pass() -> None:
            if not xbrl_forms:
                return
            load_xbrl_forms(
                args,
                cik,
                label,
                xbrl_forms,
                fiscal_quarter=fiscal_quarter,
                target_statement=target_statement,
                html_download_path=html_download_path,
                progress=progress,
            )

        def _run_earnings_pass() -> None:
            if not earnings_forms:
                return
            _dispatch_earnings_cli(
                args,
                raw_argv,
                earnings_forms=earnings_forms,
                override_tokens=[cik],
                force_latest_single=False,
            )

        snap_cur = snapshot_company_state(
            report_db,
            cik,
            fiscal_year=args.fiscal_year,
            quarter=fiscal_quarter,
            statement_type=target_statement,
        )
        ordered_passes = (
            [
                ("20-F", xbrl_forms, _run_xbrl_pass),
                ("/".join(earnings_forms), earnings_forms, _run_earnings_pass),
            ]
            if is_foreign_combo
            else [
                ("/".join(earnings_forms), earnings_forms, _run_earnings_pass),
                ("/".join(xbrl_forms), xbrl_forms, _run_xbrl_pass),
            ]
        )
        for stage_name, stage_forms, fn in ordered_passes:
            t0 = _time.perf_counter()
            fn()
            snap_next = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            stages.append(
                diff_stage(
                    snap_cur,
                    snap_next,
                    stage_name=stage_name,
                    stage_forms=stage_forms,
                    duration_seconds=_time.perf_counter() - t0,
                )
            )
            snap_cur = snap_next

        # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
        if (
            report_db is not None
            and not args.guidance_only
            and not getattr(args, "dry_run", False)
        ):
            try:
                from gotham.application.company_profile.agent import (
                    refresh_company_profile,
                )

                refresh_company_profile(
                    cik,
                    db=report_db,
                    mode="default",
                    **company_profile_kwargs(html_dir=html_download_path or None),
                )
            except Exception as _prof_exc:  # noqa: BLE001
                logger.debug(
                    "Post-run company profile refresh skipped for %s: %s",
                    label,
                    _prof_exc,
                )

        report = build_run_report(
            serial_number=getattr(run_log, "serial_number", "0000"),
            ticker=label,
            cik=cik,
            forms_requested=str(args.form or ""),
            mode=_run_mode_label(args),
            log_file=str(getattr(run_log, "path", "")),
            started_at_utc=company_started_utc,
            finished_at_utc=datetime.now(_tz.utc),
            stages=stages,
            target_fiscal_year=args.fiscal_year,
            target_quarter=fiscal_quarter,
            target_statement=target_statement,
        )
        save_run_report(report_db, report)
        rendered = print_run_report(report, console=progress.console)
        if run_log is not None:
            run_log.write_raw(rendered)
