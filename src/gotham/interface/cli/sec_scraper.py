#!/usr/bin/env python3

"""Entry points ``main`` and ``load-statement``.

``SECDataScraperApp`` is in ``scraper_app.py`` and its ``scraper_*`` mixins; the
steps of ``main`` are in the ``cli_*`` modules (D-145).
"""

import sys
from pathlib import Path
from typing import Optional, Sequence
from dotenv import load_dotenv

# Ensure the project root is on sys.path when running as an installed entry point
_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Load environment variables from .env file
load_dotenv()

# Setup logging first
from gotham.infrastructure.observability.logging import LoggerConfig

# Initialize loggers - only main logger, no separate error/performance logs
# Change module-level logger to WARNING/no-console — main() reconfigures per --verbose/--debug
LoggerConfig.setup_logging(
    level="WARNING", log_dir="logs", detailed=False, console_output=False
)

from gotham.interface.cli.cli_args import (
    build_main_parser,
    check_input_options,
    check_period_options,
    create_load_statement_parser,
    require_form_spec,
)
from gotham.interface.cli.cli_app import build_scraper_app
from gotham.interface.cli.cli_companies import print_run_plan, resolve_companies
from gotham.interface.cli.cli_download import (  # noqa: F401
    should_process_filing_for_download_period,
)
from gotham.interface.cli.cli_mixed import _run_mixed_forms_cli
from gotham.interface.cli.cli_modes import (
    run_download_only,
    run_cal_q4,
    run_fill_aliases,
    run_fill_revised,
    run_fix_hierarchy,
    run_profile_only,
    run_single_url,
)
from gotham.interface.cli.cli_runs import run_earnings_only, run_xbrl
from gotham.interface.cli.cli_setup import (
    configure_logging,
    open_run_log,
    resolve_html_download_path,
    start_progress,
    start_run_recording,
)
from gotham.interface.cli.progress_ui import ProgressManager  # noqa: F401
from gotham.interface.cli.scraper_app import SECDataScraperApp  # noqa: F401
from gotham.domain.forms import (  # noqa: F401
    canonicalize_statement_type,
    normalize_quarter,
    parse_form_selection,
    parse_sec_filing_url,
)


def main(argv: Optional[Sequence[str]] = None):
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = build_main_parser().parse_args(raw_argv)
    check_input_options(args)

    form_spec = require_form_spec(args)

    # --verbose implies debug-level console; --debug is the highest detail
    is_verbose = args.verbose or args.debug
    configure_logging(args)
    run_log = open_run_log(args)

    # Dispatch pure earnings runs (--form 8-K / --form 6-K)
    if form_spec["earnings_forms"] and not form_spec["xbrl_forms"]:
        run_earnings_only(args, raw_argv, form_spec, run_log)
        return

    progress = start_progress(args, is_verbose)
    fiscal_quarter, target_statement = check_period_options(args)
    html_download_path = resolve_html_download_path(args, progress, is_verbose)
    recorder = start_run_recording(args, raw_argv, run_log, progress)
    run_status = "completed"
    exit_code = 0

    try:
        _run_filings(
            args,
            raw_argv,
            form_spec,
            fiscal_quarter=fiscal_quarter,
            target_statement=target_statement,
            html_download_path=html_download_path,
            progress=progress,
            run_log=run_log,
            is_verbose=is_verbose,
        )
    except KeyboardInterrupt:
        try:
            progress.close_all()
        except Exception:
            pass
        print("\nProcess interrupted by user")
        run_status, exit_code = "interrupted", 1
        if recorder is not None:
            recorder.add_text("Process interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        import traceback

        traceback.print_exc()
        run_status, exit_code = "failed", 1
        if recorder is not None:
            recorder.add_text(f"Error: {e}")
        sys.exit(1)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            run_status, exit_code = "failed", 1
        raise
    finally:
        if recorder is not None:
            recorder.finish(run_status, exit_code)
        try:
            run_log.close()
        except Exception:
            pass


def _run_filings(
    args,
    raw_argv,
    form_spec,
    *,
    fiscal_quarter,
    target_statement,
    html_download_path,
    progress,
    run_log,
    is_verbose,
) -> None:
    """Pick the mode of a run that processes filings."""
    options = dict(
        fiscal_quarter=fiscal_quarter,
        target_statement=target_statement,
        html_download_path=html_download_path,
        progress=progress,
    )
    # Handle --url option for single filing processing
    if args.url:
        run_single_url(args, **options)

    companies = resolve_companies(args, progress, is_verbose)
    print_run_plan(args, companies, progress, html_download_path)

    if args.only_download_files:
        run_download_only(args, companies, progress)

    # --profile-only: create/update company_profiles directly
    if args.profile_only:
        run_profile_only(args, companies, progress, html_download_path)
        return

    if getattr(args, "cal_q4", False):
        run_cal_q4(args, companies, progress, target_statement=target_statement)
        return

    # Mixed XBRL + earnings forms (--form 8k-10k-10q, --form 20f-6k)
    fill_revised = getattr(args, "fill_revised", False)
    fill_aliases = getattr(args, "fill_aliases", False)
    if (
        form_spec["earnings_forms"]
        and form_spec["xbrl_forms"]
        and not (fill_revised or fill_aliases)
    ):
        _run_mixed_forms_cli(
            args, raw_argv, form_spec, companies, run_log=run_log, **options
        )
        return

    app = build_scraper_app(
        args, latest=args.latest, target_forms=form_spec["xbrl_forms"], **options
    )
    if not app.setup_database():
        print("Failed to setup database")
        sys.exit(1)

    if fill_revised:
        run_fill_revised(app, companies, progress)

    if fill_aliases:
        run_fill_aliases(app, companies, progress)

    if args.fix_hierarchy:
        run_fix_hierarchy(
            args,
            app,
            companies,
            progress,
            target_statement=target_statement,
            html_download_path=html_download_path,
        )

    run_xbrl(
        args,
        app,
        companies,
        progress,
        form_spec,
        fiscal_quarter=fiscal_quarter,
        target_statement=target_statement,
        html_download_path=html_download_path,
        run_log=run_log,
    )


def load_statement_cli(argv: Optional[Sequence[str]] = None) -> int:
    """Dedicated CLI entrypoint for loading a specific statement for a specific quarter."""
    from gotham.interface.composition import install_runtime

    install_runtime()  # D-140: adapters behind the application's ports
    parser = create_load_statement_parser()
    args = parser.parse_args(argv)

    cli_args = [
        "--companies",
        *args.companies,
        "--form",
        "10k-10q",
        "--fiscal-year",
        str(args.fiscal_year),
        "--fiscal-quarter",
        str(args.quarter),
        "--statement",
        str(args.statement),
    ]
    if args.file:
        cli_args.extend(["--file", args.file])
    if args.upsert:
        cli_args.append("--upsert")
    if args.replace:
        cli_args.append("--replace")
    if args.no_dimensions:
        cli_args.append("--no-dimensions")
    if args.no_reconciliation:
        cli_args.append("--no-reconciliation")
    if args.no_download_html_filings:
        cli_args.append("--no-download-html-filings")
    if args.debug:
        cli_args.append("--debug")
    elif args.verbose:
        cli_args.append("--verbose")

    return main(cli_args)


if __name__ == "__main__":
    main()
