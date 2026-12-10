"""``SECDataScraperApp``: processing one company or a list of companies (D-145)."""

import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from gotham.infrastructure.sec.submissions import FOREIGN_ANNUAL_FORMS
from gotham.interface.cli.progress_ui import (
    ProcessingSummary,
)
from gotham.domain.forms import (
    DEFAULT_XBRL_FORMS,
)
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


class CompanyRunMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: processing one company or a list of companies."""

    def _record_foreign_annual_filing(self, cik: str, filing: Dict[str, Any]) -> bool:
        """Idempotently retain SEC metadata for each 20-F/20-F/A accession."""
        form_type = str(filing.get("form") or filing.get("form_type") or "").upper()
        if form_type not in FOREIGN_ANNUAL_FORMS:
            return True

        accession = filing.get("accessionNumber") or filing.get("accession_number")
        if not accession:
            logger.error("Cannot record foreign annual filing without accession number")
            return False

        try:
            if not getattr(self, "_foreign_filing_collection_ready", False):
                from gotham.infrastructure.config.mongodb import (
                    ensure_filing_metadata_collection,
                )

                ensure_filing_metadata_collection(self.db)
                self._foreign_filing_collection_ready = True

            cik_value = str(cik).strip()
            if cik_value.isdigit():
                cik_value = cik_value.zfill(10)
            filing_record = self.filing_transformer.transform_filing_data(
                filing, cik_value
            )
            created_at = filing_record.pop("created_at", datetime.utcnow())
            report_date = filing.get("reportDate") or filing.get("report_date")
            try:
                filing_record["report_date"] = (
                    datetime.strptime(str(report_date)[:10], "%Y-%m-%d")
                    if report_date
                    else None
                )
            except (TypeError, ValueError):
                filing_record["report_date"] = None
            filing_record.update(
                {
                    "primary_document": filing.get("primaryDocument"),
                    "primary_doc_description": filing.get("primaryDocDescription"),
                    "is_xbrl": self._normalize_sec_boolean(filing.get("isXBRL")),
                    "updated_at": datetime.utcnow(),
                }
            )

            self.db["filings"].update_one(
                {"cik": cik_value, "accession_number": str(accession)},
                {
                    "$set": filing_record,
                    "$setOnInsert": {
                        "_id": self._make_filing_id(str(accession)),
                        "created_at": created_at,
                    },
                },
                upsert=True,
            )
            return True
        except Exception as exc:  # noqa: BLE001 — filing provenance is required
            logger.exception(
                "Failed to persist SEC filing metadata for %s/%s: %s",
                cik,
                accession,
                exc,
            )
            return False

    def process_company(
        self, cik: str, summary: Optional["ProcessingSummary"] = None
    ) -> Dict:
        company_start_time = time.time()
        # Attach the JSONL audit trail before any graph runs, so filing-graph
        # node/tool events are captured too (not just the company stage).
        self._ensure_audit()

        try:
            # Determine the start date for processing
            # --latest mode: fetch from start_year, then pick the most recent
            # supported annual or quarterly filing (including foreign 20-Fs).
            # Normal mode: fetch from start_year onwards
            range_desc = f"from {self.start_year}" + (
                f" to {self.end_year}" if self.end_year else " onwards"
            )
            logger.info(f"Processing company CIK: {cik} (filings {range_desc})")
            effective_start_year = self.start_year

            # Step 1: Fetch company information from SEC API
            # Show 'fetching' in the progress bar during the network call (can take several seconds)
            _label_hint = self.progress.label(cik, cik)
            self.progress.set_status(f"{_label_hint:<6} fetching filings...")
            filings_list = []  # Initialize to avoid unbound variable
            if self.reload:
                logger.info(f"🔄 RELOAD mode: refreshing data for CIK: {cik}")
                target_stmt = getattr(self, "target_statement", None)
                if self.target_fiscal_year or self.target_fiscal_quarter or target_stmt:
                    period_str = (
                        f"FY{self.target_fiscal_year} {self.target_fiscal_quarter or 'complete'}"
                        if self.target_fiscal_year
                        else "all periods"
                    )
                    stmt_str = f" [{target_stmt}]" if target_stmt else ""
                    logger.info(
                        f"🎯 Will reload specific period: {period_str}{stmt_str}"
                    )
            _fetch_t0 = time.perf_counter()
            company_data, filings_list = self.sec_client.get_company_submissions(
                cik, start_year=effective_start_year, end_year=self.end_year
            )
            _fetch_ms = (time.perf_counter() - _fetch_t0) * 1000
            if not company_data:
                error_msg = f"Failed to fetch company data for CIK: {cik}"
                logger.error(error_msg)
                return False
            self.current_company_data = company_data
            # Company-level step: which filings SEC returned for this window.
            if self._presenter is not None:
                self._presenter.step(
                    "fetch",
                    f"{len(filings_list)} filing(s) listed on EDGAR "
                    f"({self.start_year}+)",
                    ok=bool(filings_list),
                    duration_ms=_fetch_ms,
                )

            _range_desc = f"from {self.start_year}" + (
                f" to {self.end_year}" if self.end_year else " onwards"
            )
            logger.info(
                f"Fetched {len(filings_list)} total filings for company {company_data.get('name', 'Unknown')} {_range_desc}"
            )

            # Apply fiscal year/quarter filtering if specified
            all_filings_for_company = list(filings_list)
            if getattr(self, "_norm_service", None) is not None and hasattr(
                self._norm_service, "register_filing_dates"
            ):
                self._norm_service.register_filing_dates(
                    {
                        str(f["accessionNumber"]): str(f["filingDate"])[:10]
                        for f in all_filings_for_company
                        if f.get("accessionNumber") and f.get("filingDate")
                    }
                )
                if hasattr(self._norm_service, "register_primary_documents"):
                    self._norm_service.register_primary_documents(
                        {
                            str(f["accessionNumber"]): str(f["primaryDocument"])
                            for f in all_filings_for_company
                            if f.get("accessionNumber") and f.get("primaryDocument")
                        }
                    )
                if hasattr(self._norm_service, "register_item_402_filings"):
                    # Pass raw SEC submissions (company_data) so 8-K Item 4.02 filings are
                    # ALWAYS registered even when --form 10k-10q filters financial filings.
                    self._norm_service.register_item_402_filings(
                        cik, company_data or all_filings_for_company
                    )
            if self.target_fiscal_year or self.target_fiscal_quarter:
                filings_list = self._filter_filings_by_fiscal_period(
                    filings_list, company_data
                )
                if not self.guidance_only:
                    filings_list = self._ensure_prior_quarters_for_cashflow(
                        cik, filings_list, all_filings_for_company, company_data
                    )
                logger.info(
                    f"After fiscal year/quarter filtering: {len(filings_list)} filings"
                )

            # Update company name for logging
            company_name = company_data.get("name", "Unknown")

            # Step 2: Prepare company doc for in-memory passing to normalization service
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

            # Step 3: Process supported annual and quarterly filings with
            # existence checks and reload logic.
            filings_processed = 0
            filings_skipped = 0
            filings_failed = 0
            # filings that failed for a reason a later try can fix (the SEC
            # did not answer): remembered, retried below, reported if left
            unloaded: List[tuple] = []
            from gotham.application.normalization.revisions.backfill import (
                expand_forms_with_amendments,
            )

            target_forms = expand_forms_with_amendments(
                list(getattr(self, "target_forms", None) or DEFAULT_XBRL_FORMS)
            )

            # Filter filings to only target forms for progress bar
            target_filings = [f for f in filings_list if f.get("form") in target_forms]

            # If --latest mode, keep only the most recent supported filing.
            # This looks at EDGAR submissions, not MongoDB
            if self.latest and target_filings:
                # Sort by filing date descending, then take the first one
                target_filings.sort(key=lambda f: f.get("filingDate", ""), reverse=True)
                latest_filing = target_filings[0]
                form_type = latest_filing.get("form", "")
                filing_date = latest_filing.get("filingDate", "")
                logger.info(
                    f"📅 LATEST MODE: Selected most recent {form_type} filed {filing_date}"
                )
                target_filings = [latest_filing]
                if not self.guidance_only:
                    # a Q2/Q3 cash flow is year-to-date: load missing quarters
                    target_filings = self._ensure_prior_quarters_for_cashflow(
                        cik,
                        target_filings,
                        all_filings_for_company,
                        company_data,
                        latest=latest_filing,
                    )
            elif len(target_filings) > 1:
                target_filings = self._sort_filings_oldest_first(
                    target_filings, company_data, all_filings_for_company
                )

            # Get ticker for logging
            ticker = self.sec_client.get_ticker_from_cik(cik)
            if not ticker:
                ticker = f"CIK_{cik}"
            # Prefer the ticker symbol the user typed (a CIK may map to several)
            if self.progress is not None:
                ticker = self.progress.label(cik, ticker)

            # Track if we've logged the section header for this session
            session_header_logged = False

            # Create per-company filing progress bar
            filing_iterator = target_filings
            total_target = len(target_filings)
            # Update outer bar: show total filing count so user knows what's ahead
            self.progress.set_status(f"{ticker:<6} 0/{total_target} filings")
            filing_bar = self.progress.filing_bar(ticker, total_target)
            for i, filing in enumerate(filing_iterator, 1):
                accession_number = filing.get("accessionNumber", "")
                form_type = filing.get("form", "")
                if form_type in FOREIGN_ANNUAL_FORMS and not self.guidance_only:
                    if not self._record_foreign_annual_filing(cik, filing):
                        filings_failed += 1
                        continue
                filing_date_short = (filing.get("filingDate") or "")[:7]  # YYYY-MM
                filing_bar.update(1)

                # Log to summary file
                if summary and accession_number:
                    summary.log_filing_progress(
                        ticker, i, len(target_filings), accession_number, "processing"
                    )
                filing_date = filing.get("filingDate")

                # ── RELOAD: extract first, then replace existing data ──
                if self.reload:
                    target_stmt = getattr(self, "target_statement", None)
                    stmt_desc = f" [{target_stmt}]" if target_stmt else ""
                    if self.latest:
                        _period_desc = f"latest {form_type} {accession_number or filing_date}{stmt_desc}"
                    else:
                        _period_desc = (
                            f"FY{self.target_fiscal_year} {self.target_fiscal_quarter or ''}{stmt_desc}"
                            if self.target_fiscal_year
                            else f"all periods{stmt_desc}"
                        )
                    filing_bar.set_description_str(
                        f"{ticker:<6} {form_type} {filing_date_short} 🔄 reload {_period_desc}"
                    )

                    # The actual delete is intentionally deferred until after
                    # XBRL extraction succeeds and immediately before saving.
                    # Fall through to process_filing_with_full_data below

                # ── Non-reload: skip filings already in the database ──
                else:
                    filing_bar.set_description_str(
                        f"{ticker:<6} {form_type} {filing_date_short} ⬇"
                    )
                    if self.guidance_only:
                        if self._find_existing_guidance(cik, accession_number):
                            _period_label = self._format_filing_period(
                                filing, self.current_company_data
                            )
                            self.progress.status(
                                f"  [skip]   {_period_label:<12} {accession_number or filing_date}  guidance already stored"
                            )
                            logger.debug(
                                f"📋 Guidance for {accession_number or filing_date} already stored, skipping"
                            )
                            filings_skipped += 1
                            if summary and accession_number:
                                summary.log_filing_progress(
                                    ticker, i, total_target, accession_number, "skipped"
                                )
                            continue
                    else:
                        existing_filing = self._find_existing_filing(cik, filing)
                        if existing_filing:
                            self._ensure_skipped_quarterly_cashflow_deaccumulated(
                                cik, filing
                            )
                            _period_label = self._format_filing_period(
                                filing, self.current_company_data
                            )
                            self.progress.status(
                                f"  [skip]   {_period_label:<12} {accession_number or filing_date}  already stored"
                            )
                            logger.debug(
                                f"📋 Filing {accession_number or filing_date} already processed, skipping"
                            )
                            if self.html_download_path and accession_number:
                                self.sec_client.download_html_filing(
                                    cik,
                                    accession_number,
                                    filing_date or "2010-01-01",
                                    self.html_download_path,
                                    ticker,
                                    reload=self.reload,
                                )
                            filings_skipped += 1
                            if summary and accession_number:
                                summary.log_filing_progress(
                                    ticker, i, total_target, accession_number, "skipped"
                                )
                            continue

                # Which filing this is (the CLI bar and the worker's log)
                self.progress.set_status(
                    f"{ticker:<6} filing {i}/{total_target}  "
                    f"{self._format_filing_period(filing, self.current_company_data)}  "
                    f"{form_type}  {accession_number or filing_date}"
                )

                # Process individual filing
                self._last_filing_skipped = False
                if self.guidance_only:
                    processing_result = self.process_filing_guidance_only(cik, filing)
                else:
                    processing_result = self.process_filing_with_full_data(cik, filing)

                if processing_result:
                    filings_processed += 1
                    # The period and form of the last saved filing, for the
                    # worker's "Saved FY2026 Q3 (10-Q)" summary.
                    self._last_period_label = self._format_filing_period(
                        filing, self.current_company_data
                    )
                    self._last_form_type = form_type or None
                    # Log to summary
                    if summary:
                        summary.log_filing_progress(
                            ticker, i, total_target, accession_number, "processed"
                        )
                    self._record_filing_session(
                        cik,
                        accession_number,
                        "saved",
                        form_type=filing.get("form"),
                        filing_date=filing.get("filingDate"),
                    )
                elif getattr(self, "_last_filing_skipped", False):
                    filings_skipped += 1
                    if summary:
                        summary.log_filing_progress(
                            ticker, i, total_target, accession_number, "skipped"
                        )
                    self._record_filing_session(
                        cik,
                        accession_number,
                        "skipped",
                        form_type=filing.get("form"),
                        filing_date=filing.get("filingDate"),
                    )
                else:
                    filings_failed += 1
                    # Log to summary
                    if summary:
                        summary.log_filing_progress(
                            ticker, i, total_target, accession_number, "failed"
                        )
                    self._record_filing_session(
                        cik,
                        accession_number,
                        "failed",
                        form_type=filing.get("form"),
                        filing_date=filing.get("filingDate"),
                    )
                    _why = getattr(self, "_last_filing_transient", None)
                    if _why:
                        unloaded.append((filing, _why))

                # Update company bar with live filing counts
                _done = filings_processed + filings_skipped + filings_failed
                _parts = [f"{filings_processed}✓"]
                if filings_skipped:
                    _parts.append(f"{filings_skipped}⏭")
                if filings_failed:
                    _parts.append(f"{filings_failed}❌")
                self.progress.set_status(
                    f"{ticker:<6} {' '.join(_parts)} / {total_target}"
                )

                # Rate limiting to respect SEC API guidelines
                time.sleep(0.1)

            self.progress.close_filing_bar()

            left: List[Dict[str, Any]] = []
            if unloaded and not self.guidance_only:
                retried = self._retry_unloaded_filings(cik, ticker, unloaded)
                filings_processed += retried["saved"]
                filings_skipped += retried["skipped"]
                filings_failed -= retried["saved"] + retried["skipped"]
                left = retried["left"]

            # Step 4: Run post-processing only when this run actually saved a
            # filing. If every selected filing was skipped (or guidance-only),
            # there is no new accumulator data and no reason to run the
            # company stage.
            if filings_processed > 0 and not self.guidance_only:
                self.progress.set_status(f"{ticker:<6} company stage...")
                self._run_company_agent_stage(cik, ticker)
            elif filings_processed > 0 and self.guidance_only:
                self.progress.set_status(f"{ticker:<6} guidance complete")
            else:
                self.progress.set_status(f"{ticker:<6} no new filings")

            if filings_processed > 0 and not self.guidance_only:
                self._report_data_quality(cik, ticker)

            # Step 5: Log processing results
            logger.info(
                f"Processed {filings_processed} filings, skipped {filings_skipped} existing filings for company CIK: {cik}"
            )
            return {
                "cik": cik,
                "ticker": ticker,
                "total_filings": len(target_filings),
                "processed": filings_processed,
                "skipped": filings_skipped,
                "failed": filings_failed,
                "left": left,
                "success": True,
            }

        except Exception as e:
            error_msg = f"Error processing company CIK {cik}: {e}"
            logger.error(error_msg)
            return {
                "cik": cik,
                "ticker": "UNKNOWN",
                "total_filings": 0,
                "processed": 0,
                "skipped": 0,
                "failed": 0,
                "success": False,
                "error": str(e),
            }

    def _report_data_quality(self, cik: str, ticker: str) -> None:
        """After a load, check the stored income statement across all periods and say
        so in the CLI and the worker log (D-185). Never fails the load."""
        try:
            from gotham.interface.cli.company_quality import (
                check_company_income,
                quality_lines,
            )

            db = self._cv_annual_col.database
            level, lines = quality_lines(check_company_income(db, cik))
            for line in lines:
                if level == "error" and line is lines[0]:
                    self.progress.error(f"  {line}")
                else:
                    self.progress.status(f"  {line}")
        except Exception as exc:  # noqa: BLE001 - a report must not fail a load
            logger.warning("data check skipped for %s: %s", ticker, exc)

    def _filing_label(self, filing: Dict) -> str:
        """``FY2024 Q1 10-Q`` for the retry and left-over messages."""
        period = self._format_filing_period(filing, self.current_company_data)
        return f"{period} {filing.get('form', '')}".strip()

    def _retry_unloaded_filings(
        self, cik: str, ticker: str, unloaded: List[tuple]
    ) -> Dict[str, Any]:
        """Try again the filings that failed because the SEC did not answer.

        A few rounds with a growing pause (``FILING_RETRY_ROUNDS``, default 2;
        ``FILING_RETRY_DELAY_S``, default 20, doubling, at most 300). What is
        still not loaded is returned as ``left`` so the caller, and the worker
        job, can finish it later; only these filings are tried again.
        """
        rounds = max(0, int(os.getenv("FILING_RETRY_ROUNDS", "2") or 0))
        delay = max(0.0, float(os.getenv("FILING_RETRY_DELAY_S", "20") or 0))
        remaining = list(unloaded)
        saved = skipped = 0

        for rnd in range(1, rounds + 1):
            if not remaining:
                break
            shown = ", ".join(self._filing_label(f) for f, _ in remaining[:6])
            more = f" and {len(remaining) - 6} more" if len(remaining) > 6 else ""
            wait = min(delay * 2 ** (rnd - 1), 300.0)
            self.progress.status(
                f"  ↻ {len(remaining)} filing(s) not loaded, {remaining[0][1]}: "
                f"{shown}{more}"
            )
            self.progress.status(
                f"  ↻ trying again in {wait:.0f}s (round {rnd}/{rounds})"
            )
            time.sleep(wait)
            still: List[tuple] = []
            for filing, _reason in remaining:
                accession = filing.get("accessionNumber", "")
                self._last_filing_skipped = False
                self._last_filing_transient = None
                self.progress.set_status(
                    f"{ticker:<6} retry {self._filing_label(filing)}  {accession}"
                )
                ok = self.process_filing_with_full_data(cik, filing)
                if ok:
                    saved += 1
                    self._last_period_label = self._format_filing_period(
                        filing, self.current_company_data
                    )
                    self._last_form_type = filing.get("form") or None
                    self._record_filing_session(
                        cik,
                        accession,
                        "saved",
                        form_type=filing.get("form"),
                        filing_date=filing.get("filingDate"),
                    )
                    self.progress.status(
                        f"  ✓ {self._filing_label(filing)} loaded on the retry"
                    )
                elif getattr(self, "_last_filing_skipped", False):
                    skipped += 1
                elif self._last_filing_transient:
                    still.append((filing, self._last_filing_transient))
            remaining = still

        left = [
            {
                "accession": f.get("accessionNumber", ""),
                "form": f.get("form", ""),
                "period": self._format_filing_period(f, self.current_company_data),
                "reason": why,
            }
            for f, why in remaining
        ]
        if left:
            names = ", ".join(self._filing_label(f) for f, _ in remaining[:6])
            self.progress.error(
                f"  ⚠ {len(left)} filing(s) still not loaded ({left[0]['reason']}): "
                f"{names}. Nothing was lost: run the same load again and only "
                "these are loaded (the worker does this by itself)."
            )
        elif unloaded:
            self.progress.status("  ✓ every filing that failed earlier is now loaded")
        return {"saved": saved, "skipped": skipped, "left": left}

    def process_multiple_companies(
        self, ciks: List[str], resume: bool = True
    ) -> Dict[str, bool]:
        """
        Process multiple companies, optionally in parallel.

        Args:
            ciks: List of company CIK identifiers
            resume: Whether to resume from previous progress (deprecated - no longer used)

        Returns:
            dict: Results for each CIK
        """
        results: Dict[str, Any] = {}

        logger.info(f"Processing {len(ciks)} companies: {ciks}")
        self.progress.status(f"\nProcessing {len(ciks)} companies...\n")
        self.progress.start_companies(len(ciks))

        # ── Sequential processing (one company at a time) ──────────────
        for i, cik in enumerate(ciks, 1):
            try:
                if self.progress.verbose:
                    print(f"[{i}/{len(ciks)}] Processing company CIK: {cik}")

                logger.info(f"Starting processing for CIK: {cik}")
                display = self.progress.label(
                    cik, self.sec_client.get_ticker_from_cik(cik) or cik
                )
                self.progress.set_current_company(display, i)
                stats = self.process_company(cik, summary=None)

                ticker = (
                    stats.get("ticker") if isinstance(stats, dict) else None
                ) or display
                if isinstance(stats, dict):
                    results[cik] = stats
                    self.progress.advance_company(
                        ticker,
                        stats.get("processed", 0),
                        stats.get("skipped", 0),
                        stats.get("failed", 0),
                    )
                    if not stats.get("success", False):
                        self.progress.error(
                            f"  ⚠️  {ticker} ({cik}) completed with errors"
                        )
                else:
                    results[cik] = {
                        "ticker": display,
                        "success": bool(stats),
                        "processed": 0,
                        "skipped": 0,
                        "failed": 0,
                    }
                    self.progress.advance_company(ticker, 0, 0, 0)
                    if not stats:
                        self.progress.error(f"  ⚠️  CIK {cik} completed with errors")

                # Brief pause between companies (rate limiter handles
                # per-request pacing; this gives a small inter-company gap)
                time.sleep(1)

            except Exception as e:
                logger.error(f"Failed to process CIK {cik}: {e}")
                self.progress.error(f"  ❌ CIK {cik} failed: {e}")
                self.progress.advance_company(cik, 0, 0, 1)
                results[cik] = {
                    "ticker": cik,
                    "success": False,
                    "processed": 0,
                    "skipped": 0,
                    "failed": 1,
                    "error": str(e),
                }

        self.progress.finish_companies()

        return results
