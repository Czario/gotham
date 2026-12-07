"""``--only-download-files`` mode (D-145)."""

import os
from datetime import datetime
from typing import Dict, List, Optional

from gotham.infrastructure.config.mongodb import DatabaseConfig
from gotham.infrastructure.sec.submissions import SECAPIClient
from gotham.domain.periods.fiscal import is_annual_form
from gotham.interface.cli.scraper_base import logger


def download_files_only_mode(companies: List[str], args) -> Dict[str, bool]:
    """
    HTML-download-only mode: Downloads HTML files for companies that already
    have XBRL data and accession numbers in the database.

    Args:
        companies: List of company CIKs to process
        args: Command line arguments

    Returns:
        Dict mapping CIK to success status
    """
    print(f"📁 Processing {len(companies)} companies in HTML-download-only mode...")

    # Initialize database connection
    database_config = DatabaseConfig()
    db = database_config.get_database()
    if db is None:
        print("❌ Failed to connect to database")
        return {cik: False for cik in companies}

    sec_client = SECAPIClient(database=database_config.get_database())

    # Setup HTML download path (required for this mode)
    html_download_path = os.getenv("SEC_HTML_DOWNLOAD_PATH")
    if not html_download_path:
        print("❌ SEC_HTML_DOWNLOAD_PATH environment variable not set")
        return {cik: False for cik in companies}

    print(f"📂 HTML files will be saved to: {html_download_path}")

    results = {}

    for i, cik in enumerate(companies, 1):
        print(f"\n📂 Processing company {i}/{len(companies)}: CIK {cik}")

        try:
            # Fetch company data from SEC API
            company_data_dl, existing_filings = sec_client.get_company_submissions(cik)
            if not company_data_dl:
                print(f"❌ Could not fetch data for CIK: {cik} from SEC API")
                results[cik] = False
                continue
            if not existing_filings:
                print(f"❌ No filings found for CIK: {cik}")
                results[cik] = False
                continue
            print(f"✅ Found company {company_data_dl.get('name', 'Unknown')}")

            # Apply fiscal year/quarter filtering if specified
            if args.fiscal_year or args.fiscal_quarter:
                filtered_filings = []
                for filing in existing_filings:
                    # Create a filing dict compatible with the filter function
                    # Convert datetime objects to strings if needed
                    report_date = filing.get("report_date", "")
                    filing_date = filing.get("filing_date", "")

                    if hasattr(report_date, "strftime"):
                        report_date = report_date.strftime("%Y-%m-%d")
                    if hasattr(filing_date, "strftime"):
                        filing_date = filing_date.strftime("%Y-%m-%d")

                    filing_dict = {
                        "reportDate": report_date,
                        "filingDate": filing_date,
                        "form": filing.get("form_type", ""),
                    }
                    # Authoritative fiscal year end ALWAYS comes from our DB
                    # companies collection. SEC metadata is never used (it is
                    # unreliable for non-calendar-year filers, e.g. Dell).
                    _fye = None
                    try:
                        _fye_doc = db.companies.find_one(
                            {"cik": {"$in": [cik.zfill(10), cik]}}
                        )
                        if _fye_doc:
                            _fye = (
                                (_fye_doc.get("corporate_info") or {}).get(
                                    "fiscal_year_end"
                                )
                                or _fye_doc.get("fiscal_year_end_code")
                                or _fye_doc.get("fiscalYearEnd")
                            )
                    except Exception:
                        pass
                    company_dict = {"fiscalYearEnd": _fye}

                    if should_process_filing_for_download_period(
                        filing_dict, company_dict, args.fiscal_year, args.fiscal_quarter
                    ):
                        filtered_filings.append(filing)
                existing_filings = filtered_filings
                print(
                    f"After fiscal year/quarter filtering: {len(existing_filings)} filings"
                )

            print(
                f"📄 Found {len(existing_filings)} filings in database to download HTML for"
            )

            html_files_downloaded = 0

            for filing in existing_filings:
                accession_number = filing.get("accession_number", "")
                filing_date = filing.get("filing_date", "")
                form_type = filing.get("form_type", "")

                if not accession_number:
                    continue

                print(
                    f"  📋 Processing filing {form_type} - {accession_number} ({filing_date})"
                )

                # Get ticker for folder organization
                ticker = sec_client.get_ticker_from_cik(cik)

                # Download HTML file (use filing_date if available, fallback to default)
                filing_date_str = filing_date if filing_date else "2010-01-01"
                html_downloaded = sec_client.download_html_filing(
                    cik, accession_number, filing_date_str, html_download_path, ticker
                )
                if html_downloaded:
                    print(f"    ✅ HTML file downloaded: {accession_number}")
                    html_files_downloaded += 1
                else:
                    print(f"    ❌ HTML file download failed: {accession_number}")

            print(f"📊 Results for CIK {cik}:")
            print(
                f"    HTML files downloaded: {html_files_downloaded}/{len(existing_filings)}"
            )

            # Consider successful if we downloaded at least some files
            success = html_files_downloaded > 0 or len(existing_filings) == 0
            results[cik] = success

            if success:
                print(f"✅ Successfully downloaded HTML files for CIK {cik}")
            else:
                print(f"❌ No HTML files downloaded for CIK {cik}")

        except Exception as e:
            print(f"❌ Error processing CIK {cik}: {e}")
            logger.error(f"HTML download-only mode error for CIK {cik}: {e}")
            results[cik] = False

    # Cleanup
    try:
        database_config.disconnect()
    except Exception as e:
        logger.error(f"Error during cleanup: {e}")

    return results


def should_process_filing_for_download_period(
    filing: Dict,
    company_data: Dict,
    target_fiscal_year: Optional[int] = None,
    target_fiscal_quarter: Optional[str] = None,
) -> bool:
    """
    Determine if a filing should be processed based on fiscal year/quarter criteria for download-only mode
    """
    if not target_fiscal_year and not target_fiscal_quarter:
        return True

    # Extract fiscal period information from filing
    from gotham.domain.periods.fiscal import FiscalYearCalculator

    # Get filing date and company fiscal year end
    filing_date = filing.get("reportDate") or filing.get("filingDate", "")
    fiscal_year_end = company_data.get("fiscal_year_end_code") or company_data.get(
        "fiscalYearEnd"
    )
    fiscal_year_conv = company_data.get("fiscal_year_convention", "end")

    if not filing_date:
        return False

    try:
        # Parse the filing date
        parsed_date = datetime.strptime(filing_date, "%Y-%m-%d")

        # Calculate fiscal year and quarter using static methods
        filing_fiscal_year, filing_quarter = (
            FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                parsed_date, fiscal_year_end, fiscal_year_convention=fiscal_year_conv
            )
        )

        # Filter by fiscal year
        if target_fiscal_year and filing_fiscal_year != target_fiscal_year:
            return False

        form_type = filing.get("form") or filing.get("form_type")

        # A fiscal-year-only request targets annual reports. Quarterly
        # filings are selected only when a specific fiscal quarter is given.
        if target_fiscal_year and not target_fiscal_quarter:
            return is_annual_form(form_type)

        # Filter by fiscal quarter (if specified)
        if target_fiscal_quarter:
            quarter_map = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
            target_quarter_num = quarter_map.get(target_fiscal_quarter)
            if target_quarter_num and filing_quarter != target_quarter_num:
                return False

        return True

    except Exception as e:
        print(f"Error parsing filing date {filing_date}: {e}")
        return False
