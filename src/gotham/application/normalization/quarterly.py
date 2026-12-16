"""
Enhanced implementation of cashflow deaccumulation logic.
This service handles period-based financial data processing with clean deaccumulation formulas.

Clean Deaccumulation Logic for Cashflow:
- Q1: Individual deaccumulative value (keep as-is from source)
- Q2: Cumulative in source = Q1 + Q2 individual → Q2 = Q2_cumulative - Q1_individual
- Q3: Cumulative in source = Q1 + Q2 + Q3 individual → Q3 = Q3_cumulative - (Q1_individual + Q2_individual)

Key Features:
- Only saves individual deaccumulative values to target database
- Handles standard SEC cashflow pattern: Q1 individual, Q2+ cumulative
- No original cumulative values are saved to target database
- Clean mathematical formulas ensure data integrity
- Preserves original reporting period metadata as specified in user requirements
"""

from gotham.domain.forms import is_quarterly_form
import logging
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime
from dataclasses import dataclass
from collections import defaultdict
from bson import ObjectId

from gotham.domain.earnings.deaccumulate import quarter_from_ytd
from gotham.application.xbrl_ingest.cash_flow_lines import add_cash_flow_lines
from gotham.domain.statements.derivation import (
    NOT_REPORTED,
    derivation,
    evidence_of,
    is_balance,
    is_verified_derivation,
)
from gotham.domain.periods.fiscal import ANNUAL_REPORT_FORMS, is_annual_form
from gotham.harness.tracing.status import get_status_logger
from gotham.application.normalization.runtime import NormalizationConfig, runtime
from gotham.domain.statements.models import ValueDocument
from gotham.harness.tracing.progress import (
    create_progress_bar,
)

logger = logging.getLogger(__name__)


def _ev(period: "PeriodData", value_key: str) -> Optional[Dict[str, Any]]:
    """Gate evidence of one value of *period* (D6), or None."""
    return (period.evidence or {}).get(value_key)


def _input(
    role: str,
    period: "PeriodData",
    value: Any,
    evidence: Optional[Dict[str, Any]],
    quarter: Any = None,
) -> Dict[str, Any]:
    """One input of a derivation, with where it came from and its evidence."""
    rp = period.reporting_period or {}
    return {
        "role": role,
        "fiscal_year": period.fiscal_year,
        "quarter": quarter if quarter is not None else rp.get("quarter"),
        "value": value,
        "evidence": evidence,
    }


def _wrap(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return {"derived": record} if record else None


_ANNUAL_FORM_TYPES = ANNUAL_REPORT_FORMS
_is_annual_form_type = is_annual_form


@dataclass
class PeriodData:
    """Represents financial data for a specific period."""

    fiscal_year: int
    period_date: str
    form_type: str
    filing_id: ObjectId
    statement_id: ObjectId
    reporting_period: Dict[str, Any]
    values: Dict[str, float]  # concept_key -> value
    is_calculated: bool = False
    calculated_keys: Optional[Dict[str, bool]] = None
    # D6 (D-134): value_key -> gate evidence (``evidence_of``); None = unverified
    evidence: Optional[Dict[str, Optional[Dict[str, Any]]]] = None


@dataclass
class AnnualData:
    """Represents annual financial data from 10-K."""

    fiscal_year: int
    form_type: str
    filing_id: ObjectId
    statement_id: ObjectId
    reporting_period: Dict[str, Any]
    values: Dict[str, float]


class PeriodBasedFinancialCalculationService:
    """Clean service for cash flow deaccumulation."""

    def __init__(self, config: NormalizationConfig, db_tracker=None):
        self.config = config
        rt = runtime()  # D-140: repositories come from the installed adapters
        self.db_connection = rt.connect(config.database)
        self.db_tracker = db_tracker

        # Initialize status logger
        self.status_logger = get_status_logger(__name__)

        # Initialize filing repository for accession_number access
        self.filing_repo = rt.filing_repo(self.db_connection)

        # Use separate repositories for annual and quarterly concepts
        self.annual_concept_repo = rt.concept_repo(
            self.db_connection, "normalized_concepts_annual"
        )
        self.quarterly_concept_repo = rt.concept_repo(
            self.db_connection, "normalized_concepts_quarterly"
        )
        self.concept_repo = self.annual_concept_repo

        # Use separate repositories for annual and quarterly values
        self.annual_value_repo = rt.value_repo(
            self.db_connection, "concept_values_annual"
        )
        self.quarterly_value_repo = rt.value_repo(
            self.db_connection, "concept_values_quarterly"
        )
        self.value_repo = self.annual_value_repo

        # Cache for canonical period_dates to ensure consistency across filings
        # Key: (company_cik, statement_type, fiscal_year, quarter)
        # Value: canonical period_date string
        self._canonical_period_date_cache: Dict[tuple, str] = {}

    def _get_concept_repo_by_form_type(self, form_type: str) -> Any:
        """Get the appropriate concept repository based on form type."""
        if _is_annual_form_type(form_type):
            return self.annual_concept_repo
        elif is_quarterly_form(form_type):
            return self.quarterly_concept_repo
        else:
            # Default to annual for unknown form types
            logger.warning(
                f"Unknown form type: {form_type}, defaulting to annual repository"
            )
            return self.annual_concept_repo

    def _get_value_repo_by_form_type(self, form_type: str) -> Any:
        """Get the appropriate value repository based on form type."""
        if _is_annual_form_type(form_type):
            return self.annual_value_repo
        elif is_quarterly_form(form_type):
            return self.quarterly_value_repo
        else:
            # Default to annual for unknown form types
            logger.warning(
                f"Unknown form type: {form_type}, defaulting to annual value repository"
            )
            return self.annual_value_repo

    def _find_concept_in_any_collection(
        self, company_cik: str, statement_type: str, concept: str
    ) -> Optional[Dict[str, Any]]:
        """Find concept in either annual or quarterly collections."""
        # First try quarterly collection (most likely for quarterly calculations)
        concept_doc = self.quarterly_concept_repo.collection.find_one(
            {"cik": company_cik, "statement_type": statement_type, "concept": concept}
        )

        if concept_doc:
            logger.debug(f"Found concept {concept} in quarterly collection")
            return concept_doc

        # If not found in quarterly, try annual collection
        concept_doc = self.annual_concept_repo.collection.find_one(
            {"cik": company_cik, "statement_type": statement_type, "concept": concept}
        )

        if concept_doc:
            logger.debug(f"Found concept {concept} in annual collection")
            return concept_doc

        # Canonical statement_type fallback ('cash_flow' <-> 'cashflow')
        if str(statement_type).lower() in ("cash_flow", "cashflow"):
            alt_type = "cashflow" if statement_type != "cashflow" else "cash_flow"
            for repo in (self.quarterly_concept_repo, self.annual_concept_repo):
                alt_doc = repo.collection.find_one(
                    {
                        "cik": company_cik,
                        "statement_type": alt_type,
                        "concept": concept,
                    }
                )
                if alt_doc:
                    return alt_doc

        return None

    def process_all_companies(self) -> None:
        """Process companies for cash flow deaccumulation using database tracker if available."""
        logger.info("Starting cash flow processing for all companies")

        if self.db_tracker:
            # Use tracker to only process companies that need processing
            companies_to_process = self.db_tracker.get_companies_to_process()

            if len(companies_to_process) == 0:
                self.status_logger.info("✅ No companies need quarterly processing")
                return

            self.status_logger.info(
                f"📊 Processing quarterly calculations for {len(companies_to_process)} companies..."
            )
            logger.info(
                f"Found {len(companies_to_process)} companies to process (using tracker)"
            )

            # Use progress bar for company processing
            with create_progress_bar(
                total=len(companies_to_process),
                desc="Quarterly Processing",
                disable=False,
            ) as pbar:
                processed_count = 0
                for company_cik in companies_to_process:
                    try:
                        # Get unprocessed statements for this company
                        unprocessed_statements = (
                            self.db_tracker.get_unprocessed_statements_for_company(
                                company_cik
                            )
                        )
                        if unprocessed_statements:
                            self.status_logger.info(
                                f"🔢 Quarterly processing for company {company_cik} ({len(unprocessed_statements)} statements)"
                            )
                            logger.debug(
                                f"Processing quarterly calculations for company: {company_cik}"
                            )
                            self._process_company_with_tracker(
                                company_cik, unprocessed_statements
                            )
                            processed_count += 1
                        else:
                            logger.debug(
                                f"No unprocessed statements for company {company_cik}"
                            )
                    except Exception as e:
                        logger.error(
                            f"Error processing company {company_cik}: {e}",
                            exc_info=True,
                        )
                        continue
                    finally:
                        pbar.update(1)

                if processed_count > 0:
                    self.status_logger.info(
                        f"✅ Processed quarterly data for {processed_count} companies"
                    )
        else:
            # Fallback to processing all companies (original behavior)
            source_db = self.db_connection.source_db
            companies = source_db["financial_statements"].distinct("cik")

            logger.info(f"Found {len(companies)} companies to process (no tracker)")

            # Use progress bar for company processing
            with create_progress_bar(
                total=len(companies), desc="Quarterly Processing", disable=False
            ) as pbar:
                processed_count = 0
                for company_cik in companies:
                    try:
                        logger.debug(
                            f"Processing quarterly calculations for company: {company_cik}"
                        )
                        self._process_company(company_cik)
                        processed_count += 1
                    except Exception as e:
                        logger.error(
                            f"Error processing company {company_cik}: {e}",
                            exc_info=True,
                        )
                        continue
                    finally:
                        pbar.update(1)

                self.status_logger.info(
                    f"✅ Processed quarterly data for {processed_count} companies"
                )

        logger.info("Completed cash flow processing for all companies")

    def _process_company_with_tracker(
        self, company_cik: str, unprocessed_statements: set
    ) -> None:
        """Process only specific unprocessed statements for a company."""
        source_db = self.db_connection.source_db

        # Get all statements for this company
        statements = list(source_db["financial_statements"].find({"cik": company_cik}))

        # Filter to only process unprocessed statements
        statements_to_process = [
            stmt for stmt in statements if stmt["_id"] in unprocessed_statements
        ]

        if not statements_to_process:
            logger.info(f"No statements to process for company {company_cik}")
            return

        logger.info(
            f"Processing {len(statements_to_process)} unprocessed statements for company {company_cik}"
        )

        # Group statements by type for processing
        statements_by_type = {}
        for stmt in statements_to_process:
            stmt_type = stmt["statement_type"]
            if stmt_type not in statements_by_type:
                statements_by_type[stmt_type] = []
            statements_by_type[stmt_type].append(stmt)

        for statement_type, statements in statements_by_type.items():
            try:
                if statement_type.lower() in ["cash_flow", "cashflow", "cashflow"]:
                    self._process_cash_flow_statement(company_cik, statement_type)
                elif statement_type.lower() not in ["balancesheet", "balance_sheets"]:
                    # Process income statements and other statement types
                    self._process_income_statement(company_cik, statement_type)
                # Balance sheets are skipped (point-in-time snapshots)
            except KeyError as e:
                logger.error(f"Missing field {e} in {statement_type} for {company_cik}")
            except Exception as e:
                logger.error(
                    f"Error processing {statement_type} for {company_cik}: {e}"
                )
                continue

    def _process_company(self, company_cik: str) -> None:
        """Process a single company for cash flow calculations."""
        # Get statement types for this company
        source_db = self.db_connection.source_db
        statement_types = source_db["financial_statements"].distinct(
            "statement_type", {"cik": company_cik}
        )

        for statement_type in statement_types:
            try:
                if statement_type.lower() in ["cash_flow", "cashflow", "cashflow"]:
                    self._process_cash_flow_statement(company_cik, statement_type)
                elif statement_type.lower() not in ["balancesheet", "balance_sheets"]:
                    # Process income statements and other statement types
                    self._process_income_statement(company_cik, statement_type)
                # Balance sheets are skipped (point-in-time snapshots)
            except KeyError as e:
                logger.error(f"Missing field {e} in {statement_type} for {company_cik}")
            except Exception as e:
                logger.error(
                    f"Error processing {statement_type} for {company_cik}: {e}"
                )
                continue

    # ------------------------------------------------------------------
    # In-memory entry point — used by the merged scraper pipeline
    # ------------------------------------------------------------------

    def process_company_from_statements(
        self, company_cik: str, statements: list
    ) -> None:
        """Run quarterly deaccumulation for a company using an in-memory statement list.

        This replaces all source-DB reads in the merged pipeline. ``statements``
        is the slim accumulator list built by the scraper — each entry is a dict
        with at least ``statement_type``, ``reporting_period``, ``data`` (line items),
        and ``_filing_doc`` (filing metadata dict with ``form_type`` and
        ``accession_number``).

        Balance sheets are silently skipped; only cash_flow and income_statement
        types are deaccumulated.
        """
        if not statements:
            return

        # Group by statement_type
        by_type: dict = {}
        for stmt in statements:
            st = stmt.get("statement_type", "")
            by_type.setdefault(st, []).append(stmt)

        for statement_type, stmts in by_type.items():
            try:
                if statement_type.lower() in ("cash_flow", "cashflow", "cashflow"):
                    self._process_cash_flow_from_memory(
                        company_cik, statement_type, stmts
                    )
                elif statement_type.lower() not in ("balancesheet", "balance_sheets"):
                    self._process_income_from_memory(company_cik, statement_type, stmts)
            except Exception as e:
                logger.error(
                    f"Error in quarterly deaccumulation for {company_cik} {statement_type}: {e}",
                    exc_info=True,
                )

    def _build_period_data_from_memory(
        self, company_cik: str, statement_type: str, stmts: list
    ) -> tuple:
        """Convert in-memory slim statement dicts to (period_data, annual_data) lists."""
        period_data: list = []
        annual_data: list = []

        for stmt in stmts:
            filing_doc = stmt.get("_filing_doc", {})
            form_type = filing_doc.get("form_type", filing_doc.get("form", "UNKNOWN"))
            reporting_period = stmt.get("reporting_period", {})
            fiscal_year = reporting_period.get("fiscal_year")
            period_date = reporting_period.get("period_date")

            if not fiscal_year or not period_date:
                continue

            from bson import ObjectId as _OID

            evidence: Dict[str, Optional[Dict[str, Any]]] = {}
            values = self._extract_financial_values(stmt.get("data", []), evidence)

            # Embed cik + statement_type + accession_number into reporting_period
            # so _save_period_data can use them without touching source_db
            enriched_period = dict(reporting_period)
            enriched_period["_cik"] = company_cik
            enriched_period["_statement_type"] = statement_type
            enriched_period["accession_number"] = filing_doc.get(
                "accession_number", filing_doc.get("accessionNumber", "")
            )

            if is_quarterly_form(form_type):
                period_data.append(
                    PeriodData(
                        fiscal_year=fiscal_year,
                        period_date=period_date,
                        form_type=form_type,
                        filing_id=stmt.get("filing_id") or _OID(),
                        statement_id=stmt.get("_id") or _OID(),
                        reporting_period=enriched_period,
                        values=values,
                        is_calculated=False,
                        evidence=evidence,
                    )
                )
            elif _is_annual_form_type(form_type):
                annual_data.append(
                    AnnualData(
                        fiscal_year=fiscal_year,
                        form_type=form_type,
                        filing_id=stmt.get("filing_id") or _OID(),
                        statement_id=stmt.get("_id") or _OID(),
                        reporting_period=enriched_period,
                        values=values,
                    )
                )

        return period_data, annual_data

    def _get_filing_doc_for_statement(self, stmt: dict) -> Optional[object]:
        """Return a minimal Filing-like object from the in-memory filing dict."""
        filing_raw = stmt.get("_filing_doc", {})
        if not filing_raw:
            return None
        from gotham.domain.statements.models import Filing as _Filing
        from bson import ObjectId as _OID

        return _Filing(
            id=filing_raw.get("_id", _OID()),
            form_type=filing_raw.get("form_type", filing_raw.get("form", "UNKNOWN")),
            accession_number=filing_raw.get(
                "accession_number", filing_raw.get("accessionNumber")
            ),
        )

    def _load_db_periods_for_fiscal_year(
        self,
        company_cik: str,
        statement_type: str,
        fiscal_year: int,
        exclude_quarters: Optional[set] = None,
    ) -> List[PeriodData]:
        """Load existing quarterly periods for a fiscal year from concept_values_quarterly.

        When a single quarter (e.g., Q2 or Q3, or cashflow-only) is extracted in the
        current run, the in-memory accumulator only contains that quarter. Loading the
        other quarters (Q1, Q2, Q3) for the same fiscal year from target_db allows
        deaccumulation to compute 3-month individual cash flow figures.
        """
        exclude = set(exclude_quarters or ())
        missing_quarters = [q for q in (1, 2, 3) if q not in exclude]
        if not missing_quarters:
            return []

        stmt_types = (
            ["cashflow", "cash_flow"]
            if str(statement_type).lower() in ("cashflow", "cash_flow")
            else [statement_type]
        )
        canonical_stmt_type = "cashflow" if "cashflow" in stmt_types else statement_type

        try:
            raw_docs = self.quarterly_value_repo.collection.find(
                {
                    "cik": company_cik,
                    "statement_type": {"$in": stmt_types},
                    "reporting_period.fiscal_year": fiscal_year,
                    "reporting_period.quarter": {"$in": missing_quarters},
                    "dimension_value": {"$ne": True},
                }
            )
            docs = list(raw_docs) if raw_docs is not None else []
        except Exception as exc:
            logger.debug(
                f"Could not load DB periods for {company_cik} FY{fiscal_year}: {exc}"
            )
            return []

        if not docs:
            return []

        concept_ids = list(
            {
                d["concept_id"]
                for d in docs
                if isinstance(d, dict) and d.get("concept_id") is not None
            }
        )
        concept_map: Dict[Any, str] = {}
        if concept_ids:
            try:
                for cdoc in self.quarterly_concept_repo.collection.find(
                    {"_id": {"$in": concept_ids}}, {"concept": 1}
                ):
                    if isinstance(cdoc, dict) and cdoc.get("concept"):
                        concept_map[cdoc["_id"]] = cdoc["concept"]
                missing_cids = [cid for cid in concept_ids if cid not in concept_map]
                if missing_cids:
                    for cdoc in self.annual_concept_repo.collection.find(
                        {"_id": {"$in": missing_cids}}, {"concept": 1}
                    ):
                        if isinstance(cdoc, dict) and cdoc.get("concept"):
                            concept_map[cdoc["_id"]] = cdoc["concept"]
            except Exception as exc:
                logger.debug(f"Could not resolve concept names for DB periods: {exc}")
                return []

        by_quarter: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for d in docs:
            if not isinstance(d, dict):
                continue
            q = (d.get("reporting_period") or {}).get("quarter")
            if q in (1, 2, 3):
                by_quarter[int(q)].append(d)

        loaded_periods: List[PeriodData] = []
        for q in sorted(by_quarter.keys()):
            q_docs = by_quarter[q]
            # Pick canonical period_date (most frequent among docs in this quarter)
            pd_counts: Dict[str, int] = {}
            rep_rp: Dict[str, Any] = {}
            rep_acc: Optional[str] = None
            for d in q_docs:
                rp = d.get("reporting_period") or {}
                pd = rp.get("period_date")
                if pd:
                    pd_counts[pd] = pd_counts.get(pd, 0) + 1
                if not rep_rp and rp:
                    rep_rp = dict(rp)
                if not rep_acc and d.get("accession_number"):
                    rep_acc = d.get("accession_number")

            period_date = (
                max(pd_counts.items(), key=lambda x: x[1])[0]
                if pd_counts
                else rep_rp.get("period_date") or f"{fiscal_year}-0{q * 3}-28"
            )

            values: Dict[str, float] = {}
            calculated_keys: Dict[str, bool] = {}
            db_evidence: Dict[str, Optional[Dict[str, Any]]] = {}
            for d in q_docs:
                cname = concept_map.get(d.get("concept_id"))
                val = d.get("value")
                if not cname or val is None:
                    continue
                try:
                    num_val = float(val)
                except (ValueError, TypeError):
                    continue
                vkey = f"{cname}_{period_date}"
                values[vkey] = num_val
                calculated_keys[vkey] = bool(d.get("calculated"))
                db_evidence[vkey] = evidence_of(d)

            if not values:
                continue

            enriched_rp = dict(rep_rp)
            enriched_rp["fiscal_year"] = fiscal_year
            enriched_rp["quarter"] = q
            enriched_rp["period_date"] = period_date
            enriched_rp["_cik"] = company_cik
            enriched_rp["_statement_type"] = canonical_stmt_type
            if rep_acc:
                enriched_rp["accession_number"] = rep_acc

            all_calc = bool(calculated_keys) and all(calculated_keys.values())
            loaded_periods.append(
                PeriodData(
                    fiscal_year=fiscal_year,
                    period_date=period_date,
                    form_type="10-Q",
                    filing_id=ObjectId(),
                    statement_id=ObjectId(),
                    reporting_period=enriched_rp,
                    values=values,
                    is_calculated=all_calc,
                    calculated_keys=calculated_keys,
                    evidence=db_evidence,
                )
            )

        return loaded_periods

    def deaccumulate_company_cashflow_in_db(
        self,
        company_cik: str,
        fiscal_year: Optional[int] = None,
    ) -> int:
        """Deaccumulate quarterly cash-flow values directly in target_db (concept_values_quarterly).

        Useful both as a repair/backfill entrypoint and when source_db is not used.
        Returns the number of fiscal years processed.
        """
        match_query: Dict[str, Any] = {
            "cik": company_cik,
            "statement_type": {"$in": ["cashflow", "cash_flow"]},
            "dimension_value": {"$ne": True},
        }
        if fiscal_year is not None:
            match_query["reporting_period.fiscal_year"] = fiscal_year

        fys = sorted(
            fy
            for fy in self.quarterly_value_repo.collection.distinct(
                "reporting_period.fiscal_year", match_query
            )
            if isinstance(fy, int)
        )
        years_processed = 0
        for fy in fys:
            periods = self._load_db_periods_for_fiscal_year(
                company_cik, "cashflow", fy, exclude_quarters=set()
            )
            if not periods:
                continue
            individual_periods = self._deaccumulate_periods(periods)
            for period in individual_periods:
                self._save_period_data(period, is_calculated=True)
            years_processed += 1
        return years_processed

    def _process_cash_flow_from_memory(
        self, company_cik: str, statement_type: str, stmts: list
    ) -> None:
        """Deaccumulate cash-flow statements from in-memory slim dicts, augmented with DB periods."""
        period_data, annual_data = self._build_period_data_from_memory(
            company_cik, statement_type, stmts
        )
        data_by_year = self._group_by_fiscal_year(period_data, annual_data)

        # Build a stmt-id → filing-doc map for _save_period_data
        self._memory_filing_map = {
            str(stmt.get("_id", "")): self._get_filing_doc_for_statement(stmt)
            for stmt in stmts
        }
        already_saved_quarters_by_fy: Dict[int, set] = {}
        for stmt in stmts:
            if stmt.get("_already_saved_calculated"):
                rp = stmt.get("reporting_period") or {}
                fy = rp.get("fiscal_year")
                q = rp.get("quarter")
                if fy is not None and q is not None:
                    already_saved_quarters_by_fy.setdefault(int(fy), set()).add(int(q))

        for fiscal_year, year_data in data_by_year.items():
            periods = list(year_data["periods"])
            in_memory_quarters = {
                p.reporting_period.get("quarter")
                for p in periods
                if (p.reporting_period or {}).get("quarter") is not None
            }
            max_in_memory_q = max(
                (int(q) for q in in_memory_quarters if isinstance(q, int)),
                default=3,
            )
            # Augment with prior quarters (q <= max_in_memory_q) of the same fiscal year from DB
            # so single-quarter or partial runs can deaccumulate Q2 and Q3 without touching later
            # quarters that have not yet been reloaded.
            exclude_quarters = set(in_memory_quarters) | {
                q for q in (1, 2, 3) if q > max_in_memory_q
            }
            db_periods = self._load_db_periods_for_fiscal_year(
                company_cik,
                statement_type,
                fiscal_year,
                exclude_quarters=exclude_quarters,
            )
            db_calculated_quarters = {
                (p.reporting_period or {}).get("quarter")
                for p in db_periods
                if p.is_calculated
                and (p.reporting_period or {}).get("quarter") is not None
            }
            if db_periods:
                periods.extend(db_periods)
                periods.sort(
                    key=lambda x: (
                        (x.reporting_period or {}).get("quarter") or 0,
                        x.period_date,
                    )
                )

            if not periods:
                continue
            is_cumulative = self._detect_cumulative_pattern(periods)
            individual_periods = self._deaccumulate_periods(periods)
            skip_save_quarters = (
                already_saved_quarters_by_fy.get(fiscal_year, set())
                | db_calculated_quarters
            )
            for period in individual_periods:
                q_num = (period.reporting_period or {}).get("quarter")
                if q_num in skip_save_quarters:
                    continue
                self._save_period_data(period, is_calculated=True)

            for period in individual_periods:
                add_cash_flow_lines(
                    self.quarterly_value_repo.collection,
                    self.quarterly_concept_repo.collection,
                    company_cik,
                    fiscal_year,
                    (period.reporting_period or {}).get("quarter"),
                )

        self._memory_filing_map = {}

    def _process_income_from_memory(
        self, company_cik: str, statement_type: str, stmts: list
    ) -> None:
        """Save income-statement periods from in-memory slim dicts."""
        period_data, _ = self._build_period_data_from_memory(
            company_cik, statement_type, stmts
        )

        self._memory_filing_map = {
            str(stmt.get("_id", "")): self._get_filing_doc_for_statement(stmt)
            for stmt in stmts
        }

        data_by_year = self._group_by_fiscal_year(period_data, [])
        for fiscal_year, year_data in data_by_year.items():
            for period in year_data["periods"]:
                self._save_period_data(period, is_calculated=True)

        self._memory_filing_map = {}

    def _process_cash_flow_statement(
        self, company_cik: str, statement_type: str
    ) -> None:
        """Process cash flow statements with clean deaccumulation logic.

        Standard cashflow pattern in source DB:
        - Q1: Individual deaccumulative values (already correct)
        - Q2: Cumulative (Q1 individual + Q2 individual)
        - Q3: Cumulative (Q1 individual + Q2 individual + Q3 individual)

        Target DB receives only individual deaccumulative values:
        - Q1: Preserved as-is
        - Q2: Q2_cumulative - Q1_individual
        - Q3: Q3_cumulative - (Q1_individual + Q2_individual)
        """
        logger.info(
            f"Processing cashflow for {company_cik} using clean deaccumulation logic"
        )

        # Get period and annual data
        period_data, annual_data = self._get_filing_data(company_cik, statement_type)
        if not period_data and not annual_data:
            # Fallback to deaccumulating directly in target_db when source_db is empty
            self.deaccumulate_company_cashflow_in_db(company_cik)
            return

        # Group by fiscal year
        data_by_year = self._group_by_fiscal_year(period_data, annual_data)

        for fiscal_year, year_data in data_by_year.items():
            periods = list(year_data["periods"])
            annual = year_data["annual"]

            in_memory_quarters = {
                p.reporting_period.get("quarter")
                for p in periods
                if (p.reporting_period or {}).get("quarter") is not None
            }
            db_periods = self._load_db_periods_for_fiscal_year(
                company_cik,
                statement_type,
                fiscal_year,
                exclude_quarters=in_memory_quarters,
            )
            if db_periods:
                periods.extend(db_periods)
                periods.sort(
                    key=lambda x: (
                        (x.reporting_period or {}).get("quarter") or 0,
                        x.period_date,
                    )
                )

            if not periods:
                continue

            logger.info(
                f"Processing cashflow {fiscal_year} with {len(periods)} periods"
            )

            # Step 1: Always assume standard cumulative pattern for cashflow
            is_cumulative = self._detect_cumulative_pattern(periods)

            # Step 2: Apply clean deaccumulation logic
            individual_periods = self._deaccumulate_periods(periods)

            # Step 3: Save ONLY individual deaccumulative values to target database
            for period in individual_periods:
                self._save_period_data(period, is_calculated=True)

    def _process_income_statement(self, company_cik: str, statement_type: str) -> None:
        """Process income statements.

        Income statements are typically individual quarters already, so we save them
        as calculated to maintain consistency with cash flow processing.
        """
        logger.info(f"Processing income statement for {company_cik}")

        # Get period and annual data
        period_data, annual_data = self._get_filing_data(company_cik, statement_type)

        # Group by fiscal year
        data_by_year = self._group_by_fiscal_year(period_data, annual_data)

        for fiscal_year, year_data in data_by_year.items():
            periods = year_data["periods"]
            annual = year_data["annual"]

            # Save income statement periods as calculated (they're already individual)
            for period in periods:
                self._save_period_data(period, is_calculated=True)

    def _get_filing_data(
        self, company_cik: str, statement_type: str
    ) -> Tuple[List[PeriodData], List[AnnualData]]:
        """Get period and annual filing data for a company and statement type."""
        source_db = self.db_connection.source_db

        # Get statements with filing information
        pipeline = [
            {"$match": {"cik": company_cik, "statement_type": statement_type}},
            {
                "$lookup": {
                    "from": "filings",
                    "localField": "filing_id",
                    "foreignField": "_id",
                    "as": "filing_info",
                }
            },
            {"$unwind": "$filing_info"},
            {"$match": {"filing_info.form_type": {"$in": ["10-Q", "10-K"]}}},
            {
                "$sort": {
                    "reporting_period.fiscal_year": 1,
                    "reporting_period.period_date": 1,
                }
            },
        ]

        statements = list(source_db["financial_statements"].aggregate(pipeline))

        # Debug: Log what form types we found
        form_types = {}
        for stmt in statements:
            form_type = stmt["filing_info"]["form_type"]
            form_types[form_type] = form_types.get(form_type, 0) + 1

        logger.info(f"Found filings for {company_cik} {statement_type}: {form_types}")

        period_data = []
        annual_data = []

        for stmt in statements:
            form_type = stmt["filing_info"]["form_type"]
            reporting_period = stmt.get("reporting_period", {})

            if not reporting_period:
                continue

            # Use existing fiscal year from source database (no calculation needed)
            fiscal_year = reporting_period.get("fiscal_year")
            period_date = reporting_period.get("period_date")

            if not fiscal_year:
                logger.warning(
                    f"No fiscal_year found in reporting_period for statement {stmt['_id']}"
                )
                continue

            if not period_date:
                logger.warning(
                    f"No period_date found in reporting_period for statement {stmt['_id']}"
                )
                continue

            # Extract financial values - use 'data' field from database
            financial_data = stmt.get("data", stmt.get("financial_data", []))
            values = self._extract_financial_values(financial_data)

            # Debug: Log how many values were extracted
            logger.debug(
                f"Extracted {len(values)} values from {form_type} {period_date}"
            )

            if is_quarterly_form(form_type):
                period_data.append(
                    PeriodData(
                        fiscal_year=fiscal_year,
                        period_date=period_date,
                        form_type=form_type,
                        filing_id=stmt["filing_id"],
                        statement_id=stmt["_id"],
                        reporting_period=reporting_period,
                        values=values,
                        is_calculated=False,
                    )
                )
            elif _is_annual_form_type(form_type):
                annual_data.append(
                    AnnualData(
                        fiscal_year=fiscal_year,
                        form_type=form_type,
                        filing_id=stmt["filing_id"],
                        statement_id=stmt["_id"],
                        reporting_period=reporting_period,
                        values=values,
                    )
                )

        logger.info(
            f"Processed {len(period_data)} quarterly periods and {len(annual_data)} annual statements"
        )
        return period_data, annual_data

    def _normalize_period_key(self, period_key: str) -> str:
        """Normalize period key to extract just the date portion.

        Handles both formats:
        - "2025-03-31" -> "2025-03-31"
        - "2025-03-31 (Q1)" -> "2025-03-31"
        """
        import re

        # Extract just the date part (YYYY-MM-DD) from the key
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", period_key.strip())
        return match.group(1) if match else period_key

    def _extract_financial_values(
        self,
        financial_data: List[Dict],
        evidence_out: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    ) -> Dict[str, float]:
        """Extract financial values from financial data - Updated for new data structure.

        New data structure: Each item represents one fact for one period:
        {
            "concept": "us-gaap:SomeConcept",
            "value": 123456,
            "period": "2024-12-29 00:00:00"
        }
        """
        from datetime import datetime

        values = {}

        for item in financial_data:
            concept = item.get("concept")
            value = item.get("value")
            period = item.get("period")

            # Skip items without required fields
            if not concept or value is None or not period:
                continue

            # Skip abstract items (they don't have values)
            if item.get("abstract", False):
                continue

            try:
                # Convert period to date string format (YYYY-MM-DD)
                if isinstance(period, str):
                    # Handle period like "2024-12-29 00:00:00"
                    period_date = datetime.strptime(period.split(" ")[0], "%Y-%m-%d")
                else:
                    # Handle datetime objects
                    period_date = period

                period_str = period_date.strftime("%Y-%m-%d")

                # Convert value to float
                numeric_value = float(value)

                # Create value key in expected format: concept_date
                value_key = f"{concept}_{period_str}"
                values[value_key] = numeric_value
                if evidence_out is not None:
                    evidence_out[value_key] = evidence_of(item)

            except (ValueError, TypeError, AttributeError) as e:
                logger.debug(f"Error processing financial value: {e}")
                continue

        # Debug logging
        total_items = len(financial_data)
        abstract_items = sum(
            1 for item in financial_data if item.get("abstract", False)
        )

        logger.debug(
            f"Financial data extraction: {total_items} total items, {abstract_items} abstract items, {len(values)} values extracted"
        )

        if len(values) == 0 and total_items > 0:
            # Sample the first few non-abstract items to see what we have
            non_abstract = [
                item for item in financial_data[:5] if not item.get("abstract", False)
            ]
            for i, item in enumerate(non_abstract):
                logger.warning(
                    f"Sample item {i}: concept={item.get('concept')}, value={item.get('value')}, period={item.get('period')}"
                )

        return values

    def _group_by_fiscal_year(
        self, period_data: List[PeriodData], annual_data: List[AnnualData]
    ) -> Dict[int, Dict[str, Any]]:
        """Group period and annual data by fiscal year."""
        data_by_year: Dict[int, Dict[str, Any]] = {}

        # Initialize each fiscal year data structure
        for p_data in period_data:
            if p_data.fiscal_year:
                if p_data.fiscal_year not in data_by_year:
                    data_by_year[p_data.fiscal_year] = {"periods": [], "annual": None}
                data_by_year[p_data.fiscal_year]["periods"].append(p_data)

        for a_data in annual_data:
            if a_data.fiscal_year:
                if a_data.fiscal_year not in data_by_year:
                    data_by_year[a_data.fiscal_year] = {"periods": [], "annual": None}
                data_by_year[a_data.fiscal_year]["annual"] = a_data

        # Sort periods by date within each fiscal year
        for fiscal_year, year_data in data_by_year.items():
            year_data["periods"].sort(key=lambda x: x.period_date)

        return data_by_year

    def _detect_cumulative_pattern(self, periods: List[PeriodData]) -> bool:
        """For cashflow statements, always assume the standard SEC pattern.

        Standard cashflow pattern:
        - Q1: Individual quarter value (deaccumulative)
        - Q2: Cumulative (Q1 individual + Q2 individual)
        - Q3: Cumulative (Q1 individual + Q2 individual + Q3 individual)

        This is the standard pattern in SEC filings and should be the default assumption.
        """
        if len(periods) < 2:
            return False

        logger.info("Using standard cashflow pattern: Q1 individual, Q2+ cumulative")
        return True

    def _deaccumulate_periods(self, periods: List[PeriodData]) -> List[PeriodData]:
        """Convert cumulative periods to individual deaccumulative periods.

        Clean deaccumulation logic:
        - Q1: Individual (keep as-is) - already deaccumulative
        - Q2: Q2_individual = Q2_cumulative - Q1_individual
        - Q3: Q3_individual = Q3_cumulative - (Q1_individual + Q2_individual)

        Supports both full-year in-memory runs and single-quarter / partial runs
        augmented with DB-loaded periods (where prior quarters in DB may already have
        calculated=True or may still be raw cumulative with calculated=False).
        """
        sorted_periods = sorted(
            periods,
            key=lambda x: (
                (x.reporting_period or {}).get("quarter") or 0,
                x.period_date,
            ),
        )
        individual_periods: List[PeriodData] = []

        logger.info(
            f"Deaccumulating {len(sorted_periods)} cashflow periods using clean logic"
        )

        # Determine whether explicit quarter numbers (1, 2, 3) are present
        explicit_quarters = [
            (p.reporting_period or {}).get("quarter")
            for p in sorted_periods
            if (p.reporting_period or {}).get("quarter") in (1, 2, 3)
        ]
        use_explicit_quarters = (
            len(explicit_quarters) == len(sorted_periods) and len(sorted_periods) > 0
        )

        if use_explicit_quarters:
            # Deduplicate by quarter (prefer in-memory / un-calculated or latest period)
            by_q: Dict[int, PeriodData] = {}
            for p in sorted_periods:
                q = int(p.reporting_period["quarter"])
                if q not in by_q or not p.is_calculated:
                    by_q[q] = p
            sorted_periods = [by_q[q] for q in sorted(by_q.keys())]
            has_q1 = 1 in by_q
            has_q2 = 2 in by_q
        else:
            has_q1 = len(sorted_periods) >= 1
            has_q2 = len(sorted_periods) >= 2

        q1_individual: Dict[str, float] = {}
        q2_individual: Dict[str, float] = {}
        q2_cumulative: Dict[str, float] = {}
        # D6 (D-134): evidence of each individual value, and the inputs of
        # each Q2 cumulative value, so every output carries its derivation.
        q1_ev: Dict[str, Optional[Dict[str, Any]]] = {}
        q2_ev: Dict[str, Optional[Dict[str, Any]]] = {}
        q2_cum_inputs: Dict[str, List[Dict[str, Any]]] = {}

        def prior_input(
            role: str,
            period: PeriodData,
            values: Dict[str, float],
            evidence: Dict[str, Optional[Dict[str, Any]]],
            base: str,
            quarter: int,
        ) -> Dict[str, Any]:
            if base in values:
                return _input(
                    role, period, values[base], evidence.get(base), quarter=quarter
                )
            return _input(role, period, 0.0, dict(NOT_REPORTED), quarter=quarter)

        for i, period in enumerate(sorted_periods):
            quarter_num = (
                int(period.reporting_period["quarter"])
                if use_explicit_quarters
                else (i + 1)
            )

            if quarter_num == 1:
                # Q1 is always a 3-month individual period
                q1_out_ev: Dict[str, Optional[Dict[str, Any]]] = {}
                for value_key, value in period.values.items():
                    base_concept = self._get_base_concept(value_key)
                    q1_individual[base_concept] = value
                    q1_ev[base_concept] = _ev(period, value_key)
                    q1_out_ev[value_key] = q1_ev[base_concept]

                individual_periods.append(
                    PeriodData(
                        fiscal_year=period.fiscal_year,
                        period_date=period.period_date,
                        form_type=period.form_type,
                        filing_id=period.filing_id,
                        statement_id=period.statement_id,
                        reporting_period=period.reporting_period,
                        values=dict(period.values),
                        is_calculated=True,
                        evidence=q1_out_ev,
                    )
                )
                logger.info(
                    f"Q1 ({period.period_date}): kept as individual deaccumulative"
                )

            elif quarter_num == 2:
                individual_values: Dict[str, float] = {}
                out_ev: Dict[str, Optional[Dict[str, Any]]] = {}
                for value_key, raw_val in period.values.items():
                    base_concept = self._get_base_concept(value_key)
                    if is_balance(_ev(period, value_key)):
                        individual_values[value_key] = raw_val
                        out_ev[value_key] = _ev(period, value_key)
                        continue
                    is_val_calc = (
                        period.calculated_keys.get(value_key, period.is_calculated)
                        if period.calculated_keys is not None
                        else period.is_calculated
                    )
                    if is_val_calc:
                        # Loaded from DB where calculated=True -> already 3-month Q2 individual value
                        ind_val = raw_val
                        q2_individual[base_concept] = ind_val
                        q2_ev[base_concept] = _ev(period, value_key)
                        if has_q1:
                            q2_cumulative[base_concept] = (
                                q1_individual.get(base_concept, 0.0) + ind_val
                            )
                            q2_cum_inputs[base_concept] = [
                                prior_input(
                                    "q1", period, q1_individual, q1_ev, base_concept, 1
                                ),
                                _input("q2", period, ind_val, q2_ev[base_concept]),
                            ]
                        individual_values[value_key] = ind_val
                        out_ev[value_key] = q2_ev[base_concept]
                    else:
                        # Raw 6-month YTD cumulative value
                        q2_cumulative[base_concept] = raw_val
                        ytd_input = _input(
                            "q2_ytd", period, raw_val, _ev(period, value_key)
                        )
                        q2_cum_inputs[base_concept] = [ytd_input]
                        if has_q1:
                            q1_val = q1_individual.get(base_concept, 0.0)
                            ind_val = quarter_from_ytd(raw_val, [q1_val])
                            q2_individual[base_concept] = ind_val
                            q2_ev[base_concept] = _wrap(
                                derivation(
                                    "quarter_from_ytd",
                                    [
                                        ytd_input,
                                        prior_input(
                                            "q1",
                                            period,
                                            q1_individual,
                                            q1_ev,
                                            base_concept,
                                            1,
                                        ),
                                    ],
                                )
                            )
                            individual_values[value_key] = ind_val
                            out_ev[value_key] = q2_ev[base_concept]
                            logger.debug(
                                f"Q2 {base_concept}: {raw_val:,.0f} (cumulative) -> {ind_val:,.0f} (individual)"
                            )

                if individual_values:
                    individual_periods.append(
                        PeriodData(
                            fiscal_year=period.fiscal_year,
                            period_date=period.period_date,
                            form_type=period.form_type,
                            filing_id=period.filing_id,
                            statement_id=period.statement_id,
                            reporting_period=period.reporting_period,
                            values=individual_values,
                            is_calculated=True,
                            evidence=out_ev,
                        )
                    )
                    logger.info(
                        f"Q2 ({period.period_date}): deaccumulated to individual values"
                    )
                else:
                    logger.warning(
                        f"Skipping Q2 ({period.period_date}) deaccumulation: Q1 data is missing"
                    )

            else:
                # Q3 (9-month YTD cumulative -> 3-month individual)
                individual_values = {}
                out_ev = {}
                for value_key, raw_val in period.values.items():
                    base_concept = self._get_base_concept(value_key)
                    if is_balance(_ev(period, value_key)):
                        individual_values[value_key] = raw_val
                        out_ev[value_key] = _ev(period, value_key)
                        continue
                    is_val_calc = (
                        period.calculated_keys.get(value_key, period.is_calculated)
                        if period.calculated_keys is not None
                        else period.is_calculated
                    )
                    if is_val_calc:
                        # Loaded from DB where calculated=True -> already 3-month Q3 individual value
                        individual_values[value_key] = raw_val
                        out_ev[value_key] = _ev(period, value_key)
                    else:
                        ytd_input = _input(
                            f"q{quarter_num}_ytd",
                            period,
                            raw_val,
                            _ev(period, value_key),
                        )
                        if has_q1 and has_q2:
                            ind_val = quarter_from_ytd(
                                raw_val,
                                [
                                    q1_individual.get(base_concept, 0.0),
                                    q2_individual.get(base_concept, 0.0),
                                ],
                            )
                            individual_values[value_key] = ind_val
                            out_ev[value_key] = _wrap(
                                derivation(
                                    "quarter_from_ytd",
                                    [
                                        ytd_input,
                                        prior_input(
                                            "q1",
                                            period,
                                            q1_individual,
                                            q1_ev,
                                            base_concept,
                                            1,
                                        ),
                                        prior_input(
                                            "q2",
                                            period,
                                            q2_individual,
                                            q2_ev,
                                            base_concept,
                                            2,
                                        ),
                                    ],
                                )
                            )
                            logger.debug(
                                f"Q{quarter_num} {base_concept}: {raw_val:,.0f} (cumulative) -> {ind_val:,.0f} (individual)"
                            )
                        elif has_q2 and base_concept in q2_cumulative:
                            ind_val = quarter_from_ytd(
                                raw_val, [q2_cumulative.get(base_concept, 0.0)]
                            )
                            individual_values[value_key] = ind_val
                            out_ev[value_key] = _wrap(
                                derivation(
                                    "quarter_from_ytd",
                                    [ytd_input]
                                    + list(q2_cum_inputs.get(base_concept) or []),
                                )
                                if q2_cum_inputs.get(base_concept)
                                else None
                            )
                            logger.debug(
                                f"Q{quarter_num} {base_concept}: {raw_val:,.0f} (cumulative) -> {ind_val:,.0f} (individual via Q2_cum)"
                            )

                if individual_values:
                    individual_periods.append(
                        PeriodData(
                            fiscal_year=period.fiscal_year,
                            period_date=period.period_date,
                            form_type=period.form_type,
                            filing_id=period.filing_id,
                            statement_id=period.statement_id,
                            reporting_period=period.reporting_period,
                            values=individual_values,
                            is_calculated=True,
                            evidence=out_ev,
                        )
                    )
                    logger.info(
                        f"Q{quarter_num} ({period.period_date}): deaccumulated to individual values"
                    )
                else:
                    logger.warning(
                        f"Skipping Q{quarter_num} ({period.period_date}) deaccumulation: prior quarter data is missing"
                    )

        logger.info(
            f"Successfully converted {len(individual_periods)} periods to individual deaccumulative values"
        )
        return individual_periods

    def _get_or_set_canonical_period_date(
        self,
        company_cik: str,
        statement_type: str,
        fiscal_year: int,
        quarter: int,
        default_period_date: str,
    ) -> str:
        """
        Get or set a canonical period_date for a given (company, statement_type, fiscal_year, quarter).

        This ensures all concept values for the same fiscal period have the same period_date,
        even if they come from different filings (e.g., 10-Q + 10-Q/A amendment).

        The canonical period_date is determined by:
        1. If cache has a value for this fiscal period, use it
        2. Otherwise, query existing values in DB for this fiscal period
        3. Use the most common period_date from existing data
        4. If no existing data, use the default (current filing's report_date)
        5. Cache the result for future use

        Args:
            company_cik: Company CIK number
            statement_type: Financial statement type (income_statement, balance_sheet, etc.)
            fiscal_year: Fiscal year
            quarter: Quarter number (1-4)
            default_period_date: Default period_date from current filing

        Returns:
            Canonical period_date string (YYYY-MM-DD format)
        """
        cache_key = (company_cik, statement_type, fiscal_year, quarter)

        # Check cache first
        if cache_key in self._canonical_period_date_cache:
            return self._canonical_period_date_cache[cache_key]

        # When extracting from a filing, the filing's report/period date has priority
        if default_period_date:
            self._canonical_period_date_cache[cache_key] = default_period_date
            return default_period_date

        # Query existing values for this fiscal period
        existing_values = list(
            self.quarterly_value_repo.collection.find(
                {
                    "cik": company_cik,
                    "statement_type": statement_type,
                    "reporting_period.fiscal_year": fiscal_year,
                    "reporting_period.quarter": quarter,
                },
                {"reporting_period.period_date": 1},
            ).limit(100)
        )  # Limit to avoid loading too much data

        if not existing_values:
            # No existing data, use the default (current filing's report_date)
            canonical_date = default_period_date
        else:
            # Find the most common period_date
            period_date_counts: Dict[str, int] = {}
            for val in existing_values:
                pd = val.get("reporting_period", {}).get("period_date")
                if pd:
                    period_date_counts[pd] = period_date_counts.get(pd, 0) + 1

            if not period_date_counts:
                canonical_date = default_period_date
            else:
                # Return the most common period_date
                canonical_date = max(period_date_counts.items(), key=lambda x: x[1])[0]

        # Cache the result
        self._canonical_period_date_cache[cache_key] = canonical_date

        return canonical_date

    def _save_period_data(
        self, period_data: PeriodData, is_calculated: bool = False
    ) -> None:
        """Save period data to the normalized database with retries.

        D6 (D-134): a value is written only with a verified derivation: every
        input it is computed from passed the SEC gate. It is stored with a
        ``derived`` record of those inputs; any other value is withheld.
        """
        withheld = 0
        try:
            # Prefer values embedded by _build_period_data_from_memory (merged pipeline),
            # otherwise fall back to source-DB reads (legacy standalone runs).
            rp = period_data.reporting_period or {}
            company_cik = rp.get("_cik") or self._extract_cik_from_period_data(
                period_data
            )
            statement_type = rp.get(
                "_statement_type"
            ) or self._extract_statement_type_from_period_data(period_data)

            if not company_cik or not statement_type:
                logger.error(
                    f"Cannot extract company CIK ({company_cik}) or statement type ({statement_type})"
                )
                return

            logger.debug(
                f"Attempting to save {len(period_data.values)} values for {company_cik} {statement_type}"
            )

            saved_count = 0
            skipped_no_concept = 0
            skipped_exists = 0
            # Read after the loop; stays None when every value is withheld.
            filing_doc = None

            for value_key, value in period_data.values.items():
                derived = self._derivation_for(period_data, value_key, value)
                if derived is None:
                    withheld += 1
                    continue
                # Extract concept from value key - concept is everything before the last underscore
                # which represents the date part
                concept = self._extract_concept_from_value_key(value_key)
                if not concept:
                    logger.warning(
                        f"Could not extract concept from value key: {value_key}"
                    )
                    continue

                # Retry logic for database operations
                for attempt in range(3):
                    try:
                        # Convert underscore format to colon format for lookup
                        concept_lookup = (
                            concept.replace("_", ":") if "_" in concept else concept
                        )

                        # Find concept in either annual or quarterly collections
                        concept_doc = self._find_concept_in_any_collection(
                            company_cik, statement_type, concept_lookup
                        )

                        if not concept_doc:
                            logger.debug(
                                f"Concept {concept} not found for {company_cik} {statement_type}, skipping"
                            )
                            skipped_no_concept += 1
                            break

                        # Get filing information for accession_number.
                        # Prefer accession_number already embedded in reporting_period (merged pipeline).
                        # Fall back to _memory_filing_map, then skip (never read source_db).
                        # Normalize period_date to ensure consistency for the same fiscal period
                        # This prevents duplicate period columns when the same fiscal period has slightly different dates
                        clean_reporting_period = (
                            period_data.reporting_period.copy()
                            if hasattr(period_data.reporting_period, "copy")
                            else dict(period_data.reporting_period)
                        )

                        # Normalize period_date to canonical value for this fiscal period
                        quarter = clean_reporting_period.get("quarter")
                        if quarter is not None:
                            canonical_period_date = (
                                self._get_or_set_canonical_period_date(
                                    company_cik=company_cik,
                                    statement_type=statement_type,
                                    fiscal_year=period_data.fiscal_year,
                                    quarter=quarter,
                                    default_period_date=clean_reporting_period.get(
                                        "period_date", period_data.period_date
                                    ),
                                )
                            )
                            clean_reporting_period["period_date"] = (
                                canonical_period_date
                            )

                        filing_doc = None
                        if (
                            "accession_number" not in clean_reporting_period
                            or not clean_reporting_period.get("accession_number")
                        ):
                            filing_doc = getattr(self, "_memory_filing_map", {}).get(
                                str(period_data.statement_id)
                            )
                            if filing_doc and filing_doc.accession_number:
                                clean_reporting_period["accession_number"] = (
                                    filing_doc.accession_number
                                )

                        accession_number = clean_reporting_period.get(
                            "accession_number"
                        )

                        # Keep only canonical fields in reporting_period
                        _ALLOWED_RP_KEYS = {
                            "end_date",
                            "period_date",
                            "fiscal_year",
                            "quarter",
                        }
                        clean_reporting_period = {
                            k: v
                            for k, v in clean_reporting_period.items()
                            if k in _ALLOWED_RP_KEYS
                        }

                        value_doc = ValueDocument(
                            concept_id=concept_doc["_id"],
                            company_cik=company_cik,
                            statement_type=statement_type,
                            form_type="10-Q",
                            reporting_period=clean_reporting_period,
                            value=value,
                            created_at=datetime.now(),
                            accession_number=accession_number,
                        )

                        value_doc_dict = value_doc.to_dict()
                        value_doc_dict["calculated"] = is_calculated
                        value_doc_dict["derived"] = derived
                        value_doc_dict.pop("_id", None)

                        # FIX: unique-key query no longer includes period_date (caused
                        # 1-day off-by-one duplicates in 52/53-week fiscal calendars) and
                        # now includes quarter (was previously missing, causing wrong-quarter
                        # matches / skipped inserts).
                        # Note: idx_unique_value on concept_values_quarterly is on
                        # (cik, concept_id, reporting_period.fiscal_year, reporting_period.quarter)
                        # WITHOUT calculated.
                        unique_query: Dict[str, Any] = {
                            "concept_id": concept_doc["_id"],
                            "cik": company_cik,
                            "dimension_value": False,
                            "reporting_period.fiscal_year": period_data.fiscal_year,
                        }
                        _query_quarter = period_data.reporting_period.get("quarter")
                        if _query_quarter is not None:
                            unique_query["reporting_period.quarter"] = _query_quarter

                        query = dict(unique_query)
                        query.pop("dimension_value", None)
                        query["calculated"] = is_calculated

                        period_date = period_data.reporting_period.get("period_date")

                        # REDUNDANCY FIX: a calculated row is only worth storing when it
                        # DIFFERS from the as-reported value.  Income statements (already
                        # individual quarters) produce a calculated value identical to the
                        # reported one — storing it just duplicates the row.
                        #
                        # CASH FLOW IS DELIBERATELY EXCLUDED: the deaccumulated cash-flow
                        # series (Q1..Q4) must stay COMPLETE so downstream consumers can read
                        # the full individual-quarter series via calculated=True.  Q1 cash flow
                        # equals its reported value but must still be persisted as calculated
                        # so the series has no gap.  Only Q2/Q3 differ, but we keep all of them.
                        _is_cash_flow = str(statement_type).lower() in (
                            "cash_flow",
                            "cashflow",
                            "cashflow",
                        )
                        if is_calculated and not _is_cash_flow:
                            reported_query = {
                                "concept_id": concept_doc["_id"],
                                "cik": company_cik,
                                "reporting_period.fiscal_year": period_data.fiscal_year,
                                "calculated": False,
                            }
                            # Match by quarter rather than period_date to avoid 1-day
                            # off-by-one mismatches in 52/53-week fiscal calendars
                            # (e.g. LEVI Q1 FY2026: reported row has 2026-03-02,
                            # quarterly-service PeriodData has 2026-03-01).
                            _q = period_data.reporting_period.get("quarter")
                            if _q is not None:
                                reported_query["reporting_period.quarter"] = _q
                            elif period_date:
                                reported_query["reporting_period.period_date"] = (
                                    period_date
                                )
                            reported = self.quarterly_value_repo.collection.find_one(
                                reported_query
                            )
                            if reported is not None and reported.get("value") == value:
                                logger.debug(
                                    f"Skipping redundant calculated value for {concept} on "
                                    f"{period_date} (equals as-reported value)"
                                )
                                skipped_exists += 1
                                break

                        # FIX: atomic insert + DuplicateKeyError catch instead of
                        # non-atomic find_one() then insert_one() (race condition source).
                        # When persist_statement_bundle has already inserted the raw YTD
                        # row with calculated=False, idx_unique_value raises DuplicateKeyError.
                        # For cash flow deaccumulation (is_calculated=True), we must update
                        # that existing row in place with the deaccumulated 3-month value
                        # and calculated=True.
                        try:
                            self.quarterly_value_repo.collection.insert_one(
                                value_doc_dict
                            )
                            saved_count += 1
                            logger.debug(
                                f"Saved {'calculated' if is_calculated else 'original'} value for {concept}"
                            )
                        except runtime().duplicate_key_error:
                            existing = self.quarterly_value_repo.collection.find_one(
                                unique_query
                            ) or self.quarterly_value_repo.collection.find_one(query)
                            if existing:
                                existing_val = existing.get("value")
                                try:
                                    val_differs = existing_val is None or (
                                        value is not None
                                        and abs(float(existing_val) - float(value))
                                        > max(abs(float(value)) * 1e-6, 1.0)
                                    )
                                except (TypeError, ValueError):
                                    val_differs = existing_val != value

                                update_fields: Dict[str, Any] = {
                                    "reporting_period": clean_reporting_period,
                                    "derived": derived,
                                }
                                if value is not None:
                                    update_fields["value"] = value
                                if is_calculated:
                                    update_fields["calculated"] = True
                                if accession_number:
                                    update_fields["accession_number"] = accession_number
                                if statement_type:
                                    update_fields["statement_type"] = statement_type

                                if (
                                    val_differs
                                    and existing_val is not None
                                    and value is not None
                                ):
                                    update_fields["corrected_from"] = existing_val
                                    update_fields["corrected_at"] = datetime.utcnow()

                                update_op: Dict[str, Any] = {"$set": update_fields}
                                if "earning_data" in existing:
                                    update_op["$unset"] = {"earning_data": ""}

                                self.quarterly_value_repo.collection.update_one(
                                    {"_id": existing["_id"]},
                                    update_op,
                                )
                                saved_count += 1
                                logger.debug(
                                    f"Upserted quarterly value for {concept} on {clean_reporting_period.get('period_date')}"
                                )
                            else:
                                skipped_exists += 1

                        break  # Exit retry loop on success
                    except Exception as e:
                        logger.error(
                            f"Error saving value for {concept} (Attempt {attempt + 1}/3): {e}"
                        )
                        if attempt == 2:
                            raise

            if withheld:
                logger.warning(
                    f"Withheld {withheld} derived value(s) for period "
                    f"{period_data.period_date}: an input did not pass the SEC gate (D6)"
                )
            logger.info(
                f"Saved {saved_count} values for period {period_data.period_date} (skipped {skipped_no_concept} no concept, {skipped_exists} existing)"
            )

            # Align any remaining rows in the quarter to canonical period date and accession number
            quarter = (
                period_data.reporting_period.get("quarter")
                if hasattr(period_data.reporting_period, "get")
                else None
            )
            canon_date = (
                clean_reporting_period.get("period_date")
                if "clean_reporting_period" in locals()
                else None
            )
            canon_end = (
                clean_reporting_period.get("end_date")
                if "clean_reporting_period" in locals()
                else None
            )
            canon_acc = (
                clean_reporting_period.get("accession_number")
                if "clean_reporting_period" in locals()
                else (filing_doc.accession_number if filing_doc else None)
            )
            if period_data.fiscal_year and quarter and canon_date:
                align_or: list[Dict[str, Any]] = [
                    {"reporting_period.period_date": {"$ne": canon_date}}
                ]
                align_set: Dict[str, Any] = {"reporting_period.period_date": canon_date}
                if canon_end:
                    align_or.append({"reporting_period.end_date": {"$ne": canon_end}})
                    align_set["reporting_period.end_date"] = canon_end
                if canon_acc:
                    align_or.append({"accession_number": {"$ne": canon_acc}})
                    align_or.append(
                        {
                            "reporting_period.accession_number": {
                                "$exists": True,
                                "$ne": canon_acc,
                            }
                        }
                    )
                    align_set["accession_number"] = canon_acc

                align_query = {
                    "cik": company_cik,
                    "reporting_period.fiscal_year": period_data.fiscal_year,
                    "reporting_period.quarter": quarter,
                    "$or": align_or,
                }
                self.quarterly_value_repo.collection.update_many(
                    align_query,
                    {
                        "$set": align_set,
                        "$unset": {"reporting_period.start_date": ""},
                    },
                )

            # Only warn when values were genuinely lost (concept lookup failed).
            # saved_count == 0 with everything in skipped_exists is normal on reruns/reload
            # (dedup correctly skips already-present values) and is NOT data loss.
            if saved_count == 0 and skipped_no_concept > 0:
                sample_concepts = list(period_data.values.keys())[:5]
                extracted_concepts = [
                    self._extract_concept_from_value_key(k) for k in sample_concepts
                ]
                logger.warning(
                    f"No values saved for period {period_data.period_date}: "
                    f"{skipped_no_concept} concept(s) not found in DB (potential data loss). "
                    f"Sample: {extracted_concepts}"
                )
            elif saved_count == 0 and len(period_data.values) > 0:
                logger.debug(
                    f"No new values for period {period_data.period_date} "
                    f"({skipped_exists} already existed) - expected on rerun/reload."
                )

        except Exception as e:
            logger.error(f"Error saving period data: {e}", exc_info=True)

    @staticmethod
    def _derivation_for(
        period_data: PeriodData, value_key: str, value: Any
    ) -> Optional[Dict[str, Any]]:
        """The verified ``derived`` record for one value, or None (D6, D-134).

        A value that is itself a verified derivation keeps that record; a value
        read straight from a gate-verified cell gets an ``as_reported`` record
        naming that cell; anything else has none and is withheld.
        """
        evidence = _ev(period_data, value_key)
        if not evidence:
            return None
        if evidence.get("derived") is not None:
            record = evidence["derived"]
            return dict(record) if is_verified_derivation(record) else None
        return derivation(
            "as_reported", [_input("reported", period_data, value, evidence)]
        )

    def _extract_cik_from_period_data(self, period_data: PeriodData) -> Optional[str]:
        """Extract company CIK from period data."""
        source_db = self.db_connection.source_db
        statement = source_db["financial_statements"].find_one(
            {"_id": period_data.statement_id}
        )
        return statement.get("cik") if statement else None

    def _extract_statement_type_from_period_data(
        self, period_data: PeriodData
    ) -> Optional[str]:
        """Extract statement type from period data."""
        source_db = self.db_connection.source_db
        statement = source_db["financial_statements"].find_one(
            {"_id": period_data.statement_id}
        )
        return statement.get("statement_type") if statement else None

    def _get_base_concept(self, value_key: str) -> str:
        """Extract base concept from value key by removing date suffix."""
        import re

        return re.sub(r"_\d{4}-\d{2}-\d{2}$", "", value_key)

    def _extract_concept_from_value_key(self, value_key: str) -> Optional[str]:
        """Extract concept from value key formatted as 'concept_date'."""
        if not value_key or "_" not in value_key:
            return value_key

        # Split by underscore and take everything except the last part (which should be the date)
        parts = value_key.split("_")
        if len(parts) < 2:
            return value_key

        # The last part should be a date, so we take everything before it
        concept = "_".join(parts[:-1])

        # Handle us-gaap: prefix - convert colon to underscore for database lookup
        if ":" in concept:
            concept = concept.replace(":", "_")

        return concept

    def generate_period_report(
        self, company_cik: str, fiscal_year: int
    ) -> Dict[str, Any]:
        """Generate a report showing period data calculations for a company."""
        return {
            "cik": company_cik,
            "fiscal_year": fiscal_year,
            "status": "Report generation not implemented in lean version",
        }
