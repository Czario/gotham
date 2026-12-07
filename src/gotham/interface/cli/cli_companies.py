"""Company selection and the run plan printed before processing (D-145)."""

import argparse
import sys
from pathlib import Path
from typing import List

from gotham.infrastructure.sec.submissions import SECAPIClient
from gotham.interface.cli.progress_ui import (
    ProgressManager,
)


def resolve_companies(
    args: argparse.Namespace, progress: ProgressManager, is_verbose: bool
) -> List[str]:
    """CIKs from ``--companies`` or ``--file``; exits when there are none."""
    # Load companies
    companies = []
    if args.companies:
        import re as _re

        try:
            from gotham.infrastructure.sec.ticker_resolver import (
                get_ticker_to_cik as _get_ticker_to_cik,
            )

            _ticker_map = {k.upper(): v for k, v in _get_ticker_to_cik().items()}
        except Exception:
            _ticker_map = {}

        _sec_client_tmp = SECAPIClient()
        for token in args.companies:
            token = token.strip()
            if not token:
                continue
            if _re.fullmatch(r"\d{1,10}", token):
                # Numeric — treat as CIK
                cik_resolved = token.zfill(10)
                companies.append(cik_resolved)
            else:
                # Try ticker lookup first
                mapped = _ticker_map.get(token.upper())
                if mapped:
                    companies.append(mapped)
                    progress.cik_labels[mapped] = token.upper()
                else:
                    print(f"⚠️  Unknown ticker or CIK: {token} — skipping")
        print(f"Using specified companies: {companies}")
    elif args.file:
        companies_file = Path(args.file)
        if companies_file.exists():
            if is_verbose:
                print(f"Loading companies/tickers from {args.file}...")
            import re

            # Load ticker -> CIK mapping once (case-insensitive keys)
            try:
                from gotham.infrastructure.sec.ticker_resolver import (
                    get_ticker_to_cik,
                )

                ticker_map = {k.upper(): v for k, v in get_ticker_to_cik().items()}
            except Exception:
                ticker_map = {}

            # Initialize SEC client for validation of new entries
            sec_client = SECAPIClient()

            with open(companies_file, "r") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue

                    # Split tokens by commas or whitespace so one line can contain multiple entries
                    tokens = re.split(r"[,\s]+", line)
                    for token in tokens:
                        token = token.split("#")[0].strip()
                        if not token:
                            continue

                        cik_resolved = None

                        # If token looks like a numeric CIK, validate and append
                        if re.fullmatch(r"\d{1,10}", token):
                            cik_val = token.zfill(10)
                            # Validate CIK exists in SEC
                            if sec_client.validate_cik(cik_val):
                                cik_resolved = cik_val
                                if is_verbose:
                                    print(f"✅ Validated CIK: {token}")
                            else:
                                progress.write(
                                    f"❌ CIK not found in SEC: {token} — skipping"
                                )
                        else:
                            # Treat token as ticker symbol
                            mapped = ticker_map.get(token.upper())
                            if mapped:
                                cik_resolved = mapped
                                if is_verbose:
                                    print(
                                        f"✅ Found ticker in tickers.json: {token} → {mapped}"
                                    )
                            else:
                                # Try to treat it as a CIK anyway (in case it's an unpadded CIK)
                                if sec_client.validate_cik(token):
                                    cik_resolved = token.zfill(10)
                                    if is_verbose:
                                        print(f"✅ Validated as CIK in SEC: {token}")
                                else:
                                    progress.write(
                                        f"⚠️  Unknown ticker or CIK: {token} — skipping"
                                    )

                        if cik_resolved:
                            companies.append(cik_resolved)
                            # Remember the symbol the user typed so the
                            # progress bar can show it (CIK->ticker reverse
                            # lookup may return a different sibling ticker).
                            if not re.fullmatch(r"\d{1,10}", token):
                                progress.cik_labels[cik_resolved] = token.upper()

            if is_verbose:
                print(f"Loaded {len(companies)} companies from {args.file}")
        else:
            progress.write(f"❌ Companies file not found: {args.file}")
            sys.exit(1)
    else:
        print("❌ No companies specified")
        print("💡 Use --companies CIK_OR_TICKER [...] or --file FILE")
        sys.exit(1)

    if not companies:
        print("❌ No companies to process")
        print("📝 Use --companies CIK_OR_TICKER [...] or --file FILE")
        sys.exit(1)
    return companies


def print_run_plan(
    args: argparse.Namespace,
    companies: List[str],
    progress: ProgressManager,
    html_download_path: str,
) -> None:
    # Initialize and run scraper
    if progress.verbose:
        print("\nStarting SEC data scraper...")
        print(f"Companies to process: {len(companies)}")
        if args.fiscal_year:
            if args.fiscal_quarter:
                print(f"Target: Fiscal Year {args.fiscal_year} {args.fiscal_quarter}")
            else:
                print(f"Target: Annual filing for Fiscal Year {args.fiscal_year}")
        else:
            if args.end_year:
                print(f"Year range: {args.year} to {args.end_year}")
            else:
                print(f"Start year: {args.year}")
        print(f"{'=' * 50}")
        print("ONLINE PROCESSING MODE - Downloading from SEC API")
        if args.no_dimensions:
            print("Dimensions processing DISABLED")
        else:
            print(
                "Dimensions processing ENABLED - will capture segment, product, and geographic data"
            )
        if args.no_new_concept:
            print(
                "NO-NEW-CONCEPT MODE ENABLED - keeping stored hierarchy untouched (mapping only; skipping new concepts)"
            )
        if args.guidance_only:
            print(
                "GUIDANCE-ONLY MODE ENABLED - extracting & saving MD&A guidance only (skipping financial statements and company stage)"
            )
        if html_download_path:
            print(f"HTML downloading ENABLED - saving to {html_download_path}")
        elif args.no_download_html_filings:
            print("HTML downloading DISABLED (--no-download-html-filings)")
        if args.only_download_files:
            print(
                "📁 HTML-DOWNLOAD-ONLY MODE - Will only download HTML files for existing data"
            )
            if not html_download_path:
                print(
                    "⚠️  --only-download-files requires SEC_HTML_DOWNLOAD_PATH to be set (and not --no-download-html-filings)"
                )
                print("💡 Set SEC_HTML_DOWNLOAD_PATH in your .env file")
                sys.exit(1)
        if args.upsert:
            upsert_msg = "🔄 UPSERT MODE ENABLED"
            if args.fiscal_year:
                if args.fiscal_quarter:
                    upsert_msg += f" - Will upsert FY{args.fiscal_year} {args.fiscal_quarter} data"
                else:
                    upsert_msg += f" - Will upsert annual FY{args.fiscal_year} data"
            else:
                upsert_msg += f" - Will upsert all filings from {args.year} onwards"
            print(upsert_msg)
        print(f"{'=' * 50}")
