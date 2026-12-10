"""``SECDataScraperApp``: processing one filing (by URL, guidance only, or full data) (D-145)."""

import time
from datetime import datetime
from typing import Dict, Optional

from gotham.infrastructure.sec.submissions import FOREIGN_ANNUAL_FORMS
from gotham.domain.periods.fiscal import is_annual_form
from gotham.infrastructure.observability.error_handling import (
    safe_processing_operation,
    validate_required_fields,
    log_operation_result,
)
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


class FilingRunMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: processing one filing (by URL, guidance only, or full data)."""

    def process_single_filing_from_url(self, cik: str, accession_number: str) -> bool:
        """
        Process a single filing given its CIK and accession number

        Args:
            cik: Company CIK identifier
            accession_number: Filing accession number

        Returns:
            bool: True if processing successful, False otherwise
        """
        # See process_company: attach the audit trail before the graph runs.
        self._ensure_audit()
        self._last_filing_skipped = False
        try:
            logger.info(
                f"Processing single filing: CIK {cik}, Accession {accession_number}"
            )

            # Fetch company data from SEC API
            self.progress.set_status("fetching company data")
            company_data, filings_list = self.sec_client.get_company_submissions(cik)
            if not company_data:
                logger.error(f"Failed to fetch company data for CIK: {cik}")
                return False

            # Store company data for use in financial processing
            self.current_company_data = company_data

            # Transform company doc for in-memory passing to normalization service
            company_doc = self.company_transformer.transform_company_data(company_data)
            self.current_company_doc = (
                company_doc if isinstance(company_doc, dict) else {}
            )
            conv = self._get_authoritative_fiscal_year_convention(company_data)
            if conv:
                self.current_company_doc["fiscal_year_convention"] = conv
                company_data["fiscal_year_convention"] = conv
                if self.db is not None and not self.guidance_only:
                    self.db.companies.update_one(
                        {"cik": {"$in": [cik, cik.lstrip("0")]}},
                        {"$set": {"fiscal_year_convention": conv}},
                    )
            logger.info(f"Company data ready for CIK: {cik}")

            # Find the specific filing in the filings list
            target_filing = None
            for filing in filings_list:
                if filing.get("accessionNumber") == accession_number:
                    target_filing = filing
                    break

            if not target_filing:
                # If not found in filings list, create a minimal filing info dict
                logger.warning(
                    f"Filing {accession_number} not found in company's filing list, creating minimal filing info"
                )
                target_filing = {
                    "accessionNumber": accession_number,
                    "form": "Unknown",  # Will be determined from XBRL if possible
                    "filingDate": datetime.now().strftime("%Y-%m-%d"),
                    "reportDate": None,
                    "cik": cik,
                }

            if (
                target_filing.get("form") in FOREIGN_ANNUAL_FORMS
                and not self.guidance_only
            ):
                if not self._record_foreign_annual_filing(cik, target_filing):
                    return False

            # Get ticker for logging
            ticker = self.sec_client.get_ticker_from_cik(cik) or f"CIK_{cik}"
            company_name = company_data.get("name", "Unknown")
            form_type_label = (target_filing or {}).get("form", "filing")
            # Store the resolved period so callers (e.g. worker_10kq) can use
            # it in summary messages without needing a separate DB query.
            self._last_report_date: str | None = (target_filing or {}).get(
                "reportDate"
            ) or None
            # Compute a human-readable fiscal period label: "FY 2026 Q1" or "FY 2026"
            try:
                from gotham.domain.periods.fiscal import FiscalYearCalculator as _FYC
                from datetime import datetime as _dt2

                _rd = self._last_report_date
                _fy_end = self._get_authoritative_fiscal_year_end(company_data)
                _fy_conv = self._get_authoritative_fiscal_year_convention(company_data)
                if _rd:
                    _rd_date = _dt2.strptime(_rd, "%Y-%m-%d")
                    _fy, _q = _FYC.calculate_fiscal_year_and_quarter(
                        _rd_date, _fy_end, fiscal_year_convention=_fy_conv
                    )
                    _form = (target_filing or {}).get("form", "")
                    self._last_period_label: str | None = (
                        f"FY {_fy}" if is_annual_form(_form) else f"FY {_fy} Q{_q}"
                    )
                else:
                    self._last_period_label = None
            except Exception:
                self._last_period_label = None

            # Accession/period deduplication.
            if self.guidance_only:
                if not self.reload and self._find_existing_guidance(
                    cik, accession_number
                ):
                    logger.info(
                        "Guidance for %s is already stored; skipping", accession_number
                    )
                    self.progress.status(
                        f"  [skip]  guidance already stored  {accession_number}"
                    )
                    return True
            else:
                # A 20-F/A is only considered already handled when that
                # amendment itself is present; an original 20-F for the same
                # year must not block the amendment.
                if not self.reload and self._find_existing_filing(cik, target_filing):
                    logger.info(
                        "Filing %s is already stored; skipping", accession_number
                    )
                    if self.html_download_path and accession_number:
                        filing_date_for_download = target_filing.get(
                            "filingDate", target_filing.get("reportDate", "2010-01-01")
                        )
                        self.sec_client.download_html_filing(
                            cik,
                            accession_number,
                            filing_date_for_download,
                            self.html_download_path,
                            ticker,
                            reload=self.reload,
                        )
                    return True

                # Guard: skip if this filing's period is already covered — same
                # logic as --latest in the CLI. Amendments are exempt: same report
                # date is expected, and they may revise the annual facts.
                if not self.reload:
                    report_date_str = target_filing.get("reportDate")
                    if report_date_str:
                        latest_stored = self.get_latest_filing_date(cik)
                        if latest_stored:
                            from datetime import datetime as _dt

                            report_dt = _dt.strptime(report_date_str, "%Y-%m-%d")
                            latest_dt = _dt.strptime(latest_stored, "%Y-%m-%d")
                            if report_dt <= latest_dt and str(
                                target_filing.get("form") or ""
                            ).upper() not in ("10-K/A", "10-Q/A", "20-F/A"):
                                logger.info(
                                    f"Filing {accession_number} period {report_date_str} "
                                    f"already covered (latest stored: {latest_stored}) — skipping"
                                )
                                self.progress.status(
                                    f"  [skip]  period {report_date_str} already stored"
                                    f"  (latest: {latest_stored})"
                                )
                                if self.html_download_path and accession_number:
                                    filing_date_for_download = target_filing.get(
                                        "filingDate",
                                        target_filing.get("reportDate", "2010-01-01"),
                                    )
                                    self.sec_client.download_html_filing(
                                        cik,
                                        accession_number,
                                        filing_date_for_download,
                                        self.html_download_path,
                                        ticker,
                                        reload=self.reload,
                                    )
                                return True

            logger.info(
                f"Processing filing {accession_number} for {company_name} ({ticker})"
            )
            self.progress.status(f"  [company]  {company_name}  ({ticker})")

            # Process the filing
            if self.guidance_only:
                self.progress.set_status(f"extracting guidance  {form_type_label}")
                success = self.process_filing_guidance_only(cik, target_filing)
            else:
                self.progress.set_status(f"parsing XBRL  {form_type_label}")
                success = self.process_filing_with_full_data(cik, target_filing)

            if success:
                logger.info(f"✅ Successfully processed filing {accession_number}")
            elif getattr(self, "_last_filing_skipped", False):
                logger.info(f"⏭️  Skipped filing {accession_number}")
            else:
                logger.error(f"❌ Failed to process filing {accession_number}")

            # Deaccumulate quarterly deltas and fill extraction gaps only
            # after a filing was actually saved (never in guidance-only mode).
            if success and not self.guidance_only:
                self.progress.set_status("company stage")
                self._run_company_agent_stage(cik, ticker)

            # Read period label from the DB (written by normalization service —
            # no calculation here, just reading what was stored).
            if not self.guidance_only:
                self._last_period_label: Optional[str] = self._get_latest_period_label(
                    cik
                )

            if success:
                _result_icon = "\u2713 processed"
            elif getattr(self, "_last_filing_skipped", False):
                _result_icon = "\u23ed skipped"
            else:
                _result_icon = "\u2717 failed"
            self.progress.status(f"  [result]  {_result_icon}  {accession_number}")
            return success

        except Exception as e:
            logger.error(
                f"Error processing filing {accession_number} for CIK {cik}: {e}"
            )
            import traceback

            traceback.print_exc()
            return False

    @safe_processing_operation("filing_processing", default_return=False)
    def process_filing_guidance_only(self, cik: str, filing_info: Dict) -> bool:
        """Extract and save forward-looking MD&A guidance only for a single filing.

        Skips XBRL extraction, normalization, hierarchy compilation, validation,
        and financial-statement persistence.
        """
        required_fields = ["accessionNumber", "form"]
        if not validate_required_fields(
            filing_info, required_fields, "process_filing_guidance_only"
        ):
            return False

        accession_number: str = filing_info["accessionNumber"]
        form_type: str = filing_info["form"]
        ticker = self.sec_client.get_ticker_from_cik(cik) or f"CIK_{cik}"
        if self.progress is not None:
            ticker = self.progress.label(cik, ticker)
        company_name = (
            (self.current_company_doc or {}).get("name")
            or (self.current_company_data or {}).get("name")
            or str(cik)
        )

        filing_date = filing_info.get("filingDate")
        report_period = filing_info.get("reportDate") or filing_date

        # Build reporting_period deterministically from SEC metadata (no XBRL needed)
        fiscal_year = None
        quarter_num = None
        period_type = "annual" if is_annual_form(form_type) else "quarterly"
        if report_period:
            try:
                from gotham.domain.periods.fiscal import FiscalYearCalculator

                fiscal_year_end = self._get_authoritative_fiscal_year_end(
                    self.current_company_data
                )
                fiscal_year_conv = self._get_authoritative_fiscal_year_convention(
                    self.current_company_data
                )
                report_end_date = datetime.strptime(str(report_period)[:10], "%Y-%m-%d")
                fiscal_year, quarter_num = (
                    FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                        report_end_date,
                        fiscal_year_end,
                        fiscal_year_convention=fiscal_year_conv,
                    )
                )
            except Exception as e:
                logger.debug(
                    f"Could not calculate fiscal period for guidance-only {accession_number}: {e}"
                )

        reporting_period = {
            "end_date": report_period,
            "period_type": period_type,
            "fiscal_year": fiscal_year,
            "quarter": None if period_type == "annual" else quarter_num,
        }

        period_label = self._format_filing_period(
            filing_info, self.current_company_data
        )
        self._ensure_audit()
        if self._presenter is not None:
            self._presenter.filing_header(
                {
                    "ticker": ticker,
                    "cik": cik,
                    "form_type": form_type,
                    "accession_number": accession_number,
                },
                period_label=period_label,
            )
        else:
            self.progress.status(
                f"  [guidance] {period_label:<12} {form_type} {accession_number} extracting"
            )

        # Ensure HTML filing is cached locally when html_download_path is enabled
        if self.html_download_path:
            filing_date_for_download = filing_date or report_period or "2010-01-01"
            self.sec_client.download_html_filing(
                cik,
                accession_number,
                filing_date_for_download,
                self.html_download_path,
                ticker,
                reload=self.reload,
            )

        try:
            from gotham.application.filings.state import new_state
            from gotham.harness.tracing.hooks import set_detail_callback

            agent_state = new_state(
                cik=cik,
                ticker=ticker,
                company_name=company_name,
                form_type=form_type,
                accession_number=accession_number,
                filing_doc={
                    "form_type": form_type,
                    "accession_number": accession_number,
                },
                company_doc=self.current_company_doc
                or {"cik": cik, "name": company_name},
                filing_date=filing_date or report_period,
                sec_client=self.sec_client,
            )
            agent_state["reporting_period"] = reporting_period
            if self.html_download_path:
                agent_state["html_dir"] = self.html_download_path

            self.progress.set_status(f"{ticker:<6} guidance agent...")
            set_detail_callback(
                # Agent notes go to the filing bar's step, not the company bar.
                getattr(getattr(self, "_presenter", None), "detail_callback", None)
            )
            try:
                final_state = self._build_guidance_only_agent_graph().invoke(
                    agent_state
                )
            finally:
                set_detail_callback(None)

            extract_info = final_state.get("guidance_extract") or {}
            save_info = final_state.get("guidance_save") or {}
            extract_status = extract_info.get("status")
            save_status = save_info.get("status")
            n_records = len(final_state.get("guidance_records") or [])

            if extract_status in ("error", "no_period") or save_status == "failed":
                reason = (
                    extract_info.get("error")
                    or save_info.get("error")
                    or extract_status
                    or save_status
                )
                logger.warning(
                    f"⚠️  Guidance-only failed for {accession_number}: {reason}"
                )
                return False

            logger.info(
                f"✅ Guidance-only complete for {accession_number}: "
                f"extract={extract_status}, records={n_records}, save={save_status}"
            )
            return True
        except Exception as exc:
            logger.warning(
                f"⚠️  Guidance-only failed for {accession_number}: {exc}", exc_info=True
            )
            return False

    def _transient_failure_reason(self) -> Optional[str]:
        """Why the last filing failed when a later try can fix it (SEC did not
        answer, the filing page was not downloaded), else ``None``."""
        outcome = str(getattr(self.financial_processor, "last_outcome", "") or "")
        if outcome in ("xbrl_unreachable", "xbrl_load_failed"):
            return "the SEC did not answer (the XBRL could not be downloaded)"
        agent = getattr(self, "_last_agent_outcome", None) or {}
        if "could not be downloaded" in str(agent.get("reason") or ""):
            return "the filing page could not be downloaded from the SEC"
        return None

    def process_filing_with_full_data(self, cik: str, filing_info: Dict) -> bool:
        """
        Process a filing with full data (online mode).

        Args:
            cik: Company CIK identifier
            filing_info: Complete filing information

        Returns:
            bool: True if processing successful, False otherwise
        """
        self._last_filing_transient = None
        # Validate required fields
        required_fields = ["accessionNumber", "form"]
        if not validate_required_fields(
            filing_info, required_fields, "process_filing_with_full_data"
        ):
            return False

        accession_number: str = filing_info[
            "accessionNumber"
        ]  # Type assertion after validation
        form_type: str = filing_info["form"]  # Type assertion after validation
        filing_type = "online"

        # Get ticker for failure logging (always ensure it's a string)
        ticker = self.sec_client.get_ticker_from_cik(cik) or f"CIK_{cik}"

        # Extract period information for logging
        filing_date = filing_info.get("filingDate")
        report_period = filing_info.get("reportDate")

        # Calculate fiscal year and quarter if possible
        fiscal_year = None
        fiscal_quarter = None
        if self.current_company_data:
            try:
                from gotham.domain.periods.fiscal import FiscalYearCalculator

                fiscal_year_end = self._get_authoritative_fiscal_year_end(
                    self.current_company_data
                )
                fiscal_year_conv = self._get_authoritative_fiscal_year_convention(
                    self.current_company_data
                )
                if report_period:
                    report_end_date = datetime.strptime(report_period, "%Y-%m-%d")
                    fiscal_year, quarter_num = (
                        FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                            report_end_date,
                            fiscal_year_end,
                            fiscal_year_convention=fiscal_year_conv,
                        )
                    )
                    fiscal_quarter = (
                        None
                        if is_annual_form(form_type)
                        else (f"Q{quarter_num}" if quarter_num else None)
                    )
            except Exception as e:
                logger.debug(f"Could not calculate fiscal period: {e}")

        logger.info(f"Processing online filing {accession_number} for CIK: {cik}")
        period_label = self._format_filing_period(
            filing_info, self.current_company_data
        )
        # Header for this filing's step list (the agent narrates the steps).
        self._ensure_audit()
        if self._presenter is not None:
            self._presenter.filing_header(
                {
                    "ticker": ticker,
                    "cik": cik,
                    "form_type": form_type,
                    "accession_number": accession_number,
                },
                period_label=period_label,
            )
        else:  # narration disabled -> keep the plain header
            self.progress.status(
                f"  [filing] {period_label:<12} {form_type} {accession_number} extracting"
            )
        filing_started_at = time.perf_counter()

        # Build SEC URL
        sec_url = self._build_sec_url(cik, accession_number)

        # Download HTML filing if requested
        if self.html_download_path:
            filing_date_for_download = filing_info.get(
                "filingDate", filing_info.get("reportDate", "2010-01-01")
            )
            self.sec_client.download_html_filing(
                cik,
                accession_number,
                filing_date_for_download,
                self.html_download_path,
                ticker,
                reload=self.reload,
            )

        # Generate a stable filing_id from the accession number (no DB write)
        filing_id = self._make_filing_id(accession_number)

        # Process financial statements (online only)
        self._last_filing_skipped = False
        statements_processed = self.process_financial_statements_enhanced(
            cik, accession_number, filing_id, filing_info
        )

        url_info = f" - URL: {sec_url}" if sec_url else ""

        # Determine if processing was successful
        if statements_processed > 0:
            log_operation_result(
                f"{filing_type.capitalize()} filing {accession_number}{url_info}",
                True,
                f"Statements: {statements_processed}",
            )
            return True
        else:
            if getattr(self, "_amendment_without_statements", False):
                self._last_filing_skipped = True
                logger.info(
                    "⏭️  Skipped amendment %s: no financial statements",
                    accession_number,
                )
                return False
            outcome = getattr(self, "_last_agent_outcome", None) or {}
            if outcome.get("status") == "skipped" and "no inline XBRL" in str(
                outcome.get("reason") or ""
            ):
                self._last_filing_skipped = True
                logger.info(
                    "⏭️  Skipped online filing %s: %s",
                    accession_number,
                    outcome.get("reason"),
                )
                return False
            failure_reason = self._determine_filing_failure_reason(
                cik, accession_number, filing_id
            )

            log_operation_result(
                f"{filing_type.capitalize()} filing {accession_number}{url_info}",
                False,
                failure_reason,
            )
            # Log failure (disabled to avoid clutter)
            try:
                self.failure_logger.log_filing_failure(
                    ticker,
                    cik,
                    accession_number,
                    form_type,
                    failure_reason=failure_reason,
                    filing_date=filing_date,
                    fiscal_year=fiscal_year,
                    fiscal_quarter=fiscal_quarter,
                    report_period=report_period,
                    additional_info={"url": sec_url} if sec_url else None,
                )
            except AttributeError:
                pass  # failure_logger disabled
            self._last_filing_transient = self._transient_failure_reason()
            return False

    def _determine_filing_failure_reason(
        self, cik: str, accession_number: str, filing_id
    ) -> str:
        """
        Determine the specific reason why a filing failed to extract data

        Args:
            cik: Company CIK
            accession_number: Filing accession number
            filing_id: MongoDB filing ID

        Returns:
            str: Detailed failure reason
        """
        # In the merged pipeline the agent is the writer, so the reason is
        # either the agent's own decision (validation refused the write) or an
        # XBRL parse failure when the agent never produced a decision.
        outcome = getattr(self, "_last_agent_outcome", None) or {}
        action = outcome.get("action")
        if action in ("skip", "write_partial"):
            detail = outcome.get("reason") or "validation refused the write"
            return (
                f"Filing agent decided NOT to write ({action} by "
                f"{outcome.get('decided_by') or 'policy'}): {detail}"
                f" [{outcome.get('blocking_findings', 0)} blocking finding(s)]"
            )
        if outcome.get("status") == "failed" and outcome.get("reason"):
            return f"Filing agent failed: {outcome['reason']}"
        return "No financial statements extracted from XBRL data (parsing failed or no recognized statement types found)"
