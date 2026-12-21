"""``SECDataScraperApp``: quarterly cash-flow de-accumulation and Q4 derivation (D-145)."""

from gotham.domain.forms import is_quarterly_form
from typing import Any, Dict

from gotham.domain.periods.fiscal import is_annual_form
from gotham.interface.cli.scraper_base import ScraperMixinBase, logger


def rows_of_filing(norm_service: Any, filing_doc: Any, statement_type: str) -> dict:
    """``{tag: row id}`` the load decided for this statement; empty when unknown."""
    known = getattr(norm_service, "rows_of_statement", None)
    if not isinstance(known, dict):
        return {}
    accession = str((filing_doc or {}).get("accession_number") or "")
    return dict(known.get((accession, statement_type)) or {})


class CashflowMixin(ScraperMixinBase):
    """Mixin of ``SECDataScraperApp``: quarterly cash-flow de-accumulation and Q4 derivation."""

    # ------------------------------------------------------------------
    # Quarterly accumulator helpers
    # ------------------------------------------------------------------

    def _accumulate_for_quarterly(
        self, cik: str, statement_doc: dict, filing_doc: dict
    ) -> None:
        """Append a slim copy of the statement to the per-company accumulator, and immediately
        deaccumulate 10-Q cash flow statements into 3-month individual figures.
        Auto-Q4 calculation runs ONLY for annual filings (10-K / 20-F / 20-F/A).
        """
        stmt_type = statement_doc.get("statement_type", "")
        if stmt_type.lower() not in (
            "cashflow",
            "cash_flow",
            "income",
            "income_statements",
            "balancesheet",
            "balance_sheet",
        ):
            return
        form_type = str(
            (filing_doc or {}).get("form_type")
            or (filing_doc or {}).get("form")
            or (statement_doc.get("reporting_period") or {}).get("form_type")
            or ""
        ).upper()
        is_annual = is_annual_form(form_type)
        if stmt_type.lower() in ("balancesheet", "balance_sheet"):
            if is_annual:
                self._auto_calculate_q4_if_ready(
                    cik,
                    {
                        "statement_type": "balancesheet",
                        "reporting_period": statement_doc.get("reporting_period", {}),
                        "_filing_doc": filing_doc,
                    },
                )
            return
        entry = {
            "_id": statement_doc.get("_id"),
            "cik": cik,
            "statement_type": stmt_type,
            "reporting_period": statement_doc.get("reporting_period", {}),
            "filing_id": statement_doc.get("filing_id"),
            "data": statement_doc.get("data", []),
            "_filing_doc": filing_doc,  # carry filing for accession_number lookup
            "_rows": rows_of_filing(
                getattr(self, "_norm_service", None), filing_doc, stmt_type
            ),
        }
        if stmt_type.lower() in ("cashflow", "cash_flow") and is_quarterly_form(
            form_type
        ):
            self._deaccumulate_quarterly_cashflow_immediately(cik, entry)
            return
        self._quarterly_accumulator.setdefault(cik, []).append(entry)
        if is_annual:
            self._auto_calculate_q4_if_ready(cik, entry)

    def _auto_calculate_q4_if_ready(self, cik: str, entry: dict) -> None:
        """Auto-calculate Q4 values ONLY for annual filings when annual + Q1–Q3 periods exist."""
        filing_doc = entry.get("_filing_doc") or {}
        form_type = str(
            filing_doc.get("form_type")
            or filing_doc.get("form")
            or (entry.get("reporting_period") or {}).get("form_type")
            or ""
        ).upper()
        if form_type and not is_annual_form(form_type):
            return
        rp = entry.get("reporting_period") or {}
        fy = rp.get("fiscal_year")
        if not isinstance(fy, int):
            return
        # Run at most once per (cik, fy, accession, statement_type)
        acc = str(filing_doc.get("accession_number") or "")
        raw_st = str(entry.get("statement_type") or "").lower()
        norm_st = (
            "balancesheet"
            if raw_st in ("balancesheet", "balance_sheet")
            else (
                "cashflow"
                if raw_st in ("cashflow", "cash_flow")
                else ("income" if raw_st in ("income", "income_statements") else "")
            )
        )
        stmt_filter = [norm_st] if norm_st else None
        q4_key = (str(cik), fy, acc, norm_st)
        seen_q4 = getattr(self, "_auto_q4_done", None)
        if seen_q4 is None:
            seen_q4 = set()
            self._auto_q4_done = seen_q4
        if q4_key in seen_q4:
            return
        norm_svc = getattr(self, "_norm_service", None)
        db_conn = (
            getattr(norm_svc, "db_connection", None) if norm_svc is not None else None
        )
        target_db = getattr(db_conn, "target_db", None) if db_conn is not None else None
        if target_db is None:
            return
        try:
            from gotham.application.xbrl_ingest.q4 import (
                auto_calculate_q4_for_fiscal_year,
            )

            written = auto_calculate_q4_for_fiscal_year(
                target_db, cik, fy, statement_types=stmt_filter
            )
            seen_q4.add(q4_key)
            if written:
                from gotham.harness.tracing.hooks import report_call

                summary = ", ".join(f"{k}={v}" for k, v in written.items())
                report_call(f"  [auto-q4]  ✓ FY{fy} Q4 calculated ({summary})")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Auto Q4 calculation withheld for {cik} FY{fy}: {exc}")

    def _deaccumulate_quarterly_cashflow_immediately(
        self, cik: str, entry: dict
    ) -> None:
        """Immediately deaccumulate a persisted 10-Q cash flow statement into 3-month figures."""
        quarterly_service = getattr(self, "_quarterly_service", None)
        if quarterly_service is None:
            if hasattr(self, "_quarterly_accumulator"):
                self._quarterly_accumulator.setdefault(cik, []).append(entry)
            return

        rp = entry.get("reporting_period") or {}
        fy = rp.get("fiscal_year")
        q = rp.get("quarter")
        cf_acc = getattr(self, "_cashflow_fy_accumulator", None)
        if cf_acc is None:
            cf_acc = self._cashflow_fy_accumulator = {}

        if isinstance(fy, int) and isinstance(q, int):
            fy_map = cf_acc.setdefault((cik, fy), {})
            fy_map[q] = entry
            stmts_for_fy = [fy_map[k] for k in sorted(fy_map.keys()) if k <= q]
        else:
            stmts_for_fy = [entry]

        try:
            quarterly_service.process_company_from_statements(cik, stmts_for_fy)
            entry["_already_saved_calculated"] = True
            from gotham.harness.tracing.hooks import report_call

            if q == 1:
                report_call(f"  [deaccumulate]  ✓ cashflow FY{fy} Q1 (3M)")
            elif q == 2:
                report_call(
                    f"  [deaccumulate]  ✓ cashflow FY{fy} Q2 deaccumulated (6M → 3M)"
                )
            elif q == 3:
                report_call(
                    f"  [deaccumulate]  ✓ cashflow FY{fy} Q3 deaccumulated (9M → 3M)"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Immediate cashflow deaccumulation failed for {cik} FY{fy} Q{q}: {exc}",
                exc_info=True,
            )

    def _ensure_skipped_quarterly_cashflow_deaccumulated(
        self, cik: str, filing: Dict
    ) -> None:
        """If an already-stored 10-Q still has uncalculated (YTD) cashflow rows and prior
        quarters are now in the DB, deaccumulate that fiscal year in place."""
        if not is_quarterly_form(filing.get("form") or filing.get("form_type")):
            return
        quarterly_service = getattr(self, "_quarterly_service", None)
        cv_col = getattr(self, "_cv_quarterly_col", None)
        if (
            quarterly_service is None
            or cv_col is None
            or not hasattr(quarterly_service, "deaccumulate_company_cashflow_in_db")
        ):
            return
        try:
            period_filter = self._reload_period_filter(filing, "10-Q") or {}
            fy = period_filter.get("reporting_period.fiscal_year")
            if not isinstance(fy, int):
                return
            uncalc = cv_col.find_one(
                {
                    "cik": cik,
                    "statement_type": {"$in": ["cashflow", "cash_flow"]},
                    "reporting_period.fiscal_year": fy,
                    "calculated": False,
                    "dimension_value": {"$ne": True},
                },
                projection={"_id": 1},
            )
            if uncalc:
                quarterly_service.deaccumulate_company_cashflow_in_db(
                    cik, fiscal_year=fy
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Could not deaccumulate skipped 10-Q for {cik}: {exc}")
