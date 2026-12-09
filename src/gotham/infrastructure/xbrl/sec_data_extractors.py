#!/usr/bin/env python3
"""
SEC data extractor that extracts period information from SEC API with fiscal year calculations.
This module extracts period information from SEC API and calculates fiscal year and quarter.
"""

from gotham.domain.forms import is_quarterly_form
from datetime import datetime
from typing import Dict
from gotham.domain.periods.fiscal import FiscalYearCalculator, is_annual_form
from gotham.infrastructure.observability.logging import get_module_logger

logger = get_module_logger(__name__)


def extract_period_info_from_sec_api(filing_info: Dict, company_info: Dict) -> Dict:
    """
    Extract period information from SEC API data and calculate fiscal year and quarter.

    This function uses SEC API data and calculates fiscal year and quarter:
    - reportDate: Period end date from SEC API
    - form: Form type (10-K, 10-Q, etc.) from SEC API
    - fiscalYearEnd: Company fiscal year end code from SEC API
    - Calculates fiscal_year and quarter based on company fiscal year end

    Args:
        filing_info: Filing information from SEC API (includes reportDate, form, etc.)
        company_info: Company information from SEC API (includes fiscalYearEnd)

    Returns:
        Period information dictionary with SEC API data and calculated fiscal year/quarter
    """

    # Extract raw SEC API data
    report_date = filing_info.get("reportDate")
    form_type = filing_info.get("form", "")
    filing_date = filing_info.get("filingDate")
    # Prefer the authoritative fiscal year end passed in enriched company info
    # (sourced from our DB companies collection). SEC submissions "fiscalYearEnd"
    # is unreliable for non-calendar-year filers (e.g. Dell reports 1231).
    fiscal_year_end_code = company_info.get("fiscal_year_end_code") or company_info.get(
        "fiscalYearEnd"
    )

    # Convert report date string to datetime if available
    end_date = None
    if report_date:
        try:
            end_date = datetime.strptime(report_date, "%Y-%m-%d")
        except ValueError:
            pass

    # Determine period type based on form (no calculation, just mapping)
    if is_annual_form(form_type):
        period_type = "annual"
    elif is_quarterly_form(form_type):
        period_type = "quarterly"
    else:
        # Default to quarterly for unknown forms to satisfy database schema
        period_type = "quarterly"

    # Convention and authoritative period info
    fiscal_year_convention = company_info.get(
        "fiscal_year_convention"
    ) or filing_info.get("fiscal_year_convention")
    authoritative_fy = (
        company_info.get("fiscal_year")
        or filing_info.get("fiscal_year")
        or filing_info.get("DocumentFiscalYearFocus")
    )
    if authoritative_fy is not None:
        try:
            authoritative_fy = int(authoritative_fy)
            if not (1990 <= authoritative_fy <= 2100):
                authoritative_fy = None
        except (ValueError, TypeError):
            authoritative_fy = None

    authoritative_qtr = (
        company_info.get("fiscal_quarter")
        or company_info.get("quarter")
        or filing_info.get("fiscal_quarter")
        or filing_info.get("quarter")
    )
    if authoritative_qtr is not None:
        try:
            authoritative_qtr = int(str(authoritative_qtr).replace("Q", "").strip())
            if authoritative_qtr not in (1, 2, 3, 4):
                authoritative_qtr = None
        except (ValueError, TypeError):
            authoritative_qtr = None

    # Calculate fiscal year and quarter if we have the necessary data
    fiscal_year = authoritative_fy
    quarter = None if is_annual_form(form_type) else authoritative_qtr

    if end_date and fiscal_year_end_code:
        try:
            calculated_fy, calculated_quarter = (
                FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                    end_date,
                    fiscal_year_end_code,
                    fiscal_year_convention=fiscal_year_convention or "end",
                )
            )
            if fiscal_year is None:
                fiscal_year = calculated_fy

            # Annual reports include fiscal_year but no quarter. Quarterly
            # reports include both fiscal_year and quarter.
            if is_annual_form(form_type):
                quarter = None
                logger.debug(
                    f"Calculated fiscal year {fiscal_year} for annual report ({form_type})"
                )
            elif is_quarterly_form(form_type):
                if quarter is None:
                    quarter = calculated_quarter
                logger.debug(
                    f"Calculated fiscal year {fiscal_year} Q{quarter} for quarterly report (10-Q)"
                )
            else:
                # For other forms, include quarter if available
                if quarter is None:
                    quarter = calculated_quarter
                logger.debug(
                    f"Calculated fiscal year {fiscal_year} Q{quarter} for form {form_type}"
                )
        except Exception as e:
            print(f"⚠️ Failed to calculate fiscal year/quarter: {e}")

    # Build the result dictionary
    result = {
        # Raw SEC API period data
        "end_date": end_date,
        "period_date": report_date,
        "period_type": period_type,
        "form_type": form_type,
        # Authoritative filing period from SEC Submissions API.
        # Stored separately so downstream alignment logic always has
        # an unambiguous anchor, even when period_date is later
        # overridden by XBRL-derived calculations (e.g. local files).
        "filing_report_date": report_date,
        # Raw SEC API company data
        "fiscal_year_end_code": fiscal_year_end_code,
        # Calculated fiscal period data
        "fiscal_year": fiscal_year,
        # Metadata
        "data_source": "sec_api_with_fiscal_calculations",
        "cik": company_info.get("cik"),
        "company_name": company_info.get("name"),
    }
    if fiscal_year_convention:
        result["fiscal_year_convention"] = fiscal_year_convention

    # Annual reports (including 20-F) are stored without a quarter.
    if quarter is not None and not is_annual_form(form_type):
        result["quarter"] = quarter

    return result
