"""Deterministic, zero-LLM backfill service for ``--fill-restated``.

For companies that are **already inserted** in MongoDB:
  1. Verifies the company already has stored concepts in ``normalized_concepts_*``
     (skips companies not yet loaded).
  2. Fetches SEC filings (including ``10-K/A``, ``10-Q/A``, ``20-F/A`` amendments)
     sorted **oldest -> newest** by ``(filingDate, accessionNumber)``.
  3. Parses XBRL statements (primary + comparative prior-period columns) and
     calls ``persist_statement_bundle(..., allow_new_concepts=False,
     enable_restatements=True, only_if_restated=True)``.
  4. Writes **strictly** to existing ``(cik, concept_id, period)`` documents
     where a genuine restatement is detected — leaving unchanged values,
     hierarchies, and concepts 100% untouched.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId

from gotham.domain.periods.fiscal import FiscalYearCalculator, is_annual_form

logger = logging.getLogger(__name__)

_AMENDMENT_COMPANIONS = {
    "10-K": "10-K/A",
    "10-Q": "10-Q/A",
    "20-F": "20-F/A",
}


def company_exists_in_db(target_db: Any, cik: str) -> bool:
    if target_db is None or not cik:
        return False
    for col_name in ("normalized_concepts_quarterly", "normalized_concepts_annual"):
        if target_db[col_name].find_one({"cik": cik}, {"_id": 1}) is not None:
            return True
    return False


def expand_forms_with_amendments(forms: List[str]) -> List[str]:
    expanded: List[str] = []
    for ft in forms or []:
        if ft not in expanded:
            expanded.append(ft)
        comp = _AMENDMENT_COMPANIONS.get(ft)
        if comp and comp not in expanded:
            expanded.append(comp)
    return expanded


def backfill_restated_values_for_company(
    app: Any,
    cik: str,
    ticker: str = "",
) -> Dict[str, Any]:
    """Run deterministic restated-only backfill for one already-inserted company."""
    from gotham.domain.filings.validation.restatements import (
        filter_valid_comparative_slices,
    )
    from gotham.application.xbrl_ingest.q4 import auto_calculate_q4_for_fiscal_year

    target_db = app._norm_service.db_connection.target_db
    display = ticker or cik

    if not company_exists_in_db(target_db, cik):
        logger.info(
            "fill-restated: skipping %s (%s) — company not yet inserted in DB",
            display,
            cik,
        )
        return {
            "cik": cik,
            "ticker": display,
            "skipped": True,
            "reason": "company_not_in_db",
            "filings_scanned": 0,
            "restated_count": 0,
            "restatements": [],
        }

    company_data, filings_list = app.sec_client.get_company_submissions(
        cik, start_year=app.start_year, end_year=app.end_year
    )
    if not company_data:
        return {
            "cik": cik,
            "ticker": display,
            "skipped": True,
            "reason": "sec_submissions_unavailable",
            "filings_scanned": 0,
            "restated_count": 0,
            "restatements": [],
        }

    app.current_company_data = company_data
    company_doc = app.company_transformer.transform_company_data(company_data)
    app.current_company_doc = company_doc if isinstance(company_doc, dict) else {}
    conv = app._get_authoritative_fiscal_year_convention(company_data)
    if conv:
        app.current_company_doc["fiscal_year_convention"] = conv
        company_data["fiscal_year_convention"] = conv

    # Register full unfiltered SEC metadata (dates, primary docs, 8-K Item 4.02)
    # BEFORE fiscal-period filtering so prior-year accessions and 8-Ks are visible.
    all_filings_for_company = list(filings_list)
    if hasattr(app._norm_service, "register_filing_dates"):
        app._norm_service.register_filing_dates(
            {
                str(f["accessionNumber"]): str(f["filingDate"])[:10]
                for f in all_filings_for_company
                if f.get("accessionNumber") and f.get("filingDate")
            }
        )
    if hasattr(app._norm_service, "register_primary_documents"):
        app._norm_service.register_primary_documents(
            {
                str(f["accessionNumber"]): str(f["primaryDocument"])
                for f in all_filings_for_company
                if f.get("accessionNumber") and f.get("primaryDocument")
            }
        )
    if hasattr(app._norm_service, "register_item_402_filings"):
        # Pass raw SEC submissions (company_data) so 8-K Item 4.02 filings are
        # ALWAYS registered even when --form 10k-10q filters financial filings.
        app._norm_service.register_item_402_filings(
            cik, company_data or all_filings_for_company
        )

    if app.target_fiscal_year or app.target_fiscal_quarter:
        filings_list = app._filter_filings_by_fiscal_period(filings_list, company_data)

    allowed_forms = set(expand_forms_with_amendments(list(app.target_forms or [])))
    target_filings = [f for f in filings_list if f.get("form") in allowed_forms]

    if app.latest and target_filings:
        target_filings.sort(key=lambda f: f.get("filingDate", ""), reverse=True)
        target_filings = [target_filings[0]]
    else:
        # Chronological oldest -> newest so original filings anchor as_reported
        # before later comparative columns / amendments apply restatements.
        target_filings.sort(
            key=lambda f: (
                str(f.get("filingDate") or ""),
                str(f.get("accessionNumber") or ""),
            )
        )

    fye_code = app._get_authoritative_fiscal_year_end(company_data)
    fy_conv = app._get_authoritative_fiscal_year_convention(company_data)
    target_stmt = getattr(app, "target_statement", None)

    all_restatements: List[Dict[str, Any]] = []
    filings_scanned = 0

    from pathlib import Path
    import os
    from gotham.infrastructure.documents.mda import find_local_html, read_html_file
    from gotham.infrastructure.verification.sec_html_gate import (
        SecHtmlSignVerifier,
        SignVerificationError,
    )

    html_base = (
        getattr(app, "html_download_path", None)
        or os.getenv("SEC_HTML_DOWNLOAD_PATH")
        or str(Path.home() / "sec_html_filings")
    )

    for filing_info in target_filings:
        accession_number = filing_info.get("accessionNumber", "")
        form_type = filing_info.get("form", "UNKNOWN")
        filing_date = filing_info.get("filingDate") or filing_info.get("reportDate")

        # Locate or download the SEC HTML filing first so pre-iXBRL legacy
        # filings (without <ix:nonFraction> cells) are skipped cleanly and
        # SecHtmlSignVerifier is constructed only once per filing.
        html_file = find_local_html(
            accession_number, ticker=display, html_dir=html_base
        )
        if (
            html_file is None
            and getattr(app, "sec_client", None) is not None
            and html_base
        ):
            try:
                app.sec_client.download_html_filing(
                    cik,
                    accession_number,
                    filing_date or "2010-01-01",
                    html_base,
                    display,
                    reload=False,
                )
                html_file = find_local_html(
                    accession_number, ticker=display, html_dir=html_base
                )
            except Exception as dl_exc:
                logger.debug(
                    "fill-restated: HTML download failed for %s: %s",
                    accession_number,
                    dl_exc,
                )

        html_text = read_html_file(html_file, max_bytes=None) if html_file else None
        if not html_text or "nonfraction" not in html_text.lower():
            logger.info(
                "fill-restated: skipping %s (%s %s) — no inline-XBRL HTML cells available",
                accession_number,
                form_type,
                filing_date,
            )
            continue

        try:
            filing_verifier = SecHtmlSignVerifier(
                html_text, cik=cik, accession_number=accession_number
            )
        except SignVerificationError as ver_exc:
            logger.warning(
                "fill-restated: skipping %s (%s) — SEC HTML sign verifier rejected filing: %s",
                accession_number,
                form_type,
                ver_exc,
            )
            continue

        enriched = dict(company_data)
        if fye_code and filing_info.get("reportDate"):
            try:
                rd = datetime.strptime(str(filing_info["reportDate"])[:10], "%Y-%m-%d")
                fy, q = FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                    rd, fye_code, fiscal_year_convention=fy_conv
                )
                enriched["fiscal_year"] = fy
                enriched["fiscal_year_end_code"] = fye_code
                enriched["quarter"] = None if is_annual_form(form_type) else q
                enriched["fiscal_year_convention"] = fy_conv
            except Exception:
                pass

        statements_data = app.financial_processor.process_filing(
            filing_info, cik, enriched
        )
        if not statements_data or not statements_data.get("statements"):
            continue

        filings_scanned += 1
        filing_id = ObjectId()
        reporting_period = statements_data.get("reporting_period") or {}
        filing_doc_for_norm = {
            "_id": filing_id,
            "form_type": form_type,
            "accession_number": accession_number,
            "filing_date": filing_date,
        }

        for st_type, st_data in (statements_data.get("statements") or {}).items():
            if target_stmt and st_type != target_stmt:
                continue
            if not st_data:
                continue
            line_items = app._extract_line_items_from_hierarchy(st_data)
            if not app._validate_statement_has_data(line_items):
                continue
            primary_p_str = app._extract_primary_period_string(
                statements_data, line_items
            )
            stmt_doc = app.financial_transformer.transform_statement_data(
                line_items, filing_id, cik, st_type, reporting_period, primary_p_str
            )
            bundle = app._norm_service.normalize_statement_to_bundle(
                stmt_doc, filing_doc_for_norm, app.current_company_doc
            )
            if bundle is None:
                continue
            filter_valid_comparative_slices([bundle])
            try:
                app._norm_service.persist_statement_bundle(
                    bundle,
                    enforce_allowed_types=True,
                    allow_new_concepts=False,
                    enable_restatements=True,
                    only_if_restated=True,
                    source_html=html_text,
                    verifier=filing_verifier,
                )
            except ValueError as persist_exc:
                logger.debug(
                    "fill-restated: skipped unverified statement %s in %s: %s",
                    st_type,
                    accession_number,
                    persist_exc,
                )
                continue
            for r_item in getattr(app._norm_service, "last_restatements", None) or []:
                all_restatements.append(r_item)

    restated_cids_by_fy: Dict[int, set] = {}
    for r in all_restatements:
        if isinstance(r.get("fiscal_year"), int) and r.get("concept_id"):
            restated_cids_by_fy.setdefault(int(r["fiscal_year"]), set()).add(
                str(r["concept_id"])
            )
    restated_fys = sorted(restated_cids_by_fy.keys())
    for r_fy in restated_fys:
        try:
            auto_calculate_q4_for_fiscal_year(
                target_db,
                cik,
                r_fy,
                only_annual_concept_ids=restated_cids_by_fy[r_fy],
                only_existing=True,
            )
        except Exception as exc:
            logger.debug(
                "fill-restated: Q4 recalculation skipped for %s FY%s: %s",
                cik,
                r_fy,
                exc,
            )

    return {
        "cik": cik,
        "ticker": display,
        "skipped": False,
        "filings_scanned": filings_scanned,
        "restated_count": len(all_restatements),
        "restated_fiscal_years": restated_fys,
        "restatements": all_restatements,
    }
