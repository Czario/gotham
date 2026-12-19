"""Argument parsers and option validation of ``main`` / ``load-statement`` (D-145)."""

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from gotham.domain.forms import (
    canonicalize_statement_type,
    parse_form_selection,
    normalize_quarter,
)


def build_main_parser() -> argparse.ArgumentParser:
    """The ``main`` command-line surface."""
    parser = argparse.ArgumentParser(
        prog="main",
        description=(
            "SEC EDGAR Data Scraper — downloads and normalises annual/quarterly "
            "10-K/10-Q/20-F XBRL "
            "filings from the SEC API into MongoDB.\n\n"
            "Quickstart examples:\n"
            "  main --file tickers.txt\n"
            "  main --companies 0000320193 0001065280 --year 2015 --end-year 2026\n"
            "  main --companies AAPL NFLX --form 10-K --upsert --fiscal-year 2023\n"
            "  main --companies AAPL --fiscal-year 2023 --quarter Q2 --statement balance_sheet\n"
            "  main --url https://www.sec.gov/Archives/edgar/data/1065280/.../nflx-20230930.htm"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # --- Company / filing selection ----------------------------------------
    src = parser.add_argument_group("Company / filing selection")
    src.add_argument(
        "--companies",
        nargs="+",
        metavar="CIK_OR_TICKER",
        help="One or more company CIKs or ticker symbols to process (e.g. AAPL 0001065280).",
    )
    src.add_argument(
        "--file",
        metavar="FILE",
        help="Path to a plain-text file containing one CIK or ticker per line.",
    )
    src.add_argument(
        "--url",
        "--filing-url",
        dest="url",
        metavar="URL",
        help="Process a single filing directly from its URL (SEC EDGAR URL for XBRL, "
        "or press-release HTML / external PDF URL for 8-K/6-K).",
    )
    src.add_argument(
        "--pdf",
        "--pdf-path",
        dest="pdf",
        metavar="PATH",
        help="Extract an 8-K/6-K earnings release directly from a local PDF file on disk.",
    )

    # --- Year / period filtering -------------------------------------------
    period = parser.add_argument_group("Year / period filtering")
    period.add_argument(
        "--year",
        type=int,
        default=2010,
        metavar="YEAR",
        help="Earliest filing year to include (default: 2010). "
        "Combined with --end-year this defines a closed range.",
    )
    period.add_argument(
        "--end-year",
        type=int,
        metavar="YEAR",
        help="Latest filing year to include (inclusive). "
        "Omit to process all filings from --year onwards. "
        "Example: --year 2015 --end-year 2026.",
    )
    period.add_argument(
        "--fiscal-year",
        type=int,
        metavar="YEAR",
        help="Restrict processing to the annual 10-K filing for a specific fiscal year "
        "(e.g. 2024), unless --fiscal-quarter is also provided. "
        "Overrides --year / --end-year for period matching.",
    )
    period.add_argument(
        "--fiscal-quarter",
        "--quarter",
        "-q",
        dest="fiscal_quarter",
        type=str,
        help="Restrict to a specific fiscal quarter within --fiscal-year (e.g. Q1, Q2, Q3, Q4, or 1, 2, 3, 4). "
        "Requires --fiscal-year.",
    )
    period.add_argument(
        "--statement",
        "--statement-type",
        "-s",
        dest="statement",
        type=str,
        help="Restrict processing to a specific financial statement "
        "(e.g. balance_sheet, income, cash_flow).",
    )

    # --- Processing behaviour ----------------------------------------------
    proc = parser.add_argument_group("Processing behaviour")
    proc.add_argument(
        "--upsert",
        action="store_true",
        dest="upsert",
        help="Non-destructive upsert: reprocess already-stored filings, preserving "
        "correct values, updating differing values in place, and filling missing gaps. "
        "Scope with --year / --end-year or --fiscal-year / --fiscal-quarter.",
    )
    proc.add_argument(
        "--replace",
        action="store_true",
        dest="replace",
        help="Hard replace: delete ALL existing values for the target period first, "
        "then insert fresh extracted values. Cannot be combined with --upsert.",
    )
    proc.add_argument(
        "--latest",
        action="store_true",
        help="Process only the most recent filing from the SEC for each company. "
        "With --upsert, reprocess and upsert only that selected filing.",
    )
    proc.add_argument(
        "--no-dimensions",
        action="store_true",
        help="Skip dimensional (segment / product / geography) data extraction. "
        "Dimensions are enabled by default.",
    )
    proc.add_argument(
        "--no-reconciliation",
        action="store_true",
        help="Disable the post-processing gap-fill step that back-fills missing "
        "periods from SEC companyfacts (enabled by default).",
    )
    proc.add_argument(
        "--fix-hierarchy",
        "--fix-hi",
        action="store_true",
        dest="fix_hierarchy",
        help="Propose a fixed stored hierarchy for the selected companies/statement "
        "using the ADK Hierarchy Agent + SEC .htm tables, and print the changes "
        "(dry run). Add --apply to write them (validated, backed up first).",
    )
    proc.add_argument(
        "--apply",
        action="store_true",
        dest="apply",
        help="With --fix-hierarchy: write the validated changes (a backup is saved "
        "to hierarchy_fix_backups first). Without it nothing is written.",
    )
    proc.add_argument(
        "--no-new-concept",
        action="store_true",
        dest="no_new_concept",
        help="Keep the stored hierarchy untouched: allow mapping incoming tags to "
        "existing stored concepts, and skip genuinely new concepts so values "
        "are only inserted into existing hierarchy concepts.",
    )
    proc.add_argument(
        "--cal-q4",
        action="store_true",
        dest="cal_q4",
        help="Calculate Q4 from the stored annual and Q1-Q3 values for the selected "
        "companies (no download, no agents). Default fills only missing Q4 values; "
        "with --upsert it recalculates stored ones; with --replace it deletes the Q4 "
        "values in scope first. Scope with --fiscal-year 2026 [--fiscal-quarter Q4], "
        "--year/--end-year (fiscal years) and --statement; no period runs all years.",
    )
    proc.add_argument(
        "--fill-revised",
        "--fill-restated",  # former name, still accepted
        action="store_true",
        dest="fill_revised",
        help="Backfill revised values only for already-inserted companies: scans "
        "SEC filings chronologically and updates ONLY existing stored rows "
        "that have genuine revised values (hierarchy and unchanged rows untouched).",
    )
    proc.add_argument(
        "--fill-aliases",
        action="store_true",
        dest="fill_aliases",
        help="Record the concept names every filing used, for already-inserted "
        "companies: scans SEC filings chronologically and adds each older name to the "
        "matching stored row's aliases, and the newest filing's name is the row's own "
        "(labels are not changed). No value is written and no row is created.",
    )
    proc.add_argument(
        "--no-revised",
        "--no-restated",  # former name, still accepted
        action="store_true",
        dest="no_revised",
        help="Disable revision tracking, including the revised-value pass that "
        "runs after each normal load (both enabled by default).",
    )
    proc.add_argument(
        "--guidance-only",
        "--guidence-only",
        action="store_true",
        dest="guidance_only",
        help="Extract and save forward-looking MD&A guidance only — skips XBRL "
        "extraction, financial statement normalization/persistence, and "
        "post-processing company stages.",
    )
    proc.add_argument(
        "--profile-only",
        action="store_true",
        dest="profile_only",
        help="Create/update company_profiles from SEC submissions, DEI share counts, "
        "and latest 10-K/20-F sections.",
    )

    # --- HTML download options --------------------------------------------
    html = parser.add_argument_group("HTML filing downloads")
    html.add_argument(
        "--no-download-html-filings",
        action="store_true",
        help="Skip HTML filing downloads entirely. "
        "By default, filings are saved to SEC_HTML_DOWNLOAD_PATH when that "
        "env variable is set.",
    )
    html.add_argument(
        "--only-download-files",
        action="store_true",
        help="Download HTML filings only — no XBRL extraction or database writes. "
        "Requires SEC_HTML_DOWNLOAD_PATH to be set.",
    )

    # --- Form / 8-K & 6-K Earnings selection ------------------------------
    earn = parser.add_argument_group("Form / 8-K & 6-K Earnings selection")
    earn.add_argument(
        "--form",
        "--from",
        dest="form",
        type=str,
        default=None,
        metavar="FORM",
        help="SEC form(s) to process (required): 10-K, 10-Q, 10k-10q, 20-F, "
        "8-K, 6-K, 8k-10k-10q (US: 8-K first, then 10-K/10-Q), "
        "20f-6k (Foreign: 20-F first, then 6-K).",
    )
    earn.add_argument(
        "--earnings",
        action="store_true",
        help="Shortcut to extract 8-K/6-K earnings press releases (or IR PDFs). "
        "With --form 8-K or --form 6-K, --earnings is optional.",
    )
    earn.add_argument(
        "--accession",
        nargs="+",
        default=None,
        metavar="ACCESSION",
        help="Pin one or more exact accession numbers for 8-K/6-K earnings.",
    )
    earn.add_argument(
        "--quarterly-only",
        action="store_true",
        help="With 8-K/6-K earnings: skip annual filings and post-save Q4 derivation.",
    )
    earn.add_argument(
        "--dry-run",
        action="store_true",
        help="With 8-K/6-K earnings: preview matching filings / test connectivity "
        "without LLM calls or database writes.",
    )

    # --- Output / logging -------------------------------------------------
    log = parser.add_argument_group("Output / logging")
    log.add_argument(
        "--verbose",
        action="store_true",
        help="Print detailed per-filing log output. Disables the progress bars.",
    )
    log.add_argument(
        "--debug",
        action="store_true",
        help="Print DEBUG-level logs (implies --verbose). Use for troubleshooting.",
    )
    return parser


def create_load_statement_parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(
        prog="load-statement",
        description=(
            "Load a specific financial statement for a specific quarter into the database.\n"
            "Convenience command wrapping SEC XBRL extraction and normalisation."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  load-statement --companies AAPL --fiscal-year 2023 --quarter Q2 --statement balance_sheet\n"
            "  load-statement --company 0000320193 --fiscal-year 2024 --quarter Q1 --statement income --upsert\n"
            "  load-statement --companies AAPL MSFT --fiscal-year 2023 --quarter Q3 --statement cash_flow\n"
        ),
    )
    src = parser.add_argument_group("Company selection")
    src.add_argument(
        "--companies",
        "--company",
        "-c",
        nargs="+",
        metavar="CIK_OR_TICKER",
        required=True,
        help="One or more company CIKs or ticker symbols to process (e.g. AAPL 0001065280).",
    )
    src.add_argument(
        "--file",
        metavar="FILE",
        help="Path to a plain-text file containing one CIK or ticker per line.",
    )

    period = parser.add_argument_group("Quarter and statement selection")
    period.add_argument(
        "--fiscal-year",
        "--year",
        "-y",
        type=int,
        required=True,
        metavar="YEAR",
        help="Fiscal year (e.g. 2023).",
    )
    period.add_argument(
        "--quarter",
        "--fiscal-quarter",
        "-q",
        required=True,
        metavar="QUARTER",
        help="Fiscal quarter (Q1, Q2, Q3, Q4, or 1, 2, 3, 4).",
    )
    period.add_argument(
        "--statement",
        "--statement-type",
        "-s",
        required=True,
        metavar="STATEMENT",
        help="Statement type to load: balance_sheet, income, cash_flow.",
    )

    proc = parser.add_argument_group("Processing options")
    proc.add_argument(
        "--upsert",
        action="store_true",
        dest="upsert",
        help="Non-destructive upsert: update differing values and fill missing gaps for this statement and quarter.",
    )
    proc.add_argument(
        "--replace",
        action="store_true",
        dest="replace",
        help="Hard replace: delete all existing values for this statement and quarter first, then insert fresh.",
    )
    proc.add_argument(
        "--no-dimensions", action="store_true", help="Skip dimensional data extraction."
    )
    proc.add_argument(
        "--no-reconciliation",
        action="store_true",
        help="Disable post-processing reconciliation.",
    )
    proc.add_argument(
        "--no-download-html-filings",
        action="store_true",
        help="Skip HTML filing downloads entirely. HTML downloading is enabled by default.",
    )

    log = parser.add_argument_group("Output / logging")
    log.add_argument(
        "--verbose", action="store_true", help="Print detailed per-filing log output."
    )
    log.add_argument("--debug", action="store_true", help="Print DEBUG-level logs.")

    return parser


def check_input_options(args: argparse.Namespace) -> None:
    """Exit on options that contradict each other or point at a missing PDF."""
    if args.upsert and args.replace:
        print("❌ --upsert and --replace cannot be used together (choose one).")
        sys.exit(1)

    if args.url and args.pdf:
        print("❌ Provide either --url/--filing-url or --pdf/--pdf-path, not both.")
        sys.exit(1)

    if args.pdf and not Path(args.pdf).expanduser().is_file():
        print(f"❌ PDF file not found: {args.pdf}")
        sys.exit(1)


def require_form_spec(args: argparse.Namespace) -> Dict[str, Any]:
    """Parse ``--form``, which every processing run must give."""
    # Require --form (or --from) for all filing processing so nothing runs accidentally
    if (
        not args.form
        and not args.fix_hierarchy
        and not args.profile_only
        and not getattr(args, "fill_revised", False)
        and not getattr(args, "fill_aliases", False)
        and not getattr(args, "cal_q4", False)
    ):
        if args.earnings:
            print(
                "❌ --form is required even with --earnings (e.g. --form 8-K or --form 6-K)."
            )
        else:
            print("❌ --form is required (nothing processed).")
        print("💡 Specify which SEC form(s) to process:")
        print(
            "   --form 10k-10q      (10-K and 10-Q, with 10-K/A and 10-Q/A amendments)"
        )
        print("   --form 20-F         (20-F, with 20-F/A amendments)")
        print("   --form 8-K          (8-K earnings releases)")
        print("   --form 6-K          (6-K foreign earnings releases)")
        print(
            "   --form 8k-10k-10q   (US: 8-K first, then 10-K/10-Q; retains 8-K-only values/guidance)"
        )
        print("   --form 20f-6k       (Foreign: 20-F first, then 6-K)")
        sys.exit(1)

    try:
        form_spec = parse_form_selection(args.form)
    except ValueError as e:
        print(f"❌ {e}")
        sys.exit(1)

    if args.pdf and not form_spec["earnings_forms"]:
        print(
            "❌ --pdf/--pdf-path is only supported with earnings forms (--form 8-K or --form 6-K)."
        )
        sys.exit(1)
    return form_spec


def check_period_options(
    args: argparse.Namespace,
) -> tuple[Optional[str], Optional[str]]:
    """Validate period/mode options; return (fiscal_quarter, target_statement)."""
    # Validate arguments
    fiscal_quarter = None
    if args.fiscal_quarter:
        try:
            fiscal_quarter = normalize_quarter(args.fiscal_quarter)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)

    target_statement = None
    if args.statement:
        try:
            target_statement = canonicalize_statement_type(args.statement)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)

    if fiscal_quarter and not args.fiscal_year:
        print("❌ --fiscal-quarter/--quarter requires --fiscal-year to be specified")
        sys.exit(1)

    if args.fiscal_year and args.fiscal_year < 1990:
        print("❌ --fiscal-year must be 1990 or later")
        sys.exit(1)

    if args.end_year is not None and args.end_year < args.year:
        print(
            f"❌ --end-year ({args.end_year}) cannot be earlier than --year ({args.year})"
        )
        sys.exit(1)

    # Validate conflicting options for --url
    if args.url:
        if args.companies or args.file:
            print("❌ --url cannot be used with --companies or --file")
            sys.exit(1)
        if args.only_download_files:
            print("❌ --url cannot be used with --only-download-files")
            sys.exit(1)

    if args.guidance_only:
        if args.only_download_files:
            print(
                "❌ --guidance-only/--guidence-only cannot be used with --only-download-files"
            )
            sys.exit(1)
        if args.fix_hierarchy:
            print(
                "❌ --guidance-only/--guidence-only cannot be used with --fix-hierarchy"
            )
            sys.exit(1)
    return fiscal_quarter, target_statement
