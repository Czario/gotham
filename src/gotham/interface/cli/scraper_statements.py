"""``SECDataScraperApp``: extracting and preparing the statements of one filing (D-145)."""

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from gotham.domain.concepts.aliases import INCOME_STATEMENT_MARKERS
from gotham.domain.periods.fiscal import is_annual_form
from gotham.domain.statements.components import note_parent
from gotham.infrastructure.observability.error_handling import (
    format_filing_log_message,
)
import logging

from gotham.harness.tracing.hooks import report_source
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


_XBRL_FAILURE_TEXT = {
    "xbrl_unreachable": "SEC filing index could not be read",
    "xbrl_load_failed": "XBRL could not be downloaded or parsed",
    "no_statements": "XBRL loaded but no financial statements were found",
    "error": "XBRL processing failed",
}


def _statement_summary(statements_data: Dict) -> str:
    """``3 statement(s): income 19, balancesheet 31, cashflow 33 lines``."""
    statements = (statements_data or {}).get("statements") or {}
    parts = []
    for name, data in statements.items():
        items = data if isinstance(data, list) else (data or {}).get("data") or []
        parts.append(f"{name} {len(items)}" if items else str(name))
    return f"{len(statements)} statement(s): {', '.join(parts)} lines"


class StatementMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: extracting and preparing the statements of one filing."""

    def process_financial_statements_enhanced(
        self, cik: str, accession_number: str, filing_id, filing_info: Dict
    ) -> int:
        """
        Process financial statements for an online SEC filing.

        Args:
            cik: Company CIK identifier
            accession_number: SEC accession number
            filing_id: MongoDB ObjectId of the filing document
            filing_info: Complete filing information

        Returns:
            int: Number of statements processed (0 if failed)
        """
        try:
            form_type = filing_info.get("form", filing_info.get("form_type", "filing"))
            period_label = self._format_filing_period(
                filing_info, self.current_company_data
            )

            company_info_enriched = self._enrich_company_info(
                filing_info, accession_number, form_type
            )
            statements_data = self._extract_statements(
                cik, accession_number, filing_info, company_info_enriched
            )

            if not statements_data:
                logger.warning(
                    f"Financial processor returned None for online filing {accession_number}"
                )
                return 0

            if "statements" not in statements_data:
                logger.warning(
                    f"No 'statements' key in processed data for online filing {accession_number}"
                )
                return 0

            # Extract and transform every statement first. In reload mode,
            # existing rows are deleted only after this phase succeeds and
            # immediately before the replacement statements are saved.
            prepared_statements = self._prepare_statements(
                cik, accession_number, filing_id, statements_data
            )
            if not prepared_statements:
                target_stmt = getattr(self, "target_statement", None)
                stmt_note = f" for statement '{target_stmt}'" if target_stmt else ""
                self.progress.status(
                    f"  [xbrl]  {period_label:<12} {form_type} {accession_number} "
                    f"0 statement(s) extracted{stmt_note}"
                )
                return 0

            # Extraction is complete.  The --reload delete is DEFERRED: it is
            # handed to the agent as a pre-write hook so it only runs once the
            # agent has decided to write.  Deleting here would destroy existing
            # rows whenever the agent decides to skip the filing.
            return self._write_through_filing_agent(
                cik,
                accession_number,
                filing_id,
                filing_info,
                statements_data,
                prepared_statements,
            )

        except Exception as e:
            import traceback

            traceback_str = traceback.format_exc()
            logger.error(
                f"Error processing financial statements for online filing {accession_number}: {e}\n{traceback_str}"
            )
            return 0

    def _enrich_company_info(
        self, filing_info: Dict, accession_number: str, form_type: str
    ) -> Dict:
        """Company data plus the fiscal period of this filing, for the XBRL parser."""
        company_info_enriched = self.current_company_data or {}

        # Calculate fiscal year and quarter for this filing to pass to XBRL parser
        if company_info_enriched and filing_info:
            fiscal_year_end_code = self._get_authoritative_fiscal_year_end(
                company_info_enriched
            )
            fiscal_year_conv = self._get_authoritative_fiscal_year_convention(
                company_info_enriched
            )
            if fiscal_year_end_code and "reportDate" in filing_info:
                try:
                    from gotham.domain.periods.fiscal import FiscalYearCalculator

                    report_end_date = filing_info["reportDate"]
                    if isinstance(report_end_date, str):
                        report_end_date = datetime.strptime(report_end_date, "%Y-%m-%d")

                    fiscal_year, quarter = (
                        FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                            report_end_date,
                            fiscal_year_end_code,
                            fiscal_year_convention=fiscal_year_conv,
                        )
                    )

                    # Add to company info dict for XBRL parser to use in period validation
                    company_info_enriched = company_info_enriched.copy()
                    company_info_enriched["fiscal_year"] = fiscal_year
                    company_info_enriched["fiscal_year_end_code"] = fiscal_year_end_code
                    company_info_enriched["quarter"] = (
                        None if is_annual_form(form_type) else quarter
                    )
                    company_info_enriched["fiscal_year_convention"] = fiscal_year_conv
                except Exception as e:
                    logger.debug(
                        f"Could not enrich company info with fiscal year for {accession_number}: {e}"
                    )
        return company_info_enriched

    def _ensure_filing_html(
        self, cik: str, accession_number: str, filing_info: Dict
    ) -> Optional[Path]:
        """Path of the filing's ``.htm``, downloaded from EDGAR when it is not on
        disk (EDGAR always serves it; a worker usually has no local copy).
        ``None`` only when the download failed."""
        from gotham.infrastructure.documents.mda import find_local_html

        if not accession_number:
            return None
        _tkr = self.sec_client.get_ticker_from_cik(cik) or str(cik)
        _hdir = (
            self.html_download_path
            or os.getenv("SEC_HTML_DOWNLOAD_PATH")
            or str(Path.home() / "sec_html_filings")
        )
        _found = find_local_html(str(accession_number), ticker=_tkr, html_dir=_hdir)
        if _found:
            return Path(_found)
        try:
            self.sec_client.download_html_filing(
                cik,
                accession_number,
                str(
                    filing_info.get("filingDate")
                    or filing_info.get("reportDate")
                    or "2010-01-01"
                )[:10],
                _hdir,
                _tkr,
                reload=False,
            )
        except Exception as exc:  # noqa: BLE001 - reported by the caller
            logger.warning(
                "filing HTML download failed for %s: %s", accession_number, exc
            )
        _found = find_local_html(str(accession_number), ticker=_tkr, html_dir=_hdir)
        return Path(_found) if _found else None

    def _extract_statements(
        self,
        cik: str,
        accession_number: str,
        filing_info: Dict,
        company_info_enriched: Dict,
    ) -> Any:
        """XBRL extraction, falling back to the HTML agent; reports the step."""
        self._amendment_without_statements = False
        # the page every later step reads and checks values against
        try:
            self._ensure_filing_html(cik, accession_number, filing_info)
        except Exception as exc:  # noqa: BLE001 - persist reports a missing page
            logger.warning("filing HTML not fetched for %s: %s", accession_number, exc)
        self.progress.set_status("downloading / parsing XBRL")
        _extract_t0 = time.perf_counter()
        statements_data = self.financial_processor.process_filing(
            filing_info, cik, company_info_enriched
        )
        _extract_source = "XBRL"
        outcome = str(getattr(self.financial_processor, "last_outcome", "") or "")
        _failure = ""
        if not statements_data or not statements_data.get("statements"):
            if outcome == "no_xbrl":
                # EDGAR has no XBRL for this filing: read the HTML instead.
                report_source(
                    f"{accession_number}: no XBRL on EDGAR for this filing - "
                    "reading the statements from the filing HTML with the "
                    "extraction agent (values are not SEC-tagged; each is "
                    "checked against the HTML tables and saved unverified "
                    "if it does not match)",
                    level=logging.WARNING,
                )
                from_html = self._extract_statements_from_html(
                    cik, accession_number, filing_info, company_info_enriched
                )
                if from_html:
                    statements_data = from_html
                    _extract_source = "HTML (no XBRL on EDGAR)"
                    report_source(
                        f"{accession_number}: HTML extraction read "
                        f"{_statement_summary(from_html)}"
                    )
                else:
                    _failure = "no XBRL on EDGAR and no statements found in the HTML"
                    report_source(
                        f"{accession_number}: {_failure} - filing not saved",
                        level=logging.ERROR,
                    )
            elif outcome == "no_statements" and str(
                filing_info.get("form") or filing_info.get("form_type") or ""
            ).upper().endswith("/A"):
                # D-176: an amendment can be Part III or exhibits only. It has
                # no statements to save; that is a skip, not a failure.
                self._amendment_without_statements = True
                report_source(
                    f"{accession_number}: amendment has no financial "
                    "statements (for example Part III only) - nothing to save",
                )
                statements_data = None
            else:
                # The XBRL exists but did not load (network, parse): an
                # LLM read of the HTML would replace SEC's tagged facts with
                # unverifiable values, so the filing fails instead (D-166).
                _failure = _XBRL_FAILURE_TEXT.get(outcome, "XBRL could not be loaded")
                report_source(
                    f"{accession_number}: {_failure} ({outcome or 'unknown'}) - "
                    "not reading the HTML instead; filing not saved, a rerun "
                    "retries the XBRL",
                    level=logging.ERROR,
                )
                statements_data = None
        else:
            report_source(
                f"{accession_number}: XBRL found - read "
                f"{_statement_summary(statements_data)} from SEC's tagged data"
            )

        _extract_ms = (time.perf_counter() - _extract_t0) * 1000
        if self._presenter is not None:
            n_statements = len((statements_data or {}).get("statements") or {})
            self._presenter.step(
                "extract",
                (
                    f"{n_statements} statement table(s) parsed from {_extract_source}"
                    if statements_data
                    else (_failure or "no XBRL or HTML statements found")
                ),
                ok=bool(statements_data),
                duration_ms=_extract_ms,
            )
        return statements_data

    def _extract_statements_from_html(
        self,
        cik: str,
        accession_number: str,
        filing_info: Dict,
        company_info_enriched: Dict,
    ) -> Optional[Dict]:
        """Statements read from the filing HTML by the agent, or None."""
        try:
            from gotham.infrastructure.documents.mda import read_html_file
            from gotham.application.filings.agents.html_extract.agent import (
                extract_statements_from_html_agent,
            )
            from gotham.infrastructure.xbrl.sec_data_extractors import (
                extract_period_info_from_sec_api,
            )

            _tkr = self.sec_client.get_ticker_from_cik(cik) or str(cik)
            _local_html = self._ensure_filing_html(
                cik, str(accession_number or ""), filing_info
            )
            _html_txt = read_html_file(_local_html) if _local_html else None
            if _html_txt:
                self.progress.set_status("extracting statements from HTML...")
                _rp = extract_period_info_from_sec_api(
                    filing_info, company_info_enriched
                )
                _agent_stmts = extract_statements_from_html_agent(
                    html_text=_html_txt,
                    accession_number=str(accession_number or ""),
                    ticker=_tkr,
                    reporting_period=_rp,
                    cik=str(cik or ""),
                    form_type=filing_info.get("form") or filing_info.get("formType"),
                    norm_service=getattr(self, "_norm_service", None),
                    no_new_concept=getattr(self, "no_new_concept", False),
                )
                if _agent_stmts:
                    return {
                        "statements": _agent_stmts,
                        "reporting_period": _rp,
                        "html_content": _html_txt,
                        "filing_info": filing_info,
                    }
        except Exception as _html_exc:
            logger.warning(
                f"HTML agent fallback failed for {accession_number}: {_html_exc}"
            )
        return None

    def _prepare_statements(
        self, cik: str, accession_number: str, filing_id, statements_data: Dict
    ) -> List:
        """Transform every statement with real values into ``(type, document)``;
        nothing is written here."""
        prepared_statements = []
        statements = statements_data["statements"]
        reporting_period = statements_data.get("reporting_period", {})

        target_stmt = getattr(self, "target_statement", None)
        for statement_type, statement_data in statements.items():
            if target_stmt and statement_type != target_stmt:
                logger.debug(
                    f"Skipping {statement_type} (target statement is {target_stmt})"
                )
                continue
            if statement_data:
                # Extract line items from the statement hierarchy structure
                # statement_data is a dict with {'hierarchy': [root_item], ...}
                # We need to flatten the tree to a list for validation
                self.progress.set_status(f"extracting  {statement_type}")
                logger.info(f"📊 Processing {statement_type}...")
                logger.debug(f"   statement_data type: {type(statement_data)}")
                if isinstance(statement_data, dict):
                    logger.debug(
                        f"   statement_data keys: {list(statement_data.keys())}"
                    )
                elif isinstance(statement_data, list):
                    logger.debug(f"   statement_data length: {len(statement_data)}")
                    if statement_data:
                        logger.debug(f"   First item type: {type(statement_data[0])}")
                        if isinstance(statement_data[0], dict):
                            logger.debug(
                                f"   First item keys: {list(statement_data[0].keys())}"
                            )

                line_items = self._extract_line_items_from_hierarchy(statement_data)
                logger.info(f"   Extracted {len(line_items)} line items")

                # Validate that the statement has actual data (not just abstract items)
                has_actual_data = self._validate_statement_has_data(line_items)
                logger.info(f"   Validation result: {has_actual_data}")

                if not has_actual_data:
                    logger.warning(
                        f"⚠️  {statement_type} has no actual data values (only abstract/structural items), skipping"
                    )
                    continue

                # Content quality check for income_statement: warn if no revenue/profit concepts found.
                # This indicates a classification error (e.g., CI statement used as income_statement).
                if statement_type == "income":
                    _revenue_markers = INCOME_STATEMENT_MARKERS
                    concepts_in_stmt = {
                        item.get("concept", "")
                        for item in line_items
                        if item.get("value") is not None
                    }
                    has_revenue_concept = any(
                        any(marker in c for marker in _revenue_markers)
                        for c in concepts_in_stmt
                    )
                    if not has_revenue_concept and len(line_items) < 20:
                        logger.warning(
                            f"⚠️  income_statement for {cik} ({accession_number}) has {len(line_items)} items "
                            f"but no revenue/gross-profit/operating-income concepts — likely a misclassified "
                            f"comprehensive-income statement. Consider re-running with --reload after updating "
                            f"the XBRL classifier."
                        )

                # Extract primary period from statement data for enhanced transformations
                primary_period_string = self._extract_primary_period_string(
                    statements_data, line_items
                )
                logger.debug(f"   Primary period: {primary_period_string}")

                # Transform financial statement data - pass the line items list instead of the raw statement_data dict
                logger.debug(f"   Transforming {statement_type}...")
                statement_doc = self.financial_transformer.transform_statement_data(
                    line_items,
                    filing_id,
                    cik,
                    statement_type,
                    reporting_period,
                    primary_period_string,
                )
                logger.debug("   Transformation complete")

                # Keep the transformed statement in memory. No database
                # writes happen during extraction/transformation.
                prepared_statements.append((statement_type, statement_doc))
        return prepared_statements

    def _extract_primary_period_string(
        self, statements_data: Dict, statement_data: List
    ) -> Optional[str]:
        """Extract primary period string from statement data"""
        primary_period_string = None
        arelle_data = statements_data.get("arelle_data", {})

        if arelle_data and "filing_info" in arelle_data:
            primary_period_info = arelle_data["filing_info"].get(
                "primary_period_info", {}
            )
            primary_period_string = primary_period_info.get(
                "duration_period"
            ) or primary_period_info.get("instant_period")

        # If no period found in arelle_data, try to extract from first statement item
        if not primary_period_string and statement_data:
            for item in statement_data:
                if item.get("period"):
                    primary_period_string = item["period"]
                    break

        return primary_period_string

    def _log_period_information(self, statement_type: str, reporting_period: Dict):
        """Log period information for processed statements"""
        log_message = format_filing_log_message(statement_type, reporting_period)
        logger.info(log_message)

    def _extract_line_items_from_hierarchy(self, statement_data) -> List[Dict]:
        """
        Extract line items from the statement hierarchy structure.

        The extractor can return statements in two formats:
        1. Dict with hierarchy: {'role_uri': '...', 'hierarchy': [root_FinancialLineItem], ...}
        2. List of items directly: [item1, item2, ...]

        We need to flatten the tree to a list of dict items.

        Args:
            statement_data: Statement dict with hierarchy structure OR list of items

        Returns:
            List of line item dicts
        """
        from gotham.infrastructure.xbrl.parser import FinancialLineItem

        line_items = []

        # Handle case where statement_data is already a list
        if isinstance(statement_data, list):
            # Statement data is already in list format
            for item in statement_data:
                if isinstance(item, dict):
                    line_items.append(item)
                elif isinstance(item, FinancialLineItem):
                    item_dict = {
                        "label": item.label,
                        "value": item.value,
                        "abstract": item.abstract,
                        "concept_name": item.concept_name,
                        "source_concept": item.concept_name,
                        "context_id": item.context_id,
                        "fact_id": getattr(item, "fact_id", None),
                        "unit": item.unit_id,
                        "period": item.period,
                        "dimensional_facts": item.all_dimensional_facts,
                        "comparative_facts": list(
                            getattr(item, "comparative_facts", None) or []
                        ),
                        "comparative_dimensional_facts": list(
                            getattr(item, "comparative_dimensional_facts", None) or []
                        ),
                        "level": getattr(item, "level", 0),
                        "preferred_label_role": getattr(
                            item, "preferred_label_role", None
                        ),
                        "parent_concept": getattr(item, "parent_concept", None),
                        "sec_parent_concept": getattr(item, "sec_parent_concept", None),
                        "note_parent": note_parent(getattr(item, "calculations", None)),
                        "reading_order": getattr(item, "reading_order", None),
                        "calculation_weight": getattr(item, "calculation_weight", None),
                        "balance_type": getattr(item, "balance_type", None),
                    }
                    line_items.append(item_dict)
            return line_items

        # Handle case where statement_data is a dict with hierarchy
        if not isinstance(statement_data, dict):
            return line_items

        # Get the hierarchy list
        hierarchy = statement_data.get("hierarchy", [])
        if not hierarchy:
            return line_items

        # The hierarchy contains FinancialLineItem objects
        # Recursively flatten the tree
        def flatten_item(item):
            # Convert FinancialLineItem to dict if needed
            if isinstance(item, FinancialLineItem):
                item_dict = {
                    "label": item.label,
                    "value": item.value,
                    "abstract": item.abstract,
                    "concept_name": item.concept_name,
                    "source_concept": item.concept_name,
                    "context_id": item.context_id,
                    "fact_id": getattr(item, "fact_id", None),
                    "unit": item.unit_id,
                    "period": item.period,
                    "dimensional_facts": item.all_dimensional_facts,
                    "comparative_facts": list(
                        getattr(item, "comparative_facts", None) or []
                    ),
                    "comparative_dimensional_facts": list(
                        getattr(item, "comparative_dimensional_facts", None) or []
                    ),
                    "level": getattr(item, "level", 0),
                    "preferred_label_role": getattr(item, "preferred_label_role", None),
                    "parent_concept": getattr(item, "parent_concept", None),
                    "sec_parent_concept": getattr(item, "sec_parent_concept", None),
                    "note_parent": note_parent(getattr(item, "calculations", None)),
                    "reading_order": getattr(item, "reading_order", None),
                    "calculation_weight": getattr(item, "calculation_weight", None),
                    "balance_type": getattr(item, "balance_type", None),
                }
                line_items.append(item_dict)

                # Recursively process children
                if hasattr(item, "children") and item.children:
                    for child in item.children:
                        flatten_item(child)
            elif isinstance(item, dict):
                line_items.append(item)

        # Flatten all items in hierarchy
        for item in hierarchy:
            flatten_item(item)

        return line_items

    def _validate_statement_has_data(self, statement_data: List[Dict]) -> bool:
        """
        Validate that a statement has actual data values, not just abstract/structural items

        Args:
            statement_data: List of statement line items

        Returns:
            bool: True if statement has actual data, False if only abstract items
        """
        if not statement_data:
            logger.debug("Validation: Empty statement_data")
            return False

        logger.debug(f"Validation: Checking {len(statement_data)} items")
        logger.debug(
            f"Validation: First item keys: {list(statement_data[0].keys()) if statement_data else 'N/A'}"
        )

        # Check if there are any items with actual values (not None and not abstract)
        has_values = False
        items_checked = 0
        for item in statement_data:
            items_checked += 1
            # Skip abstract items
            if item.get("abstract", False):
                continue

            # Check if item has a non-null value
            value = item.get("value")
            if value is not None:
                has_values = True
                logger.debug(
                    f"Validation: Found value in item {items_checked}: {item.get('label', 'N/A')}"
                )
                break

        # Also check if we have any dimensional facts with values
        if not has_values:
            logger.debug(
                "Validation: No direct values found, checking dimensional facts..."
            )
            for item in statement_data:
                dimensional_facts = item.get("dimensional_facts", [])
                if dimensional_facts:
                    for fact in dimensional_facts:
                        if fact.get("value") is not None:
                            has_values = True
                            logger.debug("Validation: Found value in dimensional fact")
                            break
                if has_values:
                    break

        logger.debug(f"Validation result: {has_values}")
        return has_values
