"""The single-purpose modes of ``main`` (D-145)."""

import argparse
import os
import sys
from typing import List, Optional

from gotham.interface.composition import company_profile_kwargs
from gotham.interface.cli.progress_ui import (
    ProgressManager,
)
from gotham.domain.forms import (
    parse_sec_filing_url,
)
from gotham.interface.cli.scraper_app import SECDataScraperApp
from gotham.interface.cli.cli_app import build_scraper_app
from gotham.interface.cli.cli_download import download_files_only_mode
from gotham.interface.cli.cli_earnings import _safe_get_report_db


def run_single_url(
    args: argparse.Namespace,
    *,
    fiscal_quarter: Optional[str],
    target_statement: Optional[str],
    html_download_path: str,
    progress: ProgressManager,
) -> None:
    """``--url``: process one filing, then exit with its status."""
    print("\n🔗 Processing single filing from URL...")
    print(f"URL: {args.url}")
    print(f"{'=' * 50}")

    # Parse the URL to extract CIK and accession number
    filing_info = parse_sec_filing_url(args.url)
    if not filing_info:
        print(f"❌ Failed to parse SEC filing URL: {args.url}")
        print("💡 Supported URL formats:")
        print(
            "   - https://www.sec.gov/cgi-bin/viewer?action=view&cik=320193&accession_number=0000320193-23-000077"
        )
        print(
            "   - https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/aapl-20230701.htm"
        )
        print("   - https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/")
        sys.exit(1)

    cik = filing_info["cik"]
    accession_number = filing_info["accession_number"]

    print("📊 Extracted filing information:")
    print(f"   CIK: {cik}")
    print(f"   Accession Number: {accession_number}")
    print(f"{'=' * 50}")

    # Initialize scraper app
    app = build_scraper_app(
        args,
        fiscal_quarter=fiscal_quarter,
        target_statement=target_statement,
        html_download_path=html_download_path,
        progress=progress,
        latest=False,  # Not applicable for single filing
    )

    if not app.setup_database():
        print("❌ Failed to setup database")
        sys.exit(1)

    # Process the single filing
    success = app.process_single_filing_from_url(cik, accession_number)

    # Cleanup
    app.cleanup()

    # Show results
    print(f"\n{'=' * 50}")
    # a deliberate skip (e.g. no inline XBRL to verify against) is not a failure
    skipped = not success and bool(getattr(app, "_last_filing_skipped", False))
    if success:
        print("✅ Filing processed successfully!")
        print(f"   CIK: {cik}")
        print(f"   Accession Number: {accession_number}")
    elif skipped:
        print("⏭️  Filing skipped (nothing saved)")
        print(f"   CIK: {cik}")
        print(f"   Accession Number: {accession_number}")
        print("   Check logs for the reason")
    else:
        print("❌ Failed to process filing")
        print(f"   CIK: {cik}")
        print(f"   Accession Number: {accession_number}")
        print("   Check logs for details")
    print(f"{'=' * 50}")

    sys.exit(0 if success or skipped else 1)


def run_download_only(
    args: argparse.Namespace, companies: List[str], progress: ProgressManager
) -> None:
    print("\n📁 Starting download-only mode...")
    results = download_files_only_mode(companies, args)

    # Show results
    successful = sum(1 for success in results.values() if success)
    total = len(results)

    progress.summary(
        "HTML DOWNLOAD-ONLY MODE",
        [("Companies", f"{successful}/{total} downloaded")],
        subtitle=(
            "all HTML files downloaded successfully"
            if successful == total
            else f"{total - successful} companies had issues — check logs for details"
        ),
    )

    sys.exit(0)


def run_profile_only(
    args: argparse.Namespace,
    companies: List[str],
    progress: ProgressManager,
    html_download_path: str,
) -> None:
    from gotham.application.company_profile.agent import refresh_company_profile

    _prof_mode = "replace" if args.replace else ("upsert" if args.upsert else "default")
    _prof_db = _safe_get_report_db()
    for cik in companies:
        lbl = progress.cik_labels.get(cik) or cik
        res = refresh_company_profile(
            cik,
            db=_prof_db,
            mode=_prof_mode,
            **company_profile_kwargs(html_dir=html_download_path or None),
        )
        print(
            f"✓ {res.get('ticker') or lbl} ({res['cik']}): "
            f"v{res['profile_version']} — {res['changes_count']} change(s)"
        )


def run_cal_q4(
    args: argparse.Namespace,
    companies: List[str],
    progress: ProgressManager,
    *,
    target_statement: Optional[str],
) -> None:
    """``--cal-q4``: Q4 from stored annual and Q1-Q3 values (D-207)."""
    from gotham.application.xbrl_ingest.q4 import calculate_q4_for_company

    if args.upsert and args.replace:
        print("❌ --cal-q4: use --upsert or --replace, not both")
        sys.exit(1)
    mode = "replace" if args.replace else ("upsert" if args.upsert else "default")
    # period: --fiscal-year [--fiscal-quarter Q4], or a --year..--end-year range of
    # fiscal years; none given runs every stored year, like a normal load
    if args.fiscal_quarter and str(args.fiscal_quarter).upper().lstrip("Q") != "4":
        print("❌ --cal-q4 calculates Q4 only: use --fiscal-quarter Q4 or leave it out")
        sys.exit(1)
    if args.fiscal_year:
        fiscal_years: Optional[List[int]] = [args.fiscal_year]
    elif args.end_year is not None:
        fiscal_years = list(range(args.year, args.end_year + 1))
    else:
        fiscal_years = None
    db = _safe_get_report_db()
    if db is None:
        print("❌ --cal-q4: database unavailable")
        sys.exit(1)
    print(f"\nCalculating Q4 for {len(companies)} company(ies) (mode={mode})...")
    for cik in companies:
        lbl = progress.cik_labels.get(cik) or cik
        res = calculate_q4_for_company(
            db,
            cik,
            mode=mode,
            fiscal_years=fiscal_years,
            statement_types=[target_statement] if target_statement else None,
        )
        parts = [
            f"{word} {res[key]}"
            for word, key in (
                ("deleted", "deleted"),
                ("inserted", "inserted"),
                ("updated", "updated"),
                ("skipped (already stored)", "skipped"),
            )
            if res.get(key)
        ]
        years = res["fiscal_years"]
        span = (
            (
                f"FY{years[0]} Q4"
                if len(years) == 1
                else f"FY{years[0]}-FY{years[-1]} Q4"
            )
            if years
            else "no annual data"
        )
        print(f"  {lbl} ({cik}) {span}: " + (", ".join(parts) or "no changes"))
        if res["no_inputs"]:
            print(
                "    no Q4 (annual or Q1-Q3 missing): "
                + ", ".join(f"FY{y}" for y in res["no_inputs"])
            )


def run_fill_revised(
    app: SECDataScraperApp, companies: List[str], progress: ProgressManager
) -> None:
    from gotham.application.normalization.revisions.backfill import (
        backfill_revised_values_for_company,
    )

    print(f"\n↻ Backfilling revised values ONLY for {len(companies)} company(ies)...")
    total_revised = 0
    for cik in companies:
        ticker = (
            progress.cik_labels.get(cik)
            or app.sec_client.get_ticker_from_cik(cik)
            or cik
        )
        res = backfill_revised_values_for_company(app, cik, ticker=ticker)
        if res.get("skipped"):
            print(f"  ⏭ {ticker} ({cik}): skipped ({res.get('reason')})")
        else:
            rc = res.get("revised_count", 0)
            total_revised += rc
            fys = res.get("revised_fiscal_years") or []
            fy_note = f" [FY: {', '.join(map(str, fys))}]" if fys else ""
            print(
                f"  ✓ {ticker} ({cik}): scanned {res.get('filings_scanned', 0)} filing(s) "
                f"→ {rc} revised value(s) updated{fy_note}"
            )
    app.cleanup()
    print(
        f"\nDone — {total_revised} revised value(s) updated across {len(companies)} company(ies)."
    )
    sys.exit(0)


def run_fill_aliases(
    app: SECDataScraperApp, companies: List[str], progress: ProgressManager
) -> None:
    from gotham.application.normalization.revisions.backfill import (
        backfill_revised_values_for_company,
    )

    print(f"\n↻ Recording concept names (aliases) for {len(companies)} company(ies)...")
    total = 0
    for cik in companies:
        ticker = (
            progress.cik_labels.get(cik)
            or app.sec_client.get_ticker_from_cik(cik)
            or cik
        )
        res = backfill_revised_values_for_company(
            app, cik, ticker=ticker, aliases_only=True
        )
        if res.get("skipped"):
            print(f"  ⏭ {ticker} ({cik}): skipped ({res.get('reason')})")
            continue
        info = res.get("aliases") or {}
        total += info.get("rows_named", 0)
        print(
            f"  ✓ {ticker} ({cik}): scanned {res.get('filings_scanned', 0)} filing(s) "
            f"→ {info.get('rows_named', 0)} row(s) got names; "
            f"{len(info.get('unmatched') or [])} name(s) match no stored row"
        )
        for row in info.get("named", []):
            print(
                f"      {row['row_concept']} <- {row.get('named_by')} "
                f"({', '.join(row['changes'])})"
            )
    app.cleanup()
    print(f"\nDone — {total} row(s) named across {len(companies)} company(ies).")
    sys.exit(0)


def run_fix_hierarchy(
    args: argparse.Namespace,
    app: SECDataScraperApp,
    companies: List[str],
    progress: ProgressManager,
    *,
    target_statement: Optional[str],
    html_download_path: str,
) -> None:
    from gotham.infrastructure.storage.mongo.client import create_mongo_client
    from gotham.application.filings.agents.fix_hierarchy.agent import (
        fix_company_statement_hierarchy,
    )

    target_db = create_mongo_client(app._reconciliation_db_uri)[
        app._reconciliation_db_name
    ]
    stmts = (
        [target_statement]
        if target_statement
        else ["income", "balancesheet", "cashflow"]
    )
    mode = "applying" if args.apply else "dry run, pass --apply to write"
    print(
        f"\n🔧 Fixing stored hierarchies for {len(companies)} company(ies) ({mode})..."
    )
    for cik in companies:
        ticker = (
            progress.cik_labels.get(cik)
            or app.sec_client.get_ticker_from_cik(cik)
            or cik
        )
        for cadence in ("quarterly", "annual"):
            for st in stmts:
                res = fix_company_statement_hierarchy(
                    target_db,
                    cik,
                    ticker,
                    cadence,
                    st,
                    html_dir=html_download_path or os.getenv("SEC_HTML_DOWNLOAD_PATH"),
                    apply=args.apply,
                )
                if res.get("skipped"):
                    continue
                if res.get("error"):
                    print(
                        f"  ✗ {ticker} ({cadence}/{st}): nothing written — {res['error']}"
                    )
                    continue
                verb = "updated" if res.get("applied") else "would update"
                print(
                    f"  ✓ {ticker} ({cadence}/{st}): {res.get('updated', 0)} {verb}, "
                    f"{res.get('merged', 0)} merged"
                    + (f" (backup {res['backup_id']})" if res.get("applied") else "")
                )
                for ch in res.get("changes") or []:
                    if "merge" in ch:
                        print(
                            f"      merge {ch['merge']} → {ch['into']} "
                            f"({ch['values_moved']} values moved, "
                            f"{ch['values_deleted']} duplicates deleted)"
                        )
                    elif ch["before"] != ch["after"]:
                        b, a = ch["before"], ch["after"]
                        print(
                            f"      {ch['concept']}: parent {b.get('parent_concept')} → "
                            f"{a.get('parent_concept')}, order {b.get('order_key')} → "
                            f"{a.get('order_key')}"
                        )
    sys.exit(0)
