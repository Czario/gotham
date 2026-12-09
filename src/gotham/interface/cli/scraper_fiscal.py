"""``SECDataScraperApp``: fiscal calendar: year end, period filtering and filing order (D-145)."""

from gotham.domain.forms import is_quarterly_form
from datetime import datetime
from typing import Dict, List, Optional

from gotham.domain.periods.fiscal import is_annual_form
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


class FiscalCalendarMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: fiscal calendar: year end, period filtering and filing order."""

    def _get_authoritative_fiscal_year_end(
        self, company_data: Optional[Dict] = None
    ) -> Optional[str]:
        """Return the authoritative fiscal year end code (MMDD) for a company.

        This ALWAYS relies on our DB ``companies`` collection
        (``corporate_info.fiscal_year_end``). SEC submissions ``fiscalYearEnd``
        metadata is never used — it is unreliable for non-calendar-year filers
        (e.g. Dell reports ``1231`` while its fiscal year actually ends the
        Friday nearest January 31). If the company is not in the DB, returns
        ``None`` rather than guessing a value.
        """
        company = company_data or self.current_company_data or {}
        cik_raw = str(company.get("cik") or "").strip()
        cik = cik_raw.zfill(10) if cik_raw else ""
        cache = getattr(self, "_fye_cache", None)
        if cache is None:
            cache = self._fye_cache = {}
        if cik and cik in cache:
            return cache[cik]

        fye = None
        if cik and self.db is not None:
            try:
                company_doc = self.db.companies.find_one(
                    {"cik": {"$in": [cik, cik_raw]}},
                    {
                        "corporate_info.fiscal_year_end": 1,
                        "fiscal_year_end_code": 1,
                        "fiscalYearEnd": 1,
                    },
                )
                if company_doc:
                    fye = (
                        (company_doc.get("corporate_info") or {}).get("fiscal_year_end")
                        or company_doc.get("fiscal_year_end_code")
                        or company_doc.get("fiscalYearEnd")
                    )
            except Exception:
                logger.warning(
                    f"Failed to read fiscal year end from DB for CIK {cik}",
                    exc_info=True,
                )
        if not fye:
            fye = company.get("fiscal_year_end_code") or company.get("fiscalYearEnd")
        if cik:
            cache[cik] = fye
        return fye

    def _get_authoritative_fiscal_year_convention(
        self, company_data: Optional[Dict] = None
    ) -> str:
        """Return the authoritative fiscal year convention ('start' or 'end') for a company.

        Defaults to 'end' if cannot be determined.
        """
        company = company_data or self.current_company_data or {}
        cik_raw = str(company.get("cik") or "").strip()
        cik = cik_raw.zfill(10) if cik_raw else ""
        cache = getattr(self, "_fy_convention_cache", None)
        if cache is None:
            cache = self._fy_convention_cache = {}
        if cik and cik in cache:
            return cache[cik]

        convention = company.get("fiscal_year_convention")
        fye = self._get_authoritative_fiscal_year_end(company)

        # 1. Check if stored in DB companies collection
        if not convention and cik and self.db is not None:
            try:
                company_doc = self.db.companies.find_one(
                    {"cik": {"$in": [cik, cik_raw]}}, {"fiscal_year_convention": 1}
                )
                if company_doc and company_doc.get("fiscal_year_convention"):
                    convention = company_doc.get("fiscal_year_convention")
            except Exception:
                pass

        # 2. Check DB anchors if DB available
        if not convention and cik and self.db is not None and fye:
            try:
                from gotham.domain.periods.fiscal import FiscalYearCalculator

                anchors = []
                for col in ("concept_values_quarterly", "concept_values_annual"):
                    if col not in self.db.list_collection_names():
                        continue
                    cursor = self.db[col].aggregate(
                        [
                            {
                                "$match": {
                                    "cik": {"$in": [cik, cik_raw]},
                                    "reporting_period.period_date": {
                                        "$exists": True,
                                        "$ne": "",
                                    },
                                    "reporting_period.fiscal_year": {"$exists": True},
                                }
                            },
                            {
                                "$group": {
                                    "_id": {
                                        "pd": "$reporting_period.period_date",
                                        "fy": "$reporting_period.fiscal_year",
                                    }
                                }
                            },
                            {"$sort": {"_id.pd": -1}},
                            {"$limit": 8},
                        ]
                    )
                    for doc in cursor:
                        anchors.append((doc["_id"]["pd"], doc["_id"]["fy"]))
                if anchors:
                    convention = FiscalYearCalculator.determine_fiscal_year_convention(
                        anchors, fye
                    )
            except Exception:
                pass

        # 3. For Jan/Feb filers (or uninitialized companies), query SEC company facts
        if not convention and cik and (not fye or str(fye)[:2] in ("01", "02")):
            try:
                from gotham.domain.periods.fiscal import FiscalYearCalculator

                sec_client = getattr(self, "sec_client", None)
                if not sec_client or not hasattr(sec_client, "get_company_facts"):
                    from gotham.infrastructure.sec.submissions import SECAPIClient

                    sec_client = SECAPIClient()
                facts = sec_client.get_company_facts(cik)
                if facts:
                    convention = (
                        FiscalYearCalculator.detect_convention_from_company_facts(
                            facts, fye
                        )
                    )
                    if convention and self.db is not None:
                        self.db.companies.update_one(
                            {"cik": {"$in": [cik, cik_raw]}},
                            {"$set": {"fiscal_year_convention": convention}},
                        )
            except Exception:
                pass

        final_convention = convention or "end"
        if cik:
            cache[cik] = final_convention
        return final_convention

    def _filter_filings_by_fiscal_period(
        self, filings_list: List[Dict], company_data: Dict
    ) -> List[Dict]:
        """Filter filings by target fiscal year and quarter"""
        if not self.target_fiscal_year:
            return filings_list

        from gotham.domain.periods.fiscal import FiscalYearCalculator

        fiscal_year_end_code = self._get_authoritative_fiscal_year_end(company_data)
        fiscal_year_conv = self._get_authoritative_fiscal_year_convention(company_data)
        if not fiscal_year_end_code:
            logger.warning(
                "No fiscal year end found for company, cannot filter by fiscal period"
            )
            return filings_list

        filtered_filings = []
        quarter_map = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
        target_quarter_num = (
            quarter_map.get(self.target_fiscal_quarter)
            if self.target_fiscal_quarter
            else None
        )

        for filing in filings_list:
            report_date = filing.get("reportDate")
            form_type = filing.get("form")

            if not report_date:
                continue

            try:
                report_end_date = datetime.strptime(report_date, "%Y-%m-%d")
                fiscal_year, quarter = (
                    FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                        report_end_date,
                        fiscal_year_end_code,
                        fiscal_year_convention=fiscal_year_conv,
                    )
                )

                # Check if this filing matches our target criteria
                if fiscal_year == self.target_fiscal_year:
                    # If specific quarter is requested, check quarter match
                    if self.target_fiscal_quarter:
                        # Annual reports are included for a Q4 request.
                        if (
                            is_annual_form(form_type)
                            and self.target_fiscal_quarter == "Q4"
                        ):
                            filtered_filings.append(filing)
                        # For 10-Q (quarterly), check exact quarter match
                        elif (
                            is_quarterly_form(form_type)
                            and quarter == target_quarter_num
                        ):
                            filtered_filings.append(filing)
                    else:
                        # A fiscal-year-only request means the annual filing.
                        # Quarterly filings require an explicit --fiscal-quarter.
                        if is_annual_form(form_type):
                            filtered_filings.append(filing)

            except (ValueError, TypeError) as e:
                logger.debug(
                    f"Could not calculate fiscal year for filing {filing.get('accessionNumber', 'unknown')}: {e}"
                )
                continue

        if self.target_fiscal_quarter:
            logger.info(
                f"Filtered to FY {self.target_fiscal_year} {self.target_fiscal_quarter}: {len(filtered_filings)} filings"
            )
        else:
            logger.info(
                f"Filtered to FY {self.target_fiscal_year}: {len(filtered_filings)} filings"
            )

        return filtered_filings

    def _ensure_prior_quarters_for_cashflow(
        self,
        cik: str,
        filtered_filings: List[Dict],
        all_filings: List[Dict],
        company_data: Dict,
        *,
        latest: Optional[Dict] = None,
    ) -> List[Dict]:
        """Ensure prior quarters (Q1 for Q2; Q1 & Q2 for Q3) exist when extracting Q2/Q3 cashflow.

        When a user requests a single quarter (e.g. ``--quarter Q2`` or ``--quarter Q3``)
        and cash flow is included (``target_statement in (None, 'cashflow')``), 10-Q cash
        flow statements report 6-month (Q2) or 9-month (Q3) YTD figures. If the prior
        quarter(s) of that fiscal year are already in ``concept_values_quarterly``,
        ``PeriodBasedFinancialCalculationService`` loads them directly from MongoDB.
        If a prior quarter is completely missing from ``concept_values_quarterly``,
        this helper prepends that prior quarter's 10-Q filing from ``all_filings`` so
        deaccumulation always has the required prior quarter(s).

        ``latest`` is the filing picked by ``--latest``: its own fiscal period is
        the target, since the user named none.
        """
        target_stmt = getattr(self, "target_statement", None)
        if target_stmt not in (None, "cashflow"):
            return filtered_filings
        cv_col = getattr(self, "_cv_quarterly_col", None)
        if cv_col is None:
            return filtered_filings

        fiscal_year_end_code = self._get_authoritative_fiscal_year_end(company_data)
        fiscal_year_conv = self._get_authoritative_fiscal_year_convention(company_data)
        if not fiscal_year_end_code:
            return filtered_filings

        if latest is None:
            target_year = self.target_fiscal_year
            target_q = {"Q2": 2, "Q3": 3}.get(str(self.target_fiscal_quarter))
        else:
            target_year, target_q = self._fiscal_period_of(
                latest, fiscal_year_end_code, fiscal_year_conv
            )
        if not target_year or target_q not in (2, 3):
            return filtered_filings

        missing_quarters = []
        for q in range(1, target_q):
            try:
                existing_cf = cv_col.find_one(
                    {
                        "cik": cik,
                        "statement_type": {"$in": ["cashflow", "cash_flow"]},
                        "reporting_period.fiscal_year": target_year,
                        "reporting_period.quarter": q,
                    }
                )
            except Exception:
                existing_cf = True
            if not existing_cf:
                missing_quarters.append(q)

        if not missing_quarters:
            return filtered_filings

        from gotham.domain.periods.fiscal import FiscalYearCalculator

        prior_by_q: Dict[int, Dict] = {}
        for filing in all_filings:
            if filing.get("form") != "10-Q" or not filing.get("reportDate"):
                continue
            try:
                report_end_date = datetime.strptime(filing["reportDate"], "%Y-%m-%d")
                fy, q = FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                    report_end_date,
                    fiscal_year_end_code,
                    fiscal_year_convention=fiscal_year_conv,
                )
                if fy == target_year and q in missing_quarters and q not in prior_by_q:
                    prior_by_q[q] = filing
            except (ValueError, TypeError):
                continue

        if not prior_by_q:
            return filtered_filings

        prepended = [prior_by_q[q] for q in sorted(prior_by_q.keys())]
        existing_acc = {
            f.get("accessionNumber")
            for f in filtered_filings
            if f.get("accessionNumber")
        }
        prepended = [
            f for f in prepended if f.get("accessionNumber") not in existing_acc
        ]
        if prepended:
            logger.info(
                f"Prepending {len(prepended)} prior quarter 10-Q filing(s) (Q{sorted(prior_by_q.keys())}) "
                f"for FY{target_year} cashflow deaccumulation"
            )
            return prepended + list(filtered_filings)
        return filtered_filings

    def _fiscal_period_of(self, filing: Dict, year_end_code: str, convention: str):
        """(fiscal year, quarter) of a 10-Q, or (None, None)."""
        from gotham.domain.periods.fiscal import FiscalYearCalculator

        if filing.get("form") != "10-Q" or not filing.get("reportDate"):
            return None, None
        try:
            return FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                datetime.strptime(filing["reportDate"], "%Y-%m-%d"),
                year_end_code,
                fiscal_year_convention=convention,
            )
        except (ValueError, TypeError):
            return None, None

    def _sort_filings_oldest_first(
        self,
        filings: List[Dict],
        company_data: Optional[Dict] = None,
        all_filings: Optional[List[Dict]] = None,
    ) -> List[Dict]:
        """Sort filings oldest first: fiscal year ascending, and within each
        fiscal year Q1 -> Q2 -> Q3 -> Annual (10-K / 20-F -> 20-F/A).

        Oldest first, a later filing's comparative columns find the earlier
        years already stored, so the load records revised values as it goes
        (a newest-first load needed a second pass over every filing for
        that). Within a year, cash flow de-accumulation has Q1 before Q2 and
        Q1+Q2 before Q3.
        """
        if len(filings) <= 1:
            return filings

        from gotham.domain.periods.fiscal import FiscalYearCalculator

        company = company_data or self.current_company_data or {}
        fiscal_year_end_code = self._get_authoritative_fiscal_year_end(company)
        fiscal_year_conv = self._get_authoritative_fiscal_year_convention(company)

        # Fallback if company is not yet in DB: infer MMDD from most recent annual reportDate
        if not fiscal_year_end_code:
            for cand in all_filings or filings:
                if is_annual_form(cand.get("form") or cand.get("form_type")):
                    rd = str(cand.get("reportDate") or cand.get("report_date") or "")[
                        :10
                    ]
                    if len(rd) == 10 and rd[4] == "-" and rd[7] == "-":
                        mmdd = rd[5:7] + rd[8:10]
                        if mmdd.isdigit():
                            fiscal_year_end_code = mmdd
                            break
        if not fiscal_year_end_code:
            fiscal_year_end_code = str(company.get("fiscalYearEnd") or "1231")

        def _sort_key(filing: Dict) -> tuple:
            form_type = (
                str(filing.get("form") or filing.get("form_type") or "").strip().upper()
            )
            report_date_str = str(
                filing.get("reportDate") or filing.get("report_date") or ""
            )[:10]
            filing_date_str = str(
                filing.get("filingDate") or filing.get("filing_date") or ""
            )[:10]

            fiscal_year: Optional[int] = None
            quarter: Optional[int] = None
            if report_date_str:
                try:
                    report_end_date = datetime.strptime(report_date_str, "%Y-%m-%d")
                    fiscal_year, quarter = (
                        FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                            report_end_date,
                            fiscal_year_end_code,
                            fiscal_year_convention=fiscal_year_conv,
                        )
                    )
                except (ValueError, TypeError):
                    pass

            if fiscal_year is None:
                year_str = (report_date_str or filing_date_str)[:4]
                fiscal_year = int(year_str) if year_str.isdigit() else 0

            if form_type == "10-Q":
                period_order = quarter if quarter in (1, 2, 3, 4) else 1
            elif form_type in ("20-F/A", "10-K/A"):
                period_order = 5
            elif is_annual_form(form_type):
                period_order = 4
            else:
                period_order = 6

            return (fiscal_year, period_order, report_date_str, filing_date_str)

        return sorted(filings, key=_sort_key)
