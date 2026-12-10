"""``SECDataScraperApp``: what is already stored: lookups, reload filters and deletes (D-145)."""

from gotham.domain.forms import is_quarterly_form
from datetime import datetime
from typing import Any, Dict, Optional

from gotham.domain.periods.fiscal import is_annual_form
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


class ExistingFilingMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: what is already stored: lookups, reload filters and deletes."""

    def _find_existing_guidance(
        self, cik: str, accession_number: Optional[str]
    ) -> bool:
        """Return True when guidance_values already contains records for (cik, accession_number)."""
        if not accession_number:
            return False
        try:
            cik_variants = list(
                dict.fromkeys([str(cik), str(cik).zfill(10), str(cik).lstrip("0")])
            )
            acc = str(accession_number).strip()
            clean_acc = acc[:-5] if acc.endswith("-xbrl") else acc
            acc_variants = list(dict.fromkeys([acc, clean_acc, f"{clean_acc}-xbrl"]))
            doc = self._guidance_col.find_one(
                {
                    "cik": {"$in": cik_variants},
                    "accession_number": {"$in": acc_variants},
                },
                projection={"_id": 1},
            )
            return doc is not None
        except Exception as e:
            logger.debug(
                f"Error checking existing guidance for {cik}/{accession_number}: {e}"
            )
            return False

    @staticmethod
    def _make_filing_id(accession_number: str):
        """Generate a stable ObjectId from an accession number (no DB write needed)."""
        import hashlib
        from bson import ObjectId

        # nosemgrep: python.lang.security.insecure-hash-algorithms-md5.insecure-hash-algorithm-md5
        return ObjectId(hashlib.md5(accession_number.encode()).hexdigest()[:24])

    def get_latest_filing_date(self, cik: str) -> Optional[str]:
        """Get the most recent period end date already stored for a company."""
        try:
            latest = None
            for col in (self._cv_annual_col, self._cv_quarterly_col):
                doc = col.find_one(
                    {"cik": cik},
                    sort=[("reporting_period.end_date", -1)],
                    projection={"reporting_period.end_date": 1},
                )
                if doc:
                    end_dt = doc.get("reporting_period", {}).get("end_date")
                    if end_dt and (latest is None or end_dt > latest):
                        latest = end_dt
            if latest:
                return (
                    latest.strftime("%Y-%m-%d")
                    if hasattr(latest, "strftime")
                    else str(latest)[:10]
                )
            return None
        except Exception as e:
            logger.error(f"Error getting latest filing date for CIK {cik}: {e}")
            return None

    def _get_latest_period_label(self, cik: str) -> Optional[str]:
        """Return a human period label for the most recently stored filing.

        Reads ``fiscal_year`` and ``quarter`` from concept_values — no
        calculation by this code.  Examples: ``"FY2026 Q1"``, ``"FY2025 Annual"``.

        Note: the normalization service strips ``period_type`` from stored docs,
        so we detect annual vs quarterly by WHICH collection held the newest doc:
        concept_values_annual → Annual,  concept_values_quarterly → Q{n}.
        """
        try:
            best_end: Optional[object] = None
            best_rp: dict = {}
            best_col_type: str = "annual"
            for col_type, col in [
                ("annual", self._cv_annual_col),
                ("quarterly", self._cv_quarterly_col),
            ]:
                doc = col.find_one(
                    {"cik": cik},
                    sort=[("reporting_period.end_date", -1)],
                    projection={"reporting_period": 1},
                )
                if doc:
                    rp = doc.get("reporting_period", {})
                    end_dt = rp.get("end_date")
                    if end_dt and (best_end is None or end_dt > best_end):
                        best_end = end_dt
                        best_rp = rp
                        best_col_type = col_type
            if not best_rp:
                return None
            fy = best_rp.get("fiscal_year")
            q = best_rp.get("quarter")
            if best_col_type == "quarterly" and q and fy:
                return f"FY{fy} Q{q}"
            if fy:
                return f"FY{fy} Annual"
            return None
        except Exception:
            return None

    def _format_filing_period(
        self, filing: Dict, company_data: Optional[Dict[str, Any]] = None
    ) -> str:
        """Return the filing's fiscal period, e.g. ``FY2026 Q2`` or ``FY2026 Annual``."""
        form_type = filing.get("form") or filing.get("form_type") or ""
        report_date = filing.get("reportDate") or filing.get("report_date")
        if not report_date:
            return "FY?"

        try:
            if isinstance(report_date, datetime):
                report_end_date = report_date
            else:
                report_end_date = datetime.strptime(str(report_date)[:10], "%Y-%m-%d")

            company = company_data or self.current_company_data or {}
            fiscal_year_end = self._get_authoritative_fiscal_year_end(company)
            fiscal_year_conv = self._get_authoritative_fiscal_year_convention(company)
            from gotham.domain.periods.fiscal import FiscalYearCalculator

            fiscal_year, quarter = (
                FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                    report_end_date,
                    fiscal_year_end,
                    fiscal_year_convention=fiscal_year_conv,
                )
            )
            if fiscal_year is None:
                return "FY?"
            if is_annual_form(form_type):
                return f"FY{fiscal_year} Annual"
            if is_quarterly_form(form_type) and quarter:
                return f"FY{fiscal_year} Q{quarter}"
            return f"FY{fiscal_year}"
        except (ValueError, TypeError, AttributeError):
            return "FY?"

    def _find_existing_filing(self, cik: str, filing: Dict) -> Optional[Dict[str, Any]]:
        """Find stored data for a filing, falling back from accession to period.

        Older normalized records may not have a nested accession number, and
        some records store it at the top level. The fiscal period is the stable
        fallback identity so already-stored filings are not extracted again.
        """
        form_type = filing.get("form") or filing.get("form_type")
        accession_number = filing.get("accessionNumber") or filing.get(
            "accession_number"
        )
        collections = (self._cv_annual_col, self._cv_quarterly_col)
        target_stmt = getattr(self, "target_statement", None)

        def _normalize_stmt_set(raw_types) -> set[str]:
            norm = set()
            for st in raw_types or ():
                s = str(st or "").strip().lower()
                if s in ("income", "income_statement", "income_statements"):
                    norm.add("income")
                elif s in ("balancesheet", "balance_sheet", "balance_sheets"):
                    norm.add("balancesheet")
                elif s in ("cashflow", "cash_flow", "cash_flows"):
                    norm.add("cashflow")
            return norm

        def _check_complete(query_filter: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if target_stmt:
                for collection in collections:
                    existing = collection.find_one(query_filter, projection={"_id": 1})
                    if existing:
                        return existing
                return None

            present: set[str] = set()
            for collection in collections:
                try:
                    raw_distinct = collection.distinct("statement_type", query_filter)
                    if not isinstance(raw_distinct, (list, tuple, set)):
                        raise TypeError("non-iterable distinct result")
                    present.update(_normalize_stmt_set(raw_distinct))
                except Exception:
                    # Fallback if fake/mock collection in tests lacks distinct()
                    existing = collection.find_one(
                        query_filter, projection={"_id": 1, "statement_type": 1}
                    )
                    if existing:
                        if existing.get("statement_type"):
                            present.update(
                                _normalize_stmt_set([existing.get("statement_type")])
                            )
                        else:
                            return existing
            required = {"income", "balancesheet", "cashflow"}
            if required.issubset(present):
                return {"statement_types": sorted(present)}
            if present:
                missing = sorted(required - present)
                logger.info(
                    "Filing %s has partial statements (%s); missing %s — will not skip",
                    accession_number or filing.get("reportDate") or cik,
                    sorted(present),
                    missing,
                )
            return None

        if accession_number:
            accession_filter = {
                "cik": cik,
                "$or": [
                    {"reporting_period.accession_number": accession_number},
                    {"accession_number": accession_number},
                ],
            }
            if target_stmt:
                accession_filter["statement_type"] = target_stmt
            found = _check_complete(accession_filter)
            if found:
                return found

        period_filter: Dict[str, Any] = {"cik": cik, "earning_data": {"$ne": True}}
        if target_stmt:
            period_filter["statement_type"] = target_stmt
        if form_type:
            if str(form_type).upper() == "20-F":
                # Once an amendment is the authoritative annual version, a
                # later scan of the original accession should not reprocess it.
                period_filter["form_type"] = {"$in": ["20-F", "20-F/A"]}
            else:
                # An incoming /A amendment (10-K/A, 10-Q/A, 20-F/A) must still be
                # allowed to update the original filing when its accession is new.
                period_filter["form_type"] = form_type

        report_date = filing.get("reportDate") or filing.get("report_date")
        period_added = False
        if report_date:
            try:
                if isinstance(report_date, datetime):
                    report_end_date = report_date
                else:
                    report_end_date = datetime.strptime(
                        str(report_date)[:10], "%Y-%m-%d"
                    )
                company = self.current_company_data or {}
                fiscal_year_end = self._get_authoritative_fiscal_year_end(company)
                fiscal_year_conv = self._get_authoritative_fiscal_year_convention(
                    company
                )
                from gotham.domain.periods.fiscal import FiscalYearCalculator

                fiscal_year, quarter = (
                    FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                        report_end_date,
                        fiscal_year_end,
                        fiscal_year_convention=fiscal_year_conv,
                    )
                )
                if fiscal_year is not None:
                    period_filter["reporting_period.fiscal_year"] = fiscal_year
                    if is_quarterly_form(form_type) and quarter is not None:
                        period_filter["reporting_period.quarter"] = quarter
                    period_added = True
            except (ValueError, TypeError, AttributeError):
                pass

        if not period_added and report_date:
            period_filter["reporting_period.period_date"] = str(report_date)[:10]

        # Do not issue a broad CIK/form query if the filing has no usable
        # period identity; that could incorrectly skip unrelated filings.
        min_keys = 2 if form_type else 1
        if target_stmt:
            min_keys += 1
        if len(period_filter) <= min_keys:
            return None

        return _check_complete(period_filter)

    def _build_reload_filter(
        self, cik: str, filing: Dict, form_type: str
    ) -> Optional[Dict[str, Any]]:
        """Build the database filter used before saving a reloaded filing.

        ``--latest --reload`` must be scoped to the selected filing's
        accession number; filtering only by CIK/form would delete every
        annual or quarterly filing for that company.
        """
        reload_filter: Dict[str, Any] = {"cik": cik}
        accession_number = filing.get("accessionNumber")

        if self.latest:
            # Values are UNIQUE per (cik, concept_id, fiscal_year[, quarter]) in
            # the target DB, so a reload must delete by that period identity.
            # Deleting by accession alone leaves rows written under another
            # accession (or without one) for the same period, which the
            # replacement write would then skip or collide with.
            period_filter = self._reload_period_filter(filing, form_type)
            if period_filter:
                reload_filter.update(period_filter)
            elif accession_number:
                # New records use the canonical top-level field. Keep the
                # nested alternative for legacy records during reloads.
                reload_filter["$or"] = [
                    {"accession_number": accession_number},
                    {"reporting_period.accession_number": accession_number},
                ]
            else:
                # SEC submissions normally always provide an accession number,
                # but use the period date as a safe fallback for incomplete data.
                period_date = filing.get("reportDate") or filing.get("filingDate")
                if not period_date:
                    logger.warning(
                        "Cannot safely reload latest filing for %s: missing accession and period date",
                        cik,
                    )
                    return None
                reload_filter["reporting_period.period_date"] = period_date
        else:
            if self.target_fiscal_year:
                reload_filter["reporting_period.fiscal_year"] = self.target_fiscal_year
            if self.target_fiscal_quarter:
                try:
                    quarter_num = int(self.target_fiscal_quarter.replace("Q", ""))
                    reload_filter["reporting_period.quarter"] = quarter_num
                except (ValueError, AttributeError):
                    pass
            if not self.target_fiscal_year and not self.target_fiscal_quarter:
                # An UNSCOPED --reload must replace only THIS filing, not wipe
                # every period of the form type.  Previously the filter was
                # just {cik, form_type}, so each filing of a --reload run
                # deleted the company's entire annual/quarterly value set and
                # left only the last filing's data.
                period_filter = self._reload_period_filter(filing, form_type)
                if period_filter:
                    reload_filter.update(period_filter)
                elif accession_number:
                    reload_filter["$or"] = [
                        {"accession_number": accession_number},
                        {"reporting_period.accession_number": accession_number},
                    ]
                else:
                    period_date = filing.get("reportDate") or filing.get("filingDate")
                    if not period_date:
                        logger.warning(
                            "Cannot safely reload %s: missing accession and period date",
                            cik,
                        )
                        return None
                    reload_filter["reporting_period.period_date"] = str(period_date)[
                        :10
                    ]

        if str(form_type or "").upper() == "20-F/A":
            # Replace the annual fact set written by either the original 20-F
            # or an earlier amendment, but never touch 10-K/other filing data.
            reload_filter["form_type"] = {"$in": ["20-F", "20-F/A"]}
        elif form_type:
            reload_filter["form_type"] = form_type

        target_stmt = getattr(self, "target_statement", None)
        if target_stmt:
            reload_filter["statement_type"] = target_stmt

        return reload_filter

    def _reload_period_filter(
        self, filing: Dict, form_type: str
    ) -> Optional[Dict[str, Any]]:
        """Return the period-identity filter for the filing being reloaded.

        ``{reporting_period.fiscal_year[, .quarter]}`` — the same identity the
        DB's unique value index uses.  Returns ``None`` when the fiscal period
        cannot be derived (e.g. the company is not yet in ``companies``), in
        which case the caller falls back to accession-based deletion.
        """
        report_date = filing.get("reportDate") or filing.get("report_date")
        if not report_date:
            return None
        try:
            report_end_date = datetime.strptime(str(report_date)[:10], "%Y-%m-%d")
        except (ValueError, TypeError):
            return None
        try:
            curr_co = getattr(self, "current_company_data", None) or {}
            fiscal_year_end = self._get_authoritative_fiscal_year_end(curr_co)
            fiscal_year_conv = self._get_authoritative_fiscal_year_convention(curr_co)
        except Exception:  # noqa: BLE001 — no DB/state available (unit contexts)
            return None
        if not fiscal_year_end:
            if str(form_type or "").upper() == "20-F/A":
                # SEC reportDate is a safe same-period identity even for a new
                # company whose fiscal-year-end metadata is not in Mongo yet.
                return {
                    "reporting_period.period_date": report_end_date.strftime("%Y-%m-%d")
                }
            return None
        try:
            from gotham.domain.periods.fiscal import FiscalYearCalculator

            fiscal_year, quarter = (
                FiscalYearCalculator.calculate_fiscal_year_and_quarter(
                    report_end_date,
                    fiscal_year_end,
                    fiscal_year_convention=fiscal_year_conv,
                )
            )
        except Exception:  # noqa: BLE001
            return None
        if fiscal_year is None:
            return None
        period_filter: Dict[str, Any] = {"reporting_period.fiscal_year": fiscal_year}
        # Annual values are stored WITHOUT a quarter, so only 10-Q needs it.
        if is_quarterly_form(form_type) and quarter is not None:
            period_filter["reporting_period.quarter"] = quarter
        return period_filter

    def _delete_reload_data(
        self,
        cik: str,
        filing_info: Dict,
        *,
        force: bool = False,
        exclude_statements: Optional[list[str] | tuple[str, ...]] = None,
    ) -> None:
        """Delete a validated replacement period immediately before its write.

        A complete 20-F/A is an automatic revision of its annual 20-F period,
        so it may force this deferred replacement even without --reload.
        """
        if not self.reload and not force:
            return

        form_type = filing_info.get("form", filing_info.get("form_type", ""))
        reload_filter = self._build_reload_filter(cik, filing_info, form_type)
        target_stmt = getattr(self, "target_statement", None)
        stmt_desc = f" [{target_stmt}]" if target_stmt else ""
        period_desc = (
            f"latest {form_type} {filing_info.get('accessionNumber') or filing_info.get('reportDate')}{stmt_desc}"
            if self.latest
            else f"FY{self.target_fiscal_year} {self.target_fiscal_quarter or ''}{stmt_desc}"
            if self.target_fiscal_year
            else f"all periods{stmt_desc}"
        )

        if reload_filter is None:
            self.progress.status(
                "  [reload]  skipped delete: filing identity unavailable"
            )
            return

        if exclude_statements and "statement_type" not in reload_filter:
            reload_filter = {
                **reload_filter,
                "statement_type": {"$nin": list(exclude_statements)},
            }

        if not force and not getattr(self, "replace", False):
            # Force upsert performs non-destructive upsert:
            # Existing correct documents are preserved and gaps are filled.
            # Only incorrect documents are updated in place, and missing documents are inserted.
            self.progress.status(f"  [upsert]  upserting existing rows ({period_desc})")
            logger.info(
                f"🔄 UPSERT: Preserving existing rows for {cik} ({period_desc}); "
                "will upsert corrections and fill missing gaps"
            )
            return

        ann_del = self._cv_annual_col.delete_many(reload_filter)
        qtr_del = self._cv_quarterly_col.delete_many(reload_filter)
        total_del = ann_del.deleted_count + qtr_del.deleted_count
        # the run report states what a replace removed and rewrote (D-201)
        if not hasattr(self, "replace_scopes"):
            self.replace_scopes = {}
        self.replace_scopes.setdefault(cik, []).append((reload_filter, total_del))
        if total_del > 0:
            self.progress.status(
                f"  [replace]  deleted {total_del} existing rows  ({period_desc})"
            )
            logger.info(
                f"🔄 REPLACE: Deleted {ann_del.deleted_count} annual + "
                f"{qtr_del.deleted_count} quarterly rows for {cik} ({period_desc})"
            )
        else:
            self.progress.status(
                f"  [replace]  no existing rows to delete  ({period_desc})"
            )
