#!/usr/bin/env python3

import sys
import os
import time
import logging
import threading
import argparse
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Sequence, Union
from dotenv import load_dotenv

# Ensure the project root is on sys.path when running as an installed entry point
_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Load environment variables from .env file
load_dotenv()

# Setup logging first
from gotham.interface.composition import company_profile_kwargs
from gotham.domain.concepts.aliases import INCOME_STATEMENT_MARKERS
from gotham.infrastructure.observability.logging import LoggerConfig, get_module_logger

# Initialize loggers - only main logger, no separate error/performance logs
# Change module-level logger to WARNING/no-console — main() reconfigures per --verbose/--debug
logger = LoggerConfig.setup_logging(
    level="WARNING", log_dir="logs", detailed=False, console_output=False
)

from gotham.infrastructure.config.mongodb import DatabaseConfig
from gotham.infrastructure.sec.submissions import SECAPIClient, FOREIGN_ANNUAL_FORMS
from gotham.domain.periods.fiscal import is_annual_form
from gotham.infrastructure.xbrl.statement_processor import (
    EnhancedFinancialStatementProcessor,
)

# Raw DB repository layer removed — normalization service writes directly to normalize_data
from gotham.infrastructure.xbrl.data_transformers import (
    CompanyDataTransformer,
    FilingDataTransformer,
    FinancialDataTransformer,
)
from gotham.infrastructure.observability.error_handling import (
    safe_processing_operation,
    validate_required_fields,
    log_operation_result,
    format_filing_log_message,
)
import re
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Column, Table
from rich.text import Text

from gotham.interface.cli.progress_ui import (  # noqa: F401
    _RichFilingBar,
    _NullFilingBar,
    ProgressManager,
    ProcessingSummary,
)
from gotham.domain.forms import (  # noqa: F401
    DEFAULT_XBRL_FORMS,
    ALL_EARNINGS_FORMS,
    parse_sec_filing_url,
    canonicalize_statement_type,
    parse_form_selection,
    normalize_quarter,
)
from gotham.infrastructure.config.normalization import (
    AppConfig as _NormAppConfig,
    DatabaseConfig as _NormDBConfig,
)
from gotham.application.normalization.service import (
    FinancialNormalizationService as _NormService,
)
from gotham.application.normalization.quarterly import (
    PeriodBasedFinancialCalculationService as _QuarterlyService,
)


class SECDataScraperApp:
    def __init__(
        self,
        database_config: Optional[DatabaseConfig] = None,
        start_year: int = 2010,
        end_year: Optional[int] = None,
        enable_dimensions: bool = False,
        target_fiscal_year: Optional[int] = None,
        target_fiscal_quarter: Optional[str] = None,
        target_statement: Optional[str] = None,
        reload: bool = False,
        replace: bool = False,
        latest: bool = False,
        html_download_path: Optional[str] = None,
        enable_reconciliation: bool = True,
        no_new_concept: bool = False,
        enable_restatements: bool = True,
        guidance_only: bool = False,
        target_forms: Optional[List[str]] = None,
        progress: Optional["ProgressManager"] = None,
    ):
        # Database setup (source DB kept for scraper internal use; normalization writes to target)
        self.db_config = database_config or DatabaseConfig()
        if not self.db_config.connect():
            raise RuntimeError("Failed to connect to database")
        self.db = self.db_config.get_database()
        self.start_year = start_year
        self.end_year = end_year
        self.enable_dimensions = enable_dimensions
        self.enable_reconciliation = enable_reconciliation
        self.no_new_concept = bool(no_new_concept)
        self.enable_restatements = bool(enable_restatements)
        self.guidance_only = bool(guidance_only)
        self.target_forms = (
            list(target_forms) if target_forms else list(DEFAULT_XBRL_FORMS)
        )
        self.progress = progress or ProgressManager(
            verbose=True
        )  # safe default: verbose (no bars)
        # Per-company state (sequential-only — no threading needed)
        self.current_company_data = None
        self.current_company_doc = None
        self._foreign_filing_collection_ready = False
        # Outcome of the last filing the agent processed (decision / failure reason)
        self._last_agent_outcome: Optional[Dict[str, Any]] = None
        self.target_fiscal_year = target_fiscal_year
        self.target_fiscal_quarter = normalize_quarter(target_fiscal_quarter)
        self.target_statement = canonicalize_statement_type(target_statement)
        self.replace = bool(replace)
        self.reload = bool(reload) or self.replace
        self.latest = latest
        if html_download_path is not None:
            # An empty string or False explicitly disables HTML downloads
            self.html_download_path = (
                str(html_download_path) if html_download_path else None
            )
        elif not os.getenv("SEC_NO_DOWNLOAD_HTML", ""):
            self.html_download_path = os.getenv("SEC_HTML_DOWNLOAD_PATH") or str(
                Path.home() / "sec_html_filings"
            )
        else:
            self.html_download_path = None

        if self.html_download_path:
            try:
                Path(self.html_download_path).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.warning(
                    f"Could not create HTML download directory {self.html_download_path}: {e}"
                )
        # Lightweight dedup tracker — only stores accession_number + metadata, no raw data
        from pymongo import MongoClient as _MongoClient

        _mongo_uri = os.getenv("MONGODB_URI")
        if not _mongo_uri:
            raise RuntimeError(
                "MONGODB_URI environment variable is required. Set it in your .env file."
            )
        _database_name = os.getenv("DATABASE_NAME")
        if not _database_name:
            raise RuntimeError(
                "DATABASE_NAME environment variable is required. Set it in your .env file."
            )

        # Dedup is derived from the actual concept_values collections — no separate tracker needed.
        _mongo_client = _MongoClient(_mongo_uri)
        # KB-6 (D-111): the same database the normalizer writes to.
        _norm_db = _mongo_client[_database_name]
        self._cv_annual_col = _norm_db["concept_values_annual"]
        self._cv_quarterly_col = _norm_db["concept_values_quarterly"]
        self._guidance_col = _mongo_client[_database_name]["guidance_values"]
        # Ensure the index that makes accession lookups fast exists (idempotent)

        # ---------------------------------------------------------------------------
        # Normalizer (merged pipeline) — writes directly to normalize_data
        # ---------------------------------------------------------------------------
        _norm_config = _NormAppConfig(
            database=_NormDBConfig(
                mongodb_uri=_mongo_uri,
                database_name=_database_name,
            )
        )
        self._norm_service = _NormService(_norm_config)
        self._quarterly_service = _QuarterlyService(_norm_config)
        # companyfacts reconciliation: fills genuine extraction gaps (incl. the
        # latest filing's edge) from the SEC companyfacts API after each company.
        # Built lazily by _build_reconciliation_service (needs sec_client).
        self._reconciliation_service = None
        self._reconciliation_db_uri = _mongo_uri
        self._reconciliation_db_name = _database_name
        # Per-company accumulator: company_cik -> list of raw statement dicts
        # (only income statements; 10-Q cash_flow statements are deaccumulated immediately)
        self._quarterly_accumulator: Dict[str, List[Dict]] = {}
        self._cashflow_fy_accumulator: Dict[tuple, Dict[int, Dict]] = {}

        # ── P7: agent graphs / audit / durable session ──────────────────────
        self._filing_graph = None  # cached per-filing LangGraph
        self._guidance_only_graph = None  # cached guidance-only ADK graph
        self._company_graph = None  # cached company-stage LangGraph
        self._presenter = None  # live terminal step narration (lazy)
        self._audit = None  # JSONL audit trail (lazy)
        self._audit_checked = False
        self._agent_session = None  # Mongo-backed run session (lazy)

        # Initialize services
        self.sec_client = SECAPIClient(database=self.db)

        # Initialize filing failure logger (disabled to avoid cluttering logs)
        # self.failure_logger = get_filing_failure_logger()

        # Initialize financial processor (always use enhanced processor with configurable dimensions)
        logger.info(
            f"🎯 Initializing Financial Processor with dimensions {'ENABLED' if enable_dimensions else 'DISABLED'}"
        )
        self.financial_processor = EnhancedFinancialStatementProcessor(
            current_period_only=True,
            max_periods=1,
            include_dimensions=enable_dimensions,
            company_repo=None,
        )

        self.company_transformer = CompanyDataTransformer()
        self.filing_transformer = FilingDataTransformer()
        self.financial_transformer = FinancialDataTransformer()

        logger.info("SEC Data Scraper initialized successfully")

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
        }
        if stmt_type.lower() in ("cashflow", "cash_flow") and form_type == "10-Q":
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
        if (filing.get("form") or filing.get("form_type")) != "10-Q":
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

    def _record_filing_session(
        self,
        cik: str,
        accession_number: str,
        status: str,
        **fields: Any,
    ) -> None:
        """Append a filing outcome to the durable session ledger (best-effort).

        The scraper's authoritative de-duplication remains the MongoDB
        existence check; the session ledger is the durable audit/resume record.
        """
        self._ensure_audit()
        session = getattr(self, "_agent_session", None)
        if session is None:
            return
        try:
            session.record_filing(
                cik=cik,
                accession_number=accession_number,
                status=status,
                **fields,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"session record failed for {accession_number}: {e}")

    def _build_sec_url(self, company_cik: str, accession_number: str) -> str:
        accession_clean = accession_number.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{company_cik}/{accession_clean}/{accession_number}-index.htm"

    def setup_database(self):
        # Normalized schemas/indexes are managed by the normalization service.
        # The per-accession SEC filings ledger is ensured lazily when processing
        # a foreign annual report; legacy raw financial_statements are not used.
        return True

    @staticmethod
    def _normalize_sec_boolean(value: Any) -> Optional[bool]:
        """Normalize SEC submissions booleans, which may be JSON 0/1 integers."""
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return value == 1
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes"}:
                return True
            if normalized in {"false", "0", "no"}:
                return False
        return None

    @staticmethod
    def _has_complete_annual_statement_set(prepared_statements: List[tuple]) -> bool:
        """Whether extraction produced income, balance sheet, and cash flow."""
        statement_types = {
            str(statement_type).strip().lower().replace("_", "").replace("-", "")
            for statement_type, _ in prepared_statements
        }
        return {"income", "balancesheet", "cashflow"} <= statement_types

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

    def _ensure_audit(self) -> None:
        """Install the terminal presenter, JSONL audit trail and run session.

        All three are observability and installed exactly once per process: the
        presenter narrates every agent step to the terminal, the audit writes
        the same events to ``.filings_agent/audit.jsonl`` and the session is the
        durable resume ledger.  A failure in any of them is logged at debug
        level and never affects processing.
        """
        if getattr(self, "_audit_checked", False):
            return
        self._audit_checked = True
        try:
            from gotham.interface.cli.filings_presenter import install_presenter

            # Quiet by default: the live stage goes in the filing bar and only
            # the per-filing outcome (plus anomalies) is printed.  Rich's
            # markup=False keeps our literal [tag] prefixes intact.
            verbose = bool(getattr(self.progress, "verbose", False))
            _trace_log = logging.getLogger("pipeline.trace")
            self._presenter = install_presenter(
                writer=(
                    (lambda msg: self.progress.console.print(msg, markup=False))
                    if verbose
                    else (lambda msg: _trace_log.info("%s", msg))
                ),
                stage_writer=self.progress.set_filing_status,
                # -v (or AGENT_STEPS=1) restores the full per-node trace.
                detailed=True if verbose else None,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"presenter install failed: {e}")
        try:
            from gotham.infrastructure.observability.audit_log import install_audit

            self._audit = install_audit()
            if self._audit is not None:
                logger.info(f"agent audit trail: {self._audit.path}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"audit install failed: {e}")
        try:
            from gotham.infrastructure.observability.session_ledger import build_session

            self._agent_session = build_session()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"agent session unavailable: {e}")

    def _agent_event_sink(self):
        """Structured agent-event sink for the audit trail (or None)."""
        return getattr(self._audit, "agent_event", None)

    def _build_reconciliation_service(self):
        """Lazily build the SEC companyfacts reconciliation service."""
        if self._reconciliation_service is None:
            from pymongo import MongoClient as _MongoClient
            from gotham.application.normalization.companyfacts import (
                CompanyFactsReconciliationService as _ReconService,
            )

            recon_db = _MongoClient(self._reconciliation_db_uri)[
                self._reconciliation_db_name
            ]
            self._reconciliation_service = _ReconService(recon_db, self.sec_client)
        return self._reconciliation_service

    def _build_company_agent_graph(self):
        """Build the company-stage graph (P7) over the normalizer's target DB."""
        from gotham.application.filings.company_pipeline import build_company_graph
        from gotham.infrastructure.storage.mongo.validation_reports import (
            ValidationReportStore,
        )

        report_store = ValidationReportStore(self._norm_service.db_connection.target_db)
        return build_company_graph(
            quarterly_service=self._quarterly_service,
            reconciliation_provider=self._build_reconciliation_service,
            report_store=report_store,
            enable_reconciliation=self.enable_reconciliation,
        )

    def _run_company_agent_stage(
        self, cik: str, ticker: str = ""
    ) -> Optional[Dict[str, Any]]:
        """Run the agent-owned company stage: quarterly deaccumulation →
        companyfacts reconciliation → validation-report finalization.

        Replaces the former inline post-processing. Every step is best-effort
        inside the graph, so a failure is recorded rather than raised.
        """
        statements = self._quarterly_accumulator.pop(cik, [])
        if not statements and not self.enable_reconciliation:
            return None
        self._ensure_audit()
        try:
            if self._company_graph is None:
                self._company_graph = self._build_company_agent_graph()
            from gotham.application.filings.state import (
                company_state_summary,
                new_company_state,
            )

            session = getattr(self, "_agent_session", None)
            state = new_company_state(
                cik=cik,
                ticker=ticker or cik,
                run_id=getattr(session, "run_id", None),
                quarterly_statements=statements,
                enable_reconciliation=self.enable_reconciliation,
            )
            final = self._company_graph.invoke(state)
            summary = company_state_summary(final)
            logger.info(f"company stage {cik}: {summary}")
            return summary
        except Exception as e:  # noqa: BLE001 — never fail the company run
            logger.warning(f"company agent stage failed for {cik}: {e}", exc_info=True)
            return None

    def _build_filing_agent_graph(self):
        """Build (and cache) the per-filing agent graph.

        The scraper owns the normalization service, so the graph receives the
        same service instance and the validation report store points at the
        same target database. This keeps the graph's persist node as the sole
        financial-data writer.
        """
        if self._filing_graph is not None:
            return self._filing_graph
        from gotham.application.filings.pipeline import build_filing_graph
        from gotham.infrastructure.storage.mongo.validation_reports import (
            ValidationReportStore,
        )

        report_store = ValidationReportStore(self._norm_service.db_connection.target_db)
        self._filing_graph = build_filing_graph(
            self._norm_service,
            report_store=report_store,
            on_event=self._agent_event_sink(),
        )
        return self._filing_graph

    def _build_guidance_only_agent_graph(self):
        """Build (and cache) the guidance-only agent graph (extract_guidance → save_guidance)."""
        if self._guidance_only_graph is not None:
            return self._guidance_only_graph
        from gotham.application.filings.pipeline import build_guidance_only_graph

        self._guidance_only_graph = build_guidance_only_graph(
            on_event=self._agent_event_sink(),
        )
        return self._guidance_only_graph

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

    def filter_latest_filings(
        self, filings_list: List[Dict], cik: str, latest_date: str
    ) -> List[Dict]:
        """Filter filings to only include those with reporting periods newer than the latest in database"""
        try:
            latest_dt = datetime.strptime(latest_date, "%Y-%m-%d")

            filtered_filings = []
            for filing in filings_list:
                # Use reportDate (reporting period end date) for comparison
                filing_date_str = filing.get("reportDate") or filing.get("filingDate")
                if not filing_date_str:
                    continue

                filing_dt = datetime.strptime(filing_date_str, "%Y-%m-%d")
                # Only include filings that have a newer reporting period
                if filing_dt > latest_dt:
                    filtered_filings.append(filing)

            logger.info(
                f"📊 Latest filtering: {len(filtered_filings)} new filings found after {latest_date}"
            )
            return filtered_filings

        except Exception as e:
            logger.error(f"Error filtering latest filings: {e}")
            return filings_list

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
            from gotham.application.normalization.restatements.backfill import (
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
            elif len(target_filings) > 1:
                target_filings = self._sort_filings_by_fy_desc_quarter_asc(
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

                # Process individual filing
                if self.guidance_only:
                    processing_result = self.process_filing_guidance_only(cik, filing)
                else:
                    processing_result = self.process_filing_with_full_data(cik, filing)

                if processing_result:
                    filings_processed += 1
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

            _result_icon = "\u2713 processed" if success else "\u2717 failed"
            self.progress.status(f"  [result]  {_result_icon}  {accession_number}")
            return success

        except Exception as e:
            logger.error(
                f"Error processing filing {accession_number} for CIK {cik}: {e}"
            )
            import traceback

            traceback.print_exc()
            return False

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
            if form_type == "10-Q" and quarter:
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
                    if form_type == "10-Q" and quarter is not None:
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
        if (form_type or "") == "10-Q" and quarter is not None:
            period_filter["reporting_period.quarter"] = quarter
        return period_filter

    def _delete_reload_data(
        self, cik: str, filing_info: Dict, *, force: bool = False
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
                        elif form_type == "10-Q" and quarter == target_quarter_num:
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
        """
        target_stmt = getattr(self, "target_statement", None)
        if target_stmt not in (None, "cashflow"):
            return filtered_filings
        if not self.target_fiscal_year or self.target_fiscal_quarter not in (
            "Q2",
            "Q3",
        ):
            return filtered_filings

        cv_col = getattr(self, "_cv_quarterly_col", None)
        if cv_col is None:
            return filtered_filings

        fiscal_year_end_code = self._get_authoritative_fiscal_year_end(company_data)
        fiscal_year_conv = self._get_authoritative_fiscal_year_convention(company_data)
        if not fiscal_year_end_code:
            return filtered_filings

        target_q = 2 if self.target_fiscal_quarter == "Q2" else 3
        missing_quarters = []
        for q in range(1, target_q):
            try:
                existing_cf = cv_col.find_one(
                    {
                        "cik": cik,
                        "statement_type": {"$in": ["cashflow", "cash_flow"]},
                        "reporting_period.fiscal_year": self.target_fiscal_year,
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
                if (
                    fy == self.target_fiscal_year
                    and q in missing_quarters
                    and q not in prior_by_q
                ):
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
                f"for FY{self.target_fiscal_year} cashflow deaccumulation"
            )
            return prepended + list(filtered_filings)
        return filtered_filings

    def _sort_filings_by_fy_desc_quarter_asc(
        self,
        filings: List[Dict],
        company_data: Optional[Dict] = None,
        all_filings: Optional[List[Dict]] = None,
    ) -> List[Dict]:
        """Sort filings by fiscal year descending, and within each fiscal year by
        period ascending: Q1 -> Q2 -> Q3 -> Annual (10-K / 20-F -> 20-F/A).

        Ensures that for every fiscal year (e.g. FY2026, then FY2025, FY2024...),
        Q1 is processed first, then Q2, then Q3, then Annual, so immediate cash flow
        deaccumulation always has Q1 before Q2 and Q1+Q2 before Q3.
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

            return (-fiscal_year, period_order, report_date_str, filing_date_str)

        return sorted(filings, key=_sort_key)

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
            set_detail_callback(self.progress.set_status)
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

    def process_filing_with_full_data(self, cik: str, filing_info: Dict) -> bool:
        """
        Process a filing with full data (online mode).

        Args:
            cik: Company CIK identifier
            filing_info: Complete filing information

        Returns:
            bool: True if processing successful, False otherwise
        """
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
            return False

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

            # Enrich company info with fiscal year information for this specific filing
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
                            report_end_date = datetime.strptime(
                                report_end_date, "%Y-%m-%d"
                            )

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
                        company_info_enriched["fiscal_year_end_code"] = (
                            fiscal_year_end_code
                        )
                        company_info_enriched["quarter"] = (
                            None if is_annual_form(form_type) else quarter
                        )
                        company_info_enriched["fiscal_year_convention"] = (
                            fiscal_year_conv
                        )
                    except Exception as e:
                        logger.debug(
                            f"Could not enrich company info with fiscal year for {accession_number}: {e}"
                        )

            # Process using unified financial processor (with ADK HTML agent fallback when XBRL is absent)
            self.progress.set_status("downloading / parsing XBRL")
            _extract_t0 = time.perf_counter()
            statements_data = self.financial_processor.process_filing(
                filing_info, cik, company_info_enriched
            )
            _extract_source = "XBRL"
            if not statements_data or not statements_data.get("statements"):
                try:
                    from gotham.infrastructure.documents.mda import (
                        find_local_html,
                        read_html_file,
                    )
                    from gotham.application.filings.agents.html_extract.agent import (
                        extract_statements_from_html_agent,
                    )
                    from gotham.infrastructure.xbrl.sec_data_extractors import (
                        extract_period_info_from_sec_api,
                    )

                    _tkr = self.sec_client.get_ticker_from_cik(cik) or str(cik)
                    _hdir = (
                        self.html_download_path
                        or os.getenv("SEC_HTML_DOWNLOAD_PATH")
                        or str(Path.home() / "sec_html_filings")
                    )
                    _local_html = find_local_html(
                        str(accession_number or ""), ticker=_tkr, html_dir=_hdir
                    )
                    if not _local_html and accession_number:
                        self.sec_client.download_html_filing(
                            cik,
                            accession_number,
                            filing_info.get("filingDate")
                            or filing_info.get("reportDate")
                            or "2010-01-01",
                            _hdir,
                            _tkr,
                            reload=False,
                        )
                        _local_html = find_local_html(
                            str(accession_number), ticker=_tkr, html_dir=_hdir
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
                            form_type=filing_info.get("form")
                            or filing_info.get("formType"),
                            norm_service=getattr(self, "_norm_service", None),
                            no_new_concept=getattr(self, "no_new_concept", False),
                        )
                        if _agent_stmts:
                            statements_data = {
                                "statements": _agent_stmts,
                                "reporting_period": _rp,
                                "html_content": _html_txt,
                                "filing_info": filing_info,
                            }
                            _extract_source = "HTML"
                except Exception as _html_exc:
                    logger.warning(
                        f"HTML agent fallback failed for {accession_number}: {_html_exc}"
                    )

            _extract_ms = (time.perf_counter() - _extract_t0) * 1000
            if self._presenter is not None:
                n_statements = len((statements_data or {}).get("statements") or {})
                self._presenter.step(
                    "extract",
                    (
                        f"{n_statements} statement table(s) parsed from {_extract_source}"
                        if statements_data
                        else "no XBRL or HTML statements found"
                    ),
                    ok=bool(statements_data),
                    duration_ms=_extract_ms,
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
            statements_processed = 0
            statements_with_data = 0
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
                            logger.debug(
                                f"   First item type: {type(statement_data[0])}"
                            )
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
                    logger.debug(f"   Transformation complete")

                    # Keep the transformed statement in memory. No database
                    # writes happen during extraction/transformation.
                    prepared_statements.append((statement_type, statement_doc))

            if not prepared_statements:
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

            company_doc = self.current_company_doc or {}
            filing_doc_for_norm = {
                "_id": filing_id,
                "form_type": filing_info.get(
                    "form", filing_info.get("form_type", "UNKNOWN")
                ),
                "accession_number": accession_number,
                "filing_date": filing_info.get("filingDate")
                or filing_info.get("filing_date")
                or filing_info.get("reportDate"),
            }

            try:
                # P4: hand every prepared statement to the graph. The graph
                # performs pure normalization → validation/review/repair →
                # the sole persist node. No statement write occurs in this
                # scraper method anymore.
                from gotham.application.filings.state import new_state

                self.progress.set_status("running filing agent...")
                filing_date = filing_info.get(
                    "filingDate", filing_info.get("reportDate")
                )
                agent_state = new_state(
                    cik=cik,
                    ticker=self.sec_client.get_ticker_from_cik(cik) or str(cik),
                    company_name=(company_doc or {}).get("name", str(cik)),
                    form_type=form_type,
                    accession_number=accession_number,
                    statement_docs=[doc for _, doc in prepared_statements],
                    filing_doc=filing_doc_for_norm,
                    company_doc=company_doc,
                    filing_date=filing_date,
                    sec_client=self.sec_client,
                    no_new_concept=getattr(self, "no_new_concept", False),
                    enable_restatements=getattr(self, "enable_restatements", True),
                )
                agent_state["reporting_period"] = reporting_period
                try:
                    from gotham.infrastructure.xbrl.presentation import (
                        build_sec_presentation_snapshot,
                    )
                    from gotham.infrastructure.documents.mda import (
                        find_local_html,
                        read_html_file,
                    )

                    _html_base = (
                        self.html_download_path
                        or os.getenv("SEC_HTML_DOWNLOAD_PATH")
                        or str(Path.home() / "sec_html_filings")
                    )
                    _html_file = find_local_html(
                        str(accession_number or ""),
                        ticker=agent_state.get("ticker") or "",
                        html_dir=_html_base,
                    )
                    if _html_file:
                        _html_text = read_html_file(_html_file, max_bytes=None)
                        if not _html_text:
                            raise ValueError(
                                f"Could not read cached filing HTML: {_html_file}"
                            )
                    else:
                        _html_text = statements_data.get("html_content")
                    if _html_text:
                        agent_state["html_text"] = _html_text
                    if self.html_download_path:
                        agent_state["html_dir"] = self.html_download_path
                    agent_state["sec_presentation"] = build_sec_presentation_snapshot(
                        extracted_xbrl=statements_data.get("arelle_data")
                        or statements_data,
                        statement_docs=[doc for _, doc in prepared_statements],
                        html_text=_html_text,
                    )
                except Exception as _sec_pres_err:
                    logger.debug(
                        f"Could not build sec_presentation snapshot for {accession_number}: {_sec_pres_err}"
                    )
                is_20f_amendment = (
                    str(form_type).upper() == "20-F/A"
                    and str(reporting_period.get("period_type") or "").lower()
                    == "annual"
                )
                complete_20f_amendment = (
                    is_20f_amendment
                    and self._has_complete_annual_statement_set(prepared_statements)
                )
                if complete_20f_amendment and (
                    getattr(self, "replace", False)
                    or not getattr(self, "enable_restatements", True)
                ):
                    # Hard replacement only when --replace is explicitly requested
                    # or restatement tracking is disabled; otherwise revision-aware
                    # persistence merges in-place so original 20-F as_reported survives.
                    agent_state["pre_write_hook"] = lambda c=cik, f=filing_info: (
                        self._delete_reload_data(c, f, force=True)
                    )
                    agent_state["replace_existing"] = True
                elif is_20f_amendment:
                    # A partial amendment may still correct reported facts.
                    # Merge/replace matching concepts, but never erase the
                    # original annual set when one or more core statements are
                    # absent.
                    logger.warning(
                        "20-F/A %s has an incomplete annual statement set; "
                        "merging matching facts without deleting existing FY data",
                        accession_number,
                    )
                    agent_state["replace_existing"] = True
                elif getattr(self, "reload", False):
                    # Deferred reload: only delete if the agent writes, and
                    # replace (not skip) rows that survive the delete.
                    agent_state["pre_write_hook"] = lambda c=cik, f=filing_info: (
                        self._delete_reload_data(c, f)
                    )
                    agent_state["pre_write_is_destructive"] = bool(
                        getattr(self, "replace", True)
                    )
                    agent_state["replace_existing"] = True

                post_write_accumulated = False

                def _on_post_write(bundles_written, skipped_types):
                    nonlocal post_write_accumulated
                    post_write_accumulated = True
                    by_type = {
                        getattr(b, "statement_type", None): b
                        for b in (bundles_written or [])
                        if getattr(b, "statement_type", None)
                    }
                    skipped_set = set(skipped_types or [])
                    for st_type, st_doc in prepared_statements:
                        if st_type in skipped_set:
                            continue
                        b_obj = by_type.get(st_type)
                        if b_obj is not None and isinstance(
                            getattr(b_obj, "concepts", None), list
                        ):
                            st_doc = dict(st_doc)
                            st_doc["data"] = b_obj.concepts
                        self._accumulate_for_quarterly(cik, st_doc, filing_doc_for_norm)

                agent_state["post_write_hook"] = _on_post_write
                from gotham.harness.tracing.hooks import set_detail_callback

                set_detail_callback(self.progress.set_status)
                try:
                    final_state = self._build_filing_agent_graph().invoke(agent_state)
                finally:
                    set_detail_callback(None)

                if final_state.get("status") != "saved":
                    from gotham.domain.filings.validation.findings import (
                        blocking_findings as _blocking_findings,
                    )

                    # The agent is the writer: a non-saved outcome is either a
                    # deliberate decision (skip) or a genuine failure.  Record
                    # the real reason so the caller never reports a validation
                    # skip as an XBRL parse error.
                    decision = final_state.get("decision") or {}
                    self._last_agent_outcome = {
                        "status": final_state.get("status"),
                        "action": decision.get("action"),
                        "decided_by": decision.get("decided_by"),
                        "reason": decision.get("reason") or final_state.get("error"),
                        "blocking_findings": len(
                            _blocking_findings(final_state.get("findings") or [])
                        ),
                    }
                    logger.warning(
                        "⚠️  Filing agent did not persist %s: status=%s decision=%s (%s)",
                        accession_number,
                        final_state.get("status"),
                        decision.get("action") or "n/a",
                        self._last_agent_outcome["reason"] or "no reason recorded",
                    )
                    return 0

                receipt = final_state.get("persist_receipt") or {}
                statements_with_data = int(
                    receipt.get("statements_written", len(prepared_statements))
                )
                statements_processed = statements_with_data

                # Accumulate only after the agent confirms the statements were
                # persisted; the quarterly pass must never consume rejected
                # bundles, and should use the post-agent bundle concepts (with
                # sign fixes and concept promotions applied) when available.
                persisted_bundles_by_type = {
                    getattr(b, "statement_type", None): b
                    for b in (final_state.get("bundles") or [])
                    if getattr(b, "statement_type", None)
                }
                skipped_stmt_types = set(receipt.get("statements_skipped") or [])
                for statement_type, statement_doc in prepared_statements:
                    if statement_type in skipped_stmt_types:
                        continue
                    if not post_write_accumulated:
                        bundle = persisted_bundles_by_type.get(statement_type)
                        if bundle is not None and isinstance(
                            getattr(bundle, "concepts", None), list
                        ):
                            statement_doc = dict(statement_doc)
                            statement_doc["data"] = bundle.concepts
                        self._accumulate_for_quarterly(
                            cik, statement_doc, filing_doc_for_norm
                        )
                    self._log_period_information(statement_type, reporting_period)
                    logger.info(
                        f"✅ Agent persisted {statement_type} statement into normalize_data"
                    )
            except Exception as agent_err:
                logger.warning(
                    f"⚠️  Filing agent failed for {accession_number}: {agent_err}",
                    exc_info=True,
                )
                return 0

            return statements_with_data

        except Exception as e:
            import traceback

            traceback_str = traceback.format_exc()
            logger.error(
                f"Error processing financial statements for online filing {accession_number}: {e}\n{traceback_str}"
            )
            return 0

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
                            logger.debug(f"Validation: Found value in dimensional fact")
                            break
                if has_values:
                    break

        logger.debug(f"Validation result: {has_values}")
        return has_values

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
        items_with_values = 0  # unreachable; kept to preserve method signature

        if total_items == 0:
            return "Statements extracted but contain no line items (empty statements)"

        if items_with_values == 0:
            if statements_with_only_abstracts > 0:
                return f"Statements contain only abstract/structural items with no actual data values ({statements_with_only_abstracts} abstract items, 0 data values)"
            else:
                return (
                    "Statements extracted but all line items have null values (no data)"
                )

        # This shouldn't happen but just in case
        return f"Unknown extraction issue (extracted {len(saved_statements)} statements with {items_with_values}/{total_items} items with values)"

    def update_company_statistics(self, cik: str):
        """Update company statistics based on stored data"""
        try:
            logger.info(f"Statistics update requested for CIK: {cik}")
        except Exception as e:
            logger.error(f"Error updating company statistics for CIK {cik}: {e}")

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

    def get_company_summary(self, cik: str) -> Dict[str, Any]:
        """Get comprehensive summary for a company"""
        try:
            accessions = sorted(
                {
                    doc.get("accession_number")
                    or doc.get("reporting_period", {}).get("accession_number")
                    for col in (self._cv_annual_col, self._cv_quarterly_col)
                    for doc in col.find(
                        {
                            "cik": cik,
                            "$or": [
                                {"accession_number": {"$exists": True}},
                                {
                                    "reporting_period.accession_number": {
                                        "$exists": True
                                    }
                                },
                            ],
                        },
                        projection={
                            "accession_number": 1,
                            "reporting_period.accession_number": 1,
                            "reporting_period.end_date": 1,
                        },
                    )
                    if doc.get("accession_number")
                    or doc.get("reporting_period", {}).get("accession_number")
                }
            )
            latest_end = None
            for col in (self._cv_annual_col, self._cv_quarterly_col):
                doc = col.find_one(
                    {"cik": cik},
                    sort=[("reporting_period.end_date", -1)],
                    projection={"reporting_period.end_date": 1},
                )
                if doc:
                    ed = doc.get("reporting_period", {}).get("end_date")
                    if ed and (latest_end is None or ed > latest_end):
                        latest_end = ed
            return {
                "cik": cik,
                "processed_filings": len(accessions),
                "recent_accessions": list(accessions)[-10:],
                "last_updated": latest_end.strftime("%Y-%m-%d")
                if latest_end and hasattr(latest_end, "strftime")
                else (str(latest_end)[:10] if latest_end else None),
            }
        except Exception as e:
            logger.error(f"Error getting company summary for CIK {cik}: {e}")
            return {}

    def cleanup(self):
        """Clean up resources"""
        try:
            self.db_config.disconnect()
            logger.info("Application cleanup completed")
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")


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

    return True


def download_xbrl_file_if_needed(
    sec_client, cik: str, accession_number: str, args
) -> bool:
    """
    Download XBRL file if it doesn't already exist locally.
    This is a placeholder for XBRL download logic.
    """
    # For now, we'll just log that we would download the XBRL file
    # In a real implementation, you would:
    # 1. Check if XBRL file already exists locally
    # 2. If not, download it using SEC client's XBRL discovery logic
    # 3. Save it to a designated directory

    print(f"    📥 XBRL file download check: {accession_number}")

    # TODO: Implement actual XBRL file download logic
    # This would involve:
    # - Using the SEC client's _discover_xbrl_url method
    # - Downloading the XBRL file to a local directory
    # - Handling file naming and organization

    # For now, return True to indicate successful processing
    return True


def _collect_company_tokens(args: argparse.Namespace) -> list[str]:
    """Collect raw ticker/CIK tokens from ``--companies`` and/or ``--file``."""
    import re as _re
    from pathlib import Path

    tokens: list[str] = []
    if args.companies:
        tokens.extend(t.strip() for t in args.companies if t and t.strip())
    if args.file:
        fpath = Path(args.file)
        if not fpath.exists():
            print(f"❌ Companies file not found: {args.file}")
            sys.exit(1)
        for raw_line in fpath.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            tokens.extend(t for t in _re.split(r"[,\s]+", line) if t)
    return tokens


def _dispatch_earnings_cli(
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    *,
    earnings_forms: Optional[List[str]] = None,
    override_tokens: Optional[List[str]] = None,
    force_latest_single: Optional[bool] = None,
) -> None:
    """Dispatch 8-K/6-K earnings runs (live latest or historical backfill)."""
    import re as _re

    if args.failures:
        from gotham.interface.cli.earnings_failures import main as failures_main

        fail_argv: list[str] = []
        if args.companies:
            fail_argv.extend(["--ticker", *args.companies])
        failures_main(fail_argv)
        return

    tokens = (
        list(override_tokens)
        if override_tokens is not None
        else _collect_company_tokens(args)
    )
    if not tokens:
        print(
            "❌ Earnings mode requires --companies TICKER/CIK [...] or --file FILE (or --failures)"
        )
        sys.exit(1)

    ciks = [t.zfill(10) for t in tokens if _re.fullmatch(r"\d{1,10}", t)]
    tickers = [t.upper() for t in tokens if not _re.fullmatch(r"\d{1,10}", t)]

    forms = list(earnings_forms) if earnings_forms else ["8-K"]

    stmt_arg: Optional[str] = None
    if args.statement:
        stmt_parts = []
        for part in str(args.statement).split(","):
            part = part.strip()
            if part:
                stmt_parts.append(canonicalize_statement_type(part))
        if stmt_parts:
            stmt_arg = ",".join(stmt_parts)

    quarter_num: Optional[int] = None
    if args.fiscal_quarter:
        q_norm = normalize_quarter(args.fiscal_quarter)  # e.g. 'Q2'
        quarter_num = int(q_norm[1:])

    year_explicit = any(a == "--year" or a.startswith("--year=") for a in raw_argv)
    # Decide single-latest live run vs. multi-filing backfill:
    # - --latest, --url, or --earnings (without period/year filters) → single latest live run
    # - --form 6-K / --form 8-K (without --latest/--url) → backfill from --year (default 2010) to now
    if force_latest_single is not None:
        run_single_live = force_latest_single
    elif args.url or getattr(args, "pdf", None):
        run_single_live = True
    elif args.latest:
        run_single_live = True
    elif args.earnings and not (
        year_explicit
        or args.end_year is not None
        or args.fiscal_year is not None
        or quarter_num is not None
        or args.upsert
        or args.replace
        or (args.accession is not None and len(args.accession) > 1)
    ):
        run_single_live = True
    else:
        run_single_live = False

    if not run_single_live:
        from gotham.interface.cli.earnings_backfill import main as backfill_main

        if ciks and tickers:
            print(
                "❌ Earnings backfill accepts either tickers or CIKs in one command (not mixed)"
            )
            sys.exit(1)
        bf_argv: list[str] = []
        if tickers:
            bf_argv.extend(["--ticker", *tickers])
        else:
            bf_argv.extend(["--cik", *ciks])
        for form in forms:
            bf_argv.extend(["--form", form])
        # Default --year is 2010 unless --fiscal-year pins a specific year
        if args.fiscal_year is None:
            bf_argv.extend(["--from-year", str(args.year)])
        elif year_explicit:
            bf_argv.extend(["--from-year", str(args.year)])
        if args.end_year is not None:
            bf_argv.extend(["--to-year", str(args.end_year)])
        if args.fiscal_year is not None:
            bf_argv.extend(["--fiscal-year", str(args.fiscal_year)])
        if quarter_num is not None:
            bf_argv.extend(["--fiscal-quarter", str(quarter_num)])
        if args.latest:
            bf_argv.append("--latest")
        if args.accession:
            bf_argv.extend(["--accession", *args.accession])
        if stmt_arg:
            bf_argv.extend(["--statements", stmt_arg])
        if args.upsert:
            bf_argv.append("--upsert")
        if args.replace:
            bf_argv.append("--replace")
        if args.guidance_only:
            bf_argv.append("--guidance-only")
        if args.dry_run:
            bf_argv.append("--dry-run")
        if args.verbose or args.debug:
            bf_argv.append("-v")
        backfill_main(bf_argv)
        return

    from gotham.interface.cli.earnings import main as earnings_main

    e_argv: list[str] = []
    if tickers:
        e_argv.extend(["--ticker", *tickers])
    if ciks:
        e_argv.extend(["--cik", *ciks])
    if forms:
        e_argv.extend(["--form", forms[0]])
    if args.url:
        e_argv.extend(["--filing-url", args.url])
    if getattr(args, "pdf", None):
        e_argv.extend(["--pdf", str(Path(args.pdf).expanduser().resolve())])
    if args.accession:
        e_argv.extend(["--accession", args.accession[0]])
    if args.quarterly_only:
        e_argv.append("--quarterly-only")
    if args.guidance_only:
        e_argv.append("--guidance-only")
    if args.upsert:
        e_argv.append("--upsert")
    if args.replace:
        e_argv.append("--replace")
    if stmt_arg:
        e_argv.extend(["--statements", stmt_arg])
    if args.dry_run:
        e_argv.append("--dry-run")
    if args.verbose or args.debug:
        e_argv.append("-v")
    earnings_main(e_argv)


def _run_mode_label(args: argparse.Namespace) -> str:
    """Return a concise mode string for the persisted run report."""
    parts: list[str] = []
    if getattr(args, "guidance_only", False):
        parts.append("guidance_only")
    if getattr(args, "replace", False):
        parts.append("replace")
    elif getattr(args, "upsert", False):
        parts.append("upsert")
    if getattr(args, "latest", False):
        parts.append("latest")
    return "+".join(parts) if parts else "default"


def _safe_get_report_db() -> Any:
    """Return ``normalize_data`` DB handle, or None if unavailable."""
    try:
        from gotham.application.reporting.run_report import get_normalize_db

        return get_normalize_db()
    except Exception:
        return None


def _run_mixed_forms_cli(
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    form_spec: Dict[str, Any],
    companies: List[str],
    *,
    fiscal_quarter: Optional[str],
    target_statement: Optional[str],
    html_download_path: str,
    progress: "ProgressManager",
    run_log: Any = None,
) -> None:
    """Process combined XBRL + earnings forms (e.g. ``--form 8k-10k-10q``, ``--form 20f-6k``)."""
    import time as _time
    from datetime import timezone as _tz
    from gotham.application.reporting.run_report import (
        build_run_report,
        diff_stage,
        print_run_report,
        save_run_report,
        snapshot_company_state,
    )

    sec_client = SECAPIClient()
    report_db = _safe_get_report_db() if not getattr(args, "dry_run", False) else None

    for cik in companies:
        label = (
            progress.cik_labels.get(cik) or sec_client.get_ticker_from_cik(cik) or cik
        )
        xbrl_forms = list(form_spec["xbrl_forms"])
        earnings_forms = list(form_spec["earnings_forms"])
        company_started_utc = datetime.now(_tz.utc)
        stages: list[dict[str, Any]] = []

        # With --latest, pick the SINGLE newest filing across all selected forms
        if args.latest:
            company_data, filings_list = sec_client.get_company_submissions(
                cik, start_year=args.year, end_year=args.end_year
            )
            if not company_data:
                print(f"❌ Failed to fetch SEC submissions for {label} ({cik})")
                continue
            allowed = set(xbrl_forms) | set(earnings_forms)
            candidates = [f for f in filings_list if f.get("form") in allowed]
            candidates.sort(key=lambda f: f.get("filingDate", ""), reverse=True)
            if not candidates:
                print(
                    f"⚠️  No matching filings found for {label} ({', '.join(sorted(allowed))})"
                )
                continue
            newest = candidates[0]
            newest_form = str(newest.get("form") or "")
            snap_before = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            t0 = _time.perf_counter()
            if newest_form in earnings_forms:
                _dispatch_earnings_cli(
                    args,
                    raw_argv,
                    earnings_forms=[newest_form],
                    override_tokens=[cik],
                    force_latest_single=True,
                )
            else:
                app = SECDataScraperApp(
                    start_year=args.year,
                    end_year=args.end_year,
                    enable_dimensions=not args.no_dimensions,
                    target_fiscal_year=args.fiscal_year,
                    target_fiscal_quarter=fiscal_quarter,
                    target_statement=target_statement,
                    reload=args.upsert or args.replace,
                    replace=args.replace,
                    latest=True,
                    html_download_path=html_download_path,
                    enable_reconciliation=not args.no_reconciliation,
                    no_new_concept=args.no_new_concept,
                    enable_restatements=not getattr(args, "no_restated", False),
                    guidance_only=args.guidance_only,
                    target_forms=[newest_form],
                    progress=progress,
                )
                if app.setup_database():
                    app.process_multiple_companies([cik], resume=True)
                    app.cleanup()
            snap_after = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            stages.append(
                diff_stage(
                    snap_before,
                    snap_after,
                    stage_name=newest_form,
                    stage_forms=[newest_form],
                    duration_seconds=_time.perf_counter() - t0,
                )
            )
            # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
            if (
                report_db is not None
                and not args.guidance_only
                and not getattr(args, "dry_run", False)
            ):
                try:
                    from gotham.application.company_profile.agent import (
                        refresh_company_profile,
                    )

                    refresh_company_profile(
                        cik,
                        db=report_db,
                        mode="default",
                        **company_profile_kwargs(html_dir=html_download_path or None),
                    )
                except Exception as _prof_exc:  # noqa: BLE001
                    logger.debug(
                        "Post-run company profile refresh skipped for %s: %s",
                        label,
                        _prof_exc,
                    )

            report = build_run_report(
                serial_number=getattr(run_log, "serial_number", "0000"),
                ticker=label,
                cik=cik,
                forms_requested=str(args.form or ""),
                mode=_run_mode_label(args),
                log_file=str(getattr(run_log, "path", "")),
                started_at_utc=company_started_utc,
                finished_at_utc=datetime.now(_tz.utc),
                stages=stages,
                target_fiscal_year=args.fiscal_year,
                target_quarter=fiscal_quarter,
                target_statement=target_statement,
            )
            save_run_report(report_db, report)
            rendered = print_run_report(report, console=progress.console)
            if run_log is not None:
                run_log.write_raw(rendered)
            continue

        # Determine execution order for combined XBRL + earnings runs:
        # - Foreign (20-F + 6-K): run annual 20-F FIRST, then 6-K SECOND.
        # - US (8-K + 10-K/10-Q): run 8-K FIRST, then 10-K/10-Q SECOND so official
        #   XBRL updates matching concepts in place while retaining any extra
        #   statement/guidance values that were only reported in the 8-K.
        is_foreign_combo = bool(set(xbrl_forms) & {"20-F", "20-F/A"})

        def _run_xbrl_pass() -> None:
            if not xbrl_forms:
                return
            app = SECDataScraperApp(
                start_year=args.year,
                end_year=args.end_year,
                enable_dimensions=not args.no_dimensions,
                target_fiscal_year=args.fiscal_year,
                target_fiscal_quarter=fiscal_quarter,
                target_statement=target_statement,
                reload=args.upsert or args.replace,
                replace=args.replace,
                latest=False,
                html_download_path=html_download_path,
                enable_reconciliation=not args.no_reconciliation,
                no_new_concept=args.no_new_concept,
                enable_restatements=not getattr(args, "no_restated", False),
                guidance_only=args.guidance_only,
                target_forms=xbrl_forms,
                progress=progress,
            )
            if app.setup_database():
                app.process_multiple_companies([cik], resume=True)
                app.cleanup()

        def _run_earnings_pass() -> None:
            if not earnings_forms:
                return
            _dispatch_earnings_cli(
                args,
                raw_argv,
                earnings_forms=earnings_forms,
                override_tokens=[cik],
                force_latest_single=False,
            )

        snap_cur = snapshot_company_state(
            report_db,
            cik,
            fiscal_year=args.fiscal_year,
            quarter=fiscal_quarter,
            statement_type=target_statement,
        )
        ordered_passes = (
            [
                ("20-F", xbrl_forms, _run_xbrl_pass),
                ("/".join(earnings_forms), earnings_forms, _run_earnings_pass),
            ]
            if is_foreign_combo
            else [
                ("/".join(earnings_forms), earnings_forms, _run_earnings_pass),
                ("/".join(xbrl_forms), xbrl_forms, _run_xbrl_pass),
            ]
        )
        for stage_name, stage_forms, fn in ordered_passes:
            t0 = _time.perf_counter()
            fn()
            snap_next = snapshot_company_state(
                report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            stages.append(
                diff_stage(
                    snap_cur,
                    snap_next,
                    stage_name=stage_name,
                    stage_forms=stage_forms,
                    duration_seconds=_time.perf_counter() - t0,
                )
            )
            snap_cur = snap_next

        # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
        if (
            report_db is not None
            and not args.guidance_only
            and not getattr(args, "dry_run", False)
        ):
            try:
                from gotham.application.company_profile.agent import (
                    refresh_company_profile,
                )

                refresh_company_profile(
                    cik,
                    db=report_db,
                    mode="default",
                    **company_profile_kwargs(html_dir=html_download_path or None),
                )
            except Exception as _prof_exc:  # noqa: BLE001
                logger.debug(
                    "Post-run company profile refresh skipped for %s: %s",
                    label,
                    _prof_exc,
                )

        report = build_run_report(
            serial_number=getattr(run_log, "serial_number", "0000"),
            ticker=label,
            cik=cik,
            forms_requested=str(args.form or ""),
            mode=_run_mode_label(args),
            log_file=str(getattr(run_log, "path", "")),
            started_at_utc=company_started_utc,
            finished_at_utc=datetime.now(_tz.utc),
            stages=stages,
            target_fiscal_year=args.fiscal_year,
            target_quarter=fiscal_quarter,
            target_statement=target_statement,
        )
        save_run_report(report_db, report)
        rendered = print_run_report(report, console=progress.console)
        if run_log is not None:
            run_log.write_raw(rendered)


def main(argv: Optional[Sequence[str]] = None):
    import argparse
    from pathlib import Path

    # Set up argument parser
    parser = argparse.ArgumentParser(
        prog="main",
        description=(
            "SEC EDGAR Data Scraper — downloads and normalises annual/quarterly "
            "10-K/10-Q/20-F XBRL "
            "filings from the SEC API into MongoDB.\n\n"
            "Quickstart examples:\n"
            "  main --file tickers.txt\n"
            "  main --companies 0000320193 0001065280 --year 2015 --end-year 2026\n"
            "  main --companies AAPL NFLX --form 10-K --upsert --fiscal-year 2023\n"
            "  main --companies AAPL --fiscal-year 2023 --quarter Q2 --statement balance_sheet\n"
            "  main --url https://www.sec.gov/Archives/edgar/data/1065280/.../nflx-20230930.htm"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # --- Company / filing selection ----------------------------------------
    src = parser.add_argument_group("Company / filing selection")
    src.add_argument(
        "--companies",
        nargs="+",
        metavar="CIK_OR_TICKER",
        help="One or more company CIKs or ticker symbols to process (e.g. AAPL 0001065280).",
    )
    src.add_argument(
        "--file",
        metavar="FILE",
        help="Path to a plain-text file containing one CIK or ticker per line.",
    )
    src.add_argument(
        "--url",
        "--filing-url",
        dest="url",
        metavar="URL",
        help="Process a single filing directly from its URL (SEC EDGAR URL for XBRL, "
        "or press-release HTML / external PDF URL for 8-K/6-K).",
    )
    src.add_argument(
        "--pdf",
        "--pdf-path",
        dest="pdf",
        metavar="PATH",
        help="Extract an 8-K/6-K earnings release directly from a local PDF file on disk.",
    )

    # --- Year / period filtering -------------------------------------------
    period = parser.add_argument_group("Year / period filtering")
    period.add_argument(
        "--year",
        type=int,
        default=2010,
        metavar="YEAR",
        help="Earliest filing year to include (default: 2010). "
        "Combined with --end-year this defines a closed range.",
    )
    period.add_argument(
        "--end-year",
        type=int,
        metavar="YEAR",
        help="Latest filing year to include (inclusive). "
        "Omit to process all filings from --year onwards. "
        "Example: --year 2015 --end-year 2026.",
    )
    period.add_argument(
        "--fiscal-year",
        type=int,
        metavar="YEAR",
        help="Restrict processing to the annual 10-K filing for a specific fiscal year "
        "(e.g. 2024), unless --fiscal-quarter is also provided. "
        "Overrides --year / --end-year for period matching.",
    )
    period.add_argument(
        "--fiscal-quarter",
        "--quarter",
        "-q",
        dest="fiscal_quarter",
        type=str,
        help="Restrict to a specific fiscal quarter within --fiscal-year (e.g. Q1, Q2, Q3, Q4, or 1, 2, 3, 4). "
        "Requires --fiscal-year.",
    )
    period.add_argument(
        "--statement",
        "--statement-type",
        "-s",
        dest="statement",
        type=str,
        help="Restrict processing to a specific financial statement "
        "(e.g. balance_sheet, income, cash_flow).",
    )

    # --- Processing behaviour ----------------------------------------------
    proc = parser.add_argument_group("Processing behaviour")
    proc.add_argument(
        "--upsert",
        action="store_true",
        dest="upsert",
        help="Non-destructive upsert: reprocess already-stored filings, preserving "
        "correct values, updating differing values in place, and filling missing gaps. "
        "Scope with --year / --end-year or --fiscal-year / --fiscal-quarter.",
    )
    proc.add_argument(
        "--replace",
        action="store_true",
        dest="replace",
        help="Hard replace: delete ALL existing values for the target period first, "
        "then insert fresh extracted values. Cannot be combined with --upsert.",
    )
    proc.add_argument(
        "--latest",
        action="store_true",
        help="Process only the most recent filing from the SEC for each company. "
        "With --upsert, reprocess and upsert only that selected filing.",
    )
    proc.add_argument(
        "--no-dimensions",
        action="store_true",
        help="Skip dimensional (segment / product / geography) data extraction. "
        "Dimensions are enabled by default.",
    )
    proc.add_argument(
        "--no-reconciliation",
        action="store_true",
        help="Disable the post-processing gap-fill step that back-fills missing "
        "periods from SEC companyfacts (enabled by default).",
    )
    proc.add_argument(
        "--fix-hierarchy",
        "--fix-hi",
        action="store_true",
        dest="fix_hierarchy",
        help="Propose a fixed stored hierarchy for the selected companies/statement "
        "using the ADK Hierarchy Agent + SEC .htm tables, and print the changes "
        "(dry run). Add --apply to write them (validated, backed up first).",
    )
    proc.add_argument(
        "--apply",
        action="store_true",
        dest="apply",
        help="With --fix-hierarchy: write the validated changes (a backup is saved "
        "to hierarchy_fix_backups first). Without it nothing is written.",
    )
    proc.add_argument(
        "--no-new-concept",
        action="store_true",
        dest="no_new_concept",
        help="Keep the stored hierarchy untouched: allow mapping incoming tags to "
        "existing stored concepts, and skip genuinely new concepts so values "
        "are only inserted into existing hierarchy concepts.",
    )
    proc.add_argument(
        "--fill-restated",
        action="store_true",
        dest="fill_restated",
        help="Backfill restated values only for already-inserted companies: scans "
        "SEC filings chronologically and updates ONLY existing stored rows "
        "that have genuine restated values (hierarchy and unchanged rows untouched).",
    )
    proc.add_argument(
        "--no-restated",
        action="store_true",
        dest="no_restated",
        help="Disable comparative prior-period restatement tracking (enabled by default).",
    )
    proc.add_argument(
        "--guidance-only",
        "--guidence-only",
        action="store_true",
        dest="guidance_only",
        help="Extract and save forward-looking MD&A guidance only — skips XBRL "
        "extraction, financial statement normalization/persistence, and "
        "post-processing company stages.",
    )
    proc.add_argument(
        "--profile-only",
        action="store_true",
        dest="profile_only",
        help="Create/update company_profiles from SEC submissions, DEI share counts, "
        "and latest 10-K/20-F sections.",
    )

    # --- HTML download options --------------------------------------------
    html = parser.add_argument_group("HTML filing downloads")
    html.add_argument(
        "--no-download-html-filings",
        action="store_true",
        help="Skip HTML filing downloads entirely. "
        "By default, filings are saved to SEC_HTML_DOWNLOAD_PATH when that "
        "env variable is set.",
    )
    html.add_argument(
        "--only-download-files",
        action="store_true",
        help="Download HTML filings only — no XBRL extraction or database writes. "
        "Requires SEC_HTML_DOWNLOAD_PATH to be set.",
    )

    # --- Form / 8-K & 6-K Earnings selection ------------------------------
    earn = parser.add_argument_group("Form / 8-K & 6-K Earnings selection")
    earn.add_argument(
        "--form",
        "--from",
        dest="form",
        type=str,
        default=None,
        metavar="FORM",
        help="SEC form(s) to process (required): 10-K, 10-Q, 10k-10q, 20-F, "
        "8-K, 6-K, 8k-10k-10q (US: 8-K first, then 10-K/10-Q), "
        "20f-6k (Foreign: 20-F first, then 6-K).",
    )
    earn.add_argument(
        "--earnings",
        action="store_true",
        help="Shortcut to extract 8-K/6-K earnings press releases (or IR PDFs). "
        "With --form 8-K or --form 6-K, --earnings is optional.",
    )
    earn.add_argument(
        "--accession",
        nargs="+",
        default=None,
        metavar="ACCESSION",
        help="Pin one or more exact accession numbers for 8-K/6-K earnings.",
    )
    earn.add_argument(
        "--quarterly-only",
        action="store_true",
        help="With 8-K/6-K earnings: skip annual filings and post-save Q4 derivation.",
    )
    earn.add_argument(
        "--dry-run",
        action="store_true",
        help="With 8-K/6-K earnings: preview matching filings / test connectivity "
        "without LLM calls or database writes.",
    )
    earn.add_argument(
        "--failures",
        action="store_true",
        help="List degraded/failed 8-K/6-K earnings runs from MongoDB.",
    )

    # --- Output / logging -------------------------------------------------
    log = parser.add_argument_group("Output / logging")
    log.add_argument(
        "--verbose",
        action="store_true",
        help="Print detailed per-filing log output. Disables the progress bars.",
    )
    log.add_argument(
        "--debug",
        action="store_true",
        help="Print DEBUG-level logs (implies --verbose). Use for troubleshooting.",
    )

    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_args(raw_argv)

    if args.upsert and args.replace:
        print("❌ --upsert and --replace cannot be used together (choose one).")
        sys.exit(1)

    if args.url and args.pdf:
        print("❌ Provide either --url/--filing-url or --pdf/--pdf-path, not both.")
        sys.exit(1)

    if args.pdf and not Path(args.pdf).expanduser().is_file():
        print(f"❌ PDF file not found: {args.pdf}")
        sys.exit(1)

    # Read-only failure report doesn't require --form
    if args.failures:
        _dispatch_earnings_cli(args, raw_argv, earnings_forms=["8-K"])
        return

    # Require --form (or --from) for all filing processing so nothing runs accidentally
    if (
        not args.form
        and not args.fix_hierarchy
        and not args.profile_only
        and not getattr(args, "fill_restated", False)
    ):
        if args.earnings:
            print(
                "❌ --form is required even with --earnings (e.g. --form 8-K or --form 6-K)."
            )
        else:
            print("❌ --form is required (nothing processed).")
        print("💡 Specify which SEC form(s) to process:")
        print("   --form 10k-10q      (10-K and 10-Q only)")
        print("   --form 20-F         (20-F / 20-F/A only)")
        print("   --form 8-K          (8-K earnings releases)")
        print("   --form 6-K          (6-K foreign earnings releases)")
        print(
            "   --form 8k-10k-10q   (US: 8-K first, then 10-K/10-Q; retains 8-K-only values/guidance)"
        )
        print("   --form 20f-6k       (Foreign: 20-F first, then 6-K)")
        sys.exit(1)

    try:
        form_spec = parse_form_selection(args.form)
    except ValueError as e:
        print(f"❌ {e}")
        sys.exit(1)

    if args.pdf and not form_spec["earnings_forms"]:
        print(
            "❌ --pdf/--pdf-path is only supported with earnings forms (--form 8-K or --form 6-K)."
        )
        sys.exit(1)

    # --verbose implies debug-level console; --debug is the highest detail
    is_verbose = args.verbose or args.debug

    # Configure logging
    if args.debug:
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="DEBUG", detailed=True, console_output=True)
        logger.info("Debug logging enabled")
    elif args.verbose:
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="INFO", detailed=True, console_output=True)
        logger.info("Verbose logging enabled")
    else:
        # Clean mode: suppress logger console output; detailed logs go to the run log file
        from gotham.infrastructure.observability.logging import LoggerConfig

        LoggerConfig.setup_logging(level="INFO", console_output=False)

    # Always write full detailed logs for every run into:
    #   <repo>/logs/<serialnumber>-<ticker>-<timestamp_utc>.log
    from gotham.infrastructure.observability.run_logger import RunLogSession

    _log_ticker_tokens: list[str] = []
    if args.companies:
        _log_ticker_tokens = list(args.companies)
    elif args.file:
        _log_ticker_tokens = [Path(args.file).stem]
    elif args.url:
        _url_info = parse_sec_filing_url(args.url)
        if _url_info and _url_info.get("cik"):
            _log_ticker_tokens = [_url_info["cik"]]
    _run_logs_dir = Path(__file__).resolve().parent / "logs"
    run_log = RunLogSession(
        _log_ticker_tokens or "RUN", log_dir=_run_logs_dir, debug=args.debug
    )
    run_log.attach()

    # Dispatch pure earnings runs (--form 8-K / --form 6-K) with unified log + DB/console report
    if form_spec["earnings_forms"] and not form_spec["xbrl_forms"]:
        import time as _time
        from datetime import timezone as _tz
        from gotham.application.reporting.run_report import (
            build_run_report,
            diff_stage,
            print_run_report,
            save_run_report,
            snapshot_company_state,
        )

        try:
            _e_started = datetime.now(_tz.utc)
            _e_db = _safe_get_report_db() if not args.dry_run else None
            _e_q = (
                normalize_quarter(args.fiscal_quarter) if args.fiscal_quarter else None
            )
            _e_stmt = (
                canonicalize_statement_type(args.statement) if args.statement else None
            )
            _e_targets: list[tuple[str, str]] = []
            if _e_db is not None and args.companies:
                try:
                    from gotham.infrastructure.sec.ticker_resolver import (
                        get_ticker_to_cik as _g2c,
                    )

                    _tmap = {k.upper(): v for k, v in _g2c().items()}
                except Exception:
                    _tmap = {}
                for tok in args.companies:
                    tok_s = str(tok).strip()
                    if not tok_s:
                        continue
                    if tok_s.isdigit():
                        _e_targets.append((tok_s.zfill(10), tok_s.zfill(10)))
                    elif tok_s.upper() in _tmap:
                        _e_targets.append((_tmap[tok_s.upper()], tok_s.upper()))

            _snaps_before = {
                cik: snapshot_company_state(
                    _e_db,
                    cik,
                    fiscal_year=args.fiscal_year,
                    quarter=_e_q,
                    statement_type=_e_stmt,
                )
                for cik, _lbl in _e_targets
            }
            _t0 = _time.perf_counter()
            _dispatch_earnings_cli(
                args,
                raw_argv,
                earnings_forms=form_spec["earnings_forms"],
            )
            _elapsed = _time.perf_counter() - _t0
            if _e_db is not None and _e_targets and not args.dry_run:
                _e_finished = datetime.now(_tz.utc)
                for cik, lbl in _e_targets:
                    if not args.guidance_only:
                        try:
                            from gotham.application.company_profile.agent import (
                                refresh_company_profile,
                            )

                            refresh_company_profile(
                                cik,
                                db=_e_db,
                                mode="default",
                                **company_profile_kwargs(),
                            )
                        except Exception as _prof_exc:  # noqa: BLE001
                            logger.debug(
                                "Post-run company profile refresh skipped for %s: %s",
                                lbl,
                                _prof_exc,
                            )
                    _snap_after = snapshot_company_state(
                        _e_db,
                        cik,
                        fiscal_year=args.fiscal_year,
                        quarter=_e_q,
                        statement_type=_e_stmt,
                    )
                    _stage = diff_stage(
                        _snaps_before[cik],
                        _snap_after,
                        stage_name="/".join(form_spec["earnings_forms"]),
                        stage_forms=form_spec["earnings_forms"],
                        duration_seconds=_elapsed,
                    )
                    _rep = build_run_report(
                        serial_number=run_log.serial_number,
                        ticker=lbl,
                        cik=cik,
                        forms_requested=str(args.form or ""),
                        mode=_run_mode_label(args),
                        log_file=str(run_log.path),
                        started_at_utc=_e_started,
                        finished_at_utc=_e_finished,
                        stages=[_stage],
                        target_fiscal_year=args.fiscal_year,
                        target_quarter=_e_q,
                        target_statement=_e_stmt,
                    )
                    save_run_report(_e_db, _rep)
                    _rendered = print_run_report(_rep)
                    run_log.write_raw(_rendered)
            return
        finally:
            run_log.close()

    # Build the Rich progress manager (verbose=True disables live bars)
    progress = ProgressManager(verbose=is_verbose, parallel=False)

    # Install a SIGINT handler so the first Ctrl+C immediately tears down the
    # progress bars (stopping any half-drawn refresh) before the normal
    # KeyboardInterrupt unwinding runs the graceful shutdown path below.
    import signal as _signal

    def _handle_sigint(signum, frame):
        try:
            progress.close_all()
        except Exception:
            pass
        raise KeyboardInterrupt

    _signal.signal(_signal.SIGINT, _handle_sigint)

    # Log startup information
    logger.info("=" * 80)
    logger.info("SEC Data Scraper v9 - Enhanced with DRY Principles")
    logger.info("=" * 80)
    logger.info(f"Arguments: {vars(args)}")
    if not getattr(args, "only_download_files", False) and not getattr(
        args, "dry_run", False
    ):
        from gotham.infrastructure.verification.sec_html_gate import (
            log_chromium_sandbox_status,
        )

        log_chromium_sandbox_status("cli", keep_warm=True)

    # Validate arguments
    fiscal_quarter = None
    if args.fiscal_quarter:
        try:
            fiscal_quarter = normalize_quarter(args.fiscal_quarter)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)

    target_statement = None
    if args.statement:
        try:
            target_statement = canonicalize_statement_type(args.statement)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)

    if fiscal_quarter and not args.fiscal_year:
        print("❌ --fiscal-quarter/--quarter requires --fiscal-year to be specified")
        sys.exit(1)

    if args.fiscal_year and args.fiscal_year < 1990:
        print("❌ --fiscal-year must be 1990 or later")
        sys.exit(1)

    if args.end_year is not None and args.end_year < args.year:
        print(
            f"❌ --end-year ({args.end_year}) cannot be earlier than --year ({args.year})"
        )
        sys.exit(1)

    # Validate conflicting options for --url
    if args.url:
        if args.companies or args.file:
            print("❌ --url cannot be used with --companies or --file")
            sys.exit(1)
        if args.only_download_files:
            print("❌ --url cannot be used with --only-download-files")
            sys.exit(1)

    if args.guidance_only:
        if args.only_download_files:
            print(
                "❌ --guidance-only/--guidence-only cannot be used with --only-download-files"
            )
            sys.exit(1)
        if args.fix_hierarchy:
            print(
                "❌ --guidance-only/--guidence-only cannot be used with --fix-hierarchy"
            )
            sys.exit(1)

    # HTML download: enabled by default; disabled only with --no-download-html-filings.
    html_download_path = ""
    if not args.no_download_html_filings:
        raw_download_path = os.getenv("SEC_HTML_DOWNLOAD_PATH") or str(
            Path.home() / "sec_html_filings"
        )
        try:
            html_path = Path(raw_download_path)
            html_path.mkdir(parents=True, exist_ok=True)
            if not html_path.is_dir():
                print(
                    f"⚠️  HTML download path is not a directory: {raw_download_path} — HTML downloads disabled"
                )
                html_download_path = ""
            else:
                html_download_path = str(html_path.resolve())
                if is_verbose:
                    progress.write(
                        f"📁 HTML filings will be saved to: {html_download_path}"
                    )
        except Exception as e:
            print(f"⚠️  Invalid HTML download path: {e} — HTML downloads disabled")
            html_download_path = ""

    try:
        # Handle --url option for single filing processing
        if args.url:
            print(f"\n🔗 Processing single filing from URL...")
            print(f"URL: {args.url}")
            print(f"{'=' * 50}")

            # Parse the URL to extract CIK and accession number
            filing_info = parse_sec_filing_url(args.url)
            if not filing_info:
                print(f"❌ Failed to parse SEC filing URL: {args.url}")
                print("💡 Supported URL formats:")
                print(
                    "   - https://www.sec.gov/cgi-bin/viewer?action=view&cik=320193&accession_number=0000320193-23-000077"
                )
                print(
                    "   - https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/aapl-20230701.htm"
                )
                print(
                    "   - https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/"
                )
                sys.exit(1)

            cik = filing_info["cik"]
            accession_number = filing_info["accession_number"]

            print(f"📊 Extracted filing information:")
            print(f"   CIK: {cik}")
            print(f"   Accession Number: {accession_number}")
            print(f"{'=' * 50}")

            # Initialize scraper app
            app = SECDataScraperApp(
                start_year=args.year,
                end_year=args.end_year,
                enable_dimensions=not args.no_dimensions,
                target_fiscal_year=args.fiscal_year,
                target_fiscal_quarter=fiscal_quarter,
                target_statement=target_statement,
                reload=args.upsert or args.replace,
                replace=args.replace,
                latest=False,  # Not applicable for single filing
                html_download_path=html_download_path,
                enable_reconciliation=not args.no_reconciliation,
                no_new_concept=args.no_new_concept,
                enable_restatements=not getattr(args, "no_restated", False),
                guidance_only=args.guidance_only,
                progress=progress,
            )

            if not app.setup_database():
                print("❌ Failed to setup database")
                sys.exit(1)

            # Process the single filing
            success = app.process_single_filing_from_url(cik, accession_number)

            # Cleanup
            app.cleanup()

            # Show results
            print(f"\n{'=' * 50}")
            if success:
                print(f"✅ Filing processed successfully!")
                print(f"   CIK: {cik}")
                print(f"   Accession Number: {accession_number}")
            else:
                print(f"❌ Failed to process filing")
                print(f"   CIK: {cik}")
                print(f"   Accession Number: {accession_number}")
                print(f"   Check logs for details")
            print(f"{'=' * 50}")

            sys.exit(0 if success else 1)

        # Load companies
        companies = []
        if args.companies:
            import re as _re

            try:
                from gotham.infrastructure.sec.ticker_resolver import (
                    get_ticker_to_cik as _get_ticker_to_cik,
                )

                _ticker_map = {k.upper(): v for k, v in _get_ticker_to_cik().items()}
            except Exception:
                _ticker_map = {}

            _sec_client_tmp = SECAPIClient()
            for token in args.companies:
                token = token.strip()
                if not token:
                    continue
                if _re.fullmatch(r"\d{1,10}", token):
                    # Numeric — treat as CIK
                    cik_resolved = token.zfill(10)
                    companies.append(cik_resolved)
                else:
                    # Try ticker lookup first
                    mapped = _ticker_map.get(token.upper())
                    if mapped:
                        companies.append(mapped)
                        progress.cik_labels[mapped] = token.upper()
                    else:
                        print(f"⚠️  Unknown ticker or CIK: {token} — skipping")
            print(f"Using specified companies: {companies}")
        elif args.file:
            companies_file = Path(args.file)
            if companies_file.exists():
                if is_verbose:
                    print(f"Loading companies/tickers from {args.file}...")
                import json
                import re

                # Load ticker -> CIK mapping once (case-insensitive keys)
                try:
                    from gotham.infrastructure.sec.ticker_resolver import (
                        get_ticker_to_cik,
                    )

                    ticker_map = {k.upper(): v for k, v in get_ticker_to_cik().items()}
                except Exception:
                    ticker_map = {}

                # Initialize SEC client for validation of new entries
                sec_client = SECAPIClient()

                with open(companies_file, "r") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line or line.startswith("#"):
                            continue

                        # Split tokens by commas or whitespace so one line can contain multiple entries
                        tokens = re.split(r"[,\s]+", line)
                        for token in tokens:
                            token = token.split("#")[0].strip()
                            if not token:
                                continue

                            cik_resolved = None

                            # If token looks like a numeric CIK, validate and append
                            if re.fullmatch(r"\d{1,10}", token):
                                cik_val = token.zfill(10)
                                # Validate CIK exists in SEC
                                if sec_client.validate_cik(cik_val):
                                    cik_resolved = cik_val
                                    if is_verbose:
                                        print(f"✅ Validated CIK: {token}")
                                else:
                                    progress.write(
                                        f"❌ CIK not found in SEC: {token} — skipping"
                                    )
                            else:
                                # Treat token as ticker symbol
                                mapped = ticker_map.get(token.upper())
                                if mapped:
                                    cik_resolved = mapped
                                    if is_verbose:
                                        print(
                                            f"✅ Found ticker in tickers.json: {token} → {mapped}"
                                        )
                                else:
                                    # Try to treat it as a CIK anyway (in case it's an unpadded CIK)
                                    if sec_client.validate_cik(token):
                                        cik_resolved = token.zfill(10)
                                        if is_verbose:
                                            print(
                                                f"✅ Validated as CIK in SEC: {token}"
                                            )
                                    else:
                                        progress.write(
                                            f"⚠️  Unknown ticker or CIK: {token} — skipping"
                                        )

                            if cik_resolved:
                                companies.append(cik_resolved)
                                # Remember the symbol the user typed so the
                                # progress bar can show it (CIK->ticker reverse
                                # lookup may return a different sibling ticker).
                                if not re.fullmatch(r"\d{1,10}", token):
                                    progress.cik_labels[cik_resolved] = token.upper()

                if is_verbose:
                    print(f"Loaded {len(companies)} companies from {args.file}")
            else:
                progress.write(f"❌ Companies file not found: {args.file}")
                sys.exit(1)
        else:
            print("❌ No companies specified")
            print("💡 Use --companies CIK_OR_TICKER [...] or --file FILE")
            sys.exit(1)

        if not companies:
            print("❌ No companies to process")
            print("📝 Use --companies CIK_OR_TICKER [...] or --file FILE")
            sys.exit(1)

        # Initialize and run scraper
        if progress.verbose:
            print(f"\nStarting SEC data scraper...")
            print(f"Companies to process: {len(companies)}")
            if args.fiscal_year:
                if args.fiscal_quarter:
                    print(
                        f"Target: Fiscal Year {args.fiscal_year} {args.fiscal_quarter}"
                    )
                else:
                    print(f"Target: Annual filing for Fiscal Year {args.fiscal_year}")
            else:
                if args.end_year:
                    print(f"Year range: {args.year} to {args.end_year}")
                else:
                    print(f"Start year: {args.year}")
            print(f"{'=' * 50}")
            print("ONLINE PROCESSING MODE - Downloading from SEC API")
            if args.no_dimensions:
                print("Dimensions processing DISABLED")
            else:
                print(
                    "Dimensions processing ENABLED - will capture segment, product, and geographic data"
                )
            if args.no_new_concept:
                print(
                    "NO-NEW-CONCEPT MODE ENABLED - keeping stored hierarchy untouched (mapping only; skipping new concepts)"
                )
            if args.guidance_only:
                print(
                    "GUIDANCE-ONLY MODE ENABLED - extracting & saving MD&A guidance only (skipping financial statements and company stage)"
                )
            if html_download_path:
                print(f"HTML downloading ENABLED - saving to {html_download_path}")
            elif args.no_download_html_filings:
                print("HTML downloading DISABLED (--no-download-html-filings)")
            if args.only_download_files:
                print(
                    "📁 HTML-DOWNLOAD-ONLY MODE - Will only download HTML files for existing data"
                )
                if not html_download_path:
                    print(
                        "⚠️  --only-download-files requires SEC_HTML_DOWNLOAD_PATH to be set (and not --no-download-html-filings)"
                    )
                    print("💡 Set SEC_HTML_DOWNLOAD_PATH in your .env file")
                    sys.exit(1)
            if args.upsert:
                upsert_msg = "🔄 UPSERT MODE ENABLED"
                if args.fiscal_year:
                    if args.fiscal_quarter:
                        upsert_msg += f" - Will upsert FY{args.fiscal_year} {args.fiscal_quarter} data"
                    else:
                        upsert_msg += f" - Will upsert annual FY{args.fiscal_year} data"
                else:
                    upsert_msg += f" - Will upsert all filings from {args.year} onwards"
                print(upsert_msg)
            print(f"{'=' * 50}")

        # Handle download-only mode
        if args.only_download_files:
            print("\n📁 Starting download-only mode...")
            results = download_files_only_mode(companies, args)

            # Show results
            successful = sum(1 for success in results.values() if success)
            total = len(results)

            progress.summary(
                "HTML DOWNLOAD-ONLY MODE",
                [("Companies", f"{successful}/{total} downloaded")],
                subtitle=(
                    "all HTML files downloaded successfully"
                    if successful == total
                    else f"{total - successful} companies had issues — check logs for details"
                ),
            )

            sys.exit(0)

        # Handle --profile-only mode (create/update company_profiles directly)
        if args.profile_only:
            from gotham.application.company_profile.agent import refresh_company_profile

            _prof_mode = (
                "replace" if args.replace else ("upsert" if args.upsert else "default")
            )
            _prof_db = _safe_get_report_db()
            for cik in companies:
                lbl = progress.cik_labels.get(cik) or cik
                res = refresh_company_profile(
                    cik,
                    db=_prof_db,
                    mode=_prof_mode,
                    **company_profile_kwargs(html_dir=html_download_path or None),
                )
                print(
                    f"✓ {res.get('ticker') or lbl} ({res['cik']}): "
                    f"v{res['profile_version']} — {res['changes_count']} change(s)"
                )
            return

        # Handle mixed XBRL + earnings forms (--form 8k-10k-10q, --form 20f-6k)
        if (
            form_spec["earnings_forms"]
            and form_spec["xbrl_forms"]
            and not getattr(args, "fill_restated", False)
        ):
            _run_mixed_forms_cli(
                args,
                raw_argv,
                form_spec,
                companies,
                fiscal_quarter=fiscal_quarter,
                target_statement=target_statement,
                html_download_path=html_download_path,
                progress=progress,
                run_log=run_log,
            )
            return

        app = SECDataScraperApp(
            start_year=args.year,
            end_year=args.end_year,
            enable_dimensions=not args.no_dimensions,
            target_fiscal_year=args.fiscal_year,
            target_fiscal_quarter=fiscal_quarter,
            target_statement=target_statement,
            reload=args.upsert or args.replace,
            replace=args.replace,
            latest=args.latest,
            html_download_path=html_download_path,
            enable_reconciliation=not args.no_reconciliation,
            no_new_concept=args.no_new_concept,
            enable_restatements=not getattr(args, "no_restated", False),
            guidance_only=args.guidance_only,
            target_forms=form_spec["xbrl_forms"],
            progress=progress,
        )

        if not app.setup_database():
            print("Failed to setup database")
            sys.exit(1)

        if getattr(args, "fill_restated", False):
            from gotham.application.normalization.restatements.backfill import (
                backfill_restated_values_for_company,
            )

            print(
                f"\n↻ Backfilling restated values ONLY for {len(companies)} company(ies)..."
            )
            total_restated = 0
            for cik in companies:
                ticker = (
                    progress.cik_labels.get(cik)
                    or app.sec_client.get_ticker_from_cik(cik)
                    or cik
                )
                res = backfill_restated_values_for_company(app, cik, ticker=ticker)
                if res.get("skipped"):
                    print(f"  ⏭ {ticker} ({cik}): skipped ({res.get('reason')})")
                else:
                    rc = res.get("restated_count", 0)
                    total_restated += rc
                    fys = res.get("restated_fiscal_years") or []
                    fy_note = f" [FY: {', '.join(map(str, fys))}]" if fys else ""
                    print(
                        f"  ✓ {ticker} ({cik}): scanned {res.get('filings_scanned', 0)} filing(s) "
                        f"→ {rc} restated value(s) updated{fy_note}"
                    )
            app.cleanup()
            print(
                f"\nDone — {total_restated} restated value(s) updated across {len(companies)} company(ies)."
            )
            sys.exit(0)

        if args.fix_hierarchy:
            from pymongo import MongoClient
            from gotham.application.filings.agents.fix_hierarchy.agent import (
                fix_company_statement_hierarchy,
            )

            target_db = MongoClient(app._reconciliation_db_uri)[
                app._reconciliation_db_name
            ]
            stmts = (
                [target_statement]
                if target_statement
                else ["income", "balancesheet", "cashflow"]
            )
            mode = "applying" if args.apply else "dry run, pass --apply to write"
            print(
                f"\n🔧 Fixing stored hierarchies for {len(companies)} company(ies) ({mode})..."
            )
            for cik in companies:
                ticker = (
                    progress.cik_labels.get(cik)
                    or app.sec_client.get_ticker_from_cik(cik)
                    or cik
                )
                for cadence in ("quarterly", "annual"):
                    for st in stmts:
                        res = fix_company_statement_hierarchy(
                            target_db,
                            cik,
                            ticker,
                            cadence,
                            st,
                            html_dir=html_download_path
                            or os.getenv("SEC_HTML_DOWNLOAD_PATH"),
                            apply=args.apply,
                        )
                        if res.get("skipped"):
                            continue
                        if res.get("error"):
                            print(
                                f"  ✗ {ticker} ({cadence}/{st}): nothing written — {res['error']}"
                            )
                            continue
                        verb = "updated" if res.get("applied") else "would update"
                        print(
                            f"  ✓ {ticker} ({cadence}/{st}): {res.get('updated', 0)} {verb}, "
                            f"{res.get('merged', 0)} merged"
                            + (
                                f" (backup {res['backup_id']})"
                                if res.get("applied")
                                else ""
                            )
                        )
                        for ch in res.get("changes") or []:
                            if "merge" in ch:
                                print(
                                    f"      merge {ch['merge']} → {ch['into']} "
                                    f"({ch['values_moved']} values moved, "
                                    f"{ch['values_deleted']} duplicates deleted)"
                                )
                            elif ch["before"] != ch["after"]:
                                b, a = ch["before"], ch["after"]
                                print(
                                    f"      {ch['concept']}: parent {b.get('parent_concept')} → "
                                    f"{a.get('parent_concept')}, order {b.get('order_key')} → "
                                    f"{a.get('order_key')}"
                                )
            sys.exit(0)

        # Process companies with before/after DB snapshots for run summary report
        import time as _time
        from datetime import timezone as _tz
        from gotham.application.reporting.run_report import (
            build_run_report,
            diff_stage,
            print_run_report,
            save_run_report,
            snapshot_company_state,
        )

        _xbrl_started = datetime.now(_tz.utc)
        _report_db = _safe_get_report_db()
        _snaps_before = {
            cik: snapshot_company_state(
                _report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            for cik in companies
        }
        _t0 = _time.perf_counter()
        results = app.process_multiple_companies(companies, resume=True)
        _xbrl_elapsed = _time.perf_counter() - _t0
        _xbrl_finished = datetime.now(_tz.utc)

        # Save & print exact per-company run summary report
        _stage_name = "/".join(form_spec["xbrl_forms"])
        for cik in companies:
            entry = results.get(cik) if isinstance(results, dict) else None
            lbl = (
                (entry.get("ticker") if isinstance(entry, dict) else None)
                or progress.cik_labels.get(cik)
                or cik
            )
            _ok = (
                bool(entry.get("success", False)) and not entry.get("failed", 0)
                if isinstance(entry, dict)
                else bool(entry)
            )
            # Best-effort continuous company_profiles sync (0 LLM cost on 10-Q; 1 LLM call on new 10-K/20-F)
            if _ok and _report_db is not None and not args.guidance_only:
                try:
                    from gotham.application.company_profile.agent import (
                        refresh_company_profile,
                    )

                    refresh_company_profile(
                        cik,
                        db=_report_db,
                        mode="default",
                        **company_profile_kwargs(html_dir=html_download_path or None),
                    )
                except Exception as _prof_exc:  # noqa: BLE001
                    logger.debug(
                        "Post-run company profile refresh skipped for %s: %s",
                        lbl,
                        _prof_exc,
                    )
            _snap_after = snapshot_company_state(
                _report_db,
                cik,
                fiscal_year=args.fiscal_year,
                quarter=fiscal_quarter,
                statement_type=target_statement,
            )
            _stage = diff_stage(
                _snaps_before[cik],
                _snap_after,
                stage_name=_stage_name,
                stage_forms=form_spec["xbrl_forms"],
                duration_seconds=_xbrl_elapsed,
            )
            _rep = build_run_report(
                serial_number=run_log.serial_number,
                ticker=lbl,
                cik=cik,
                forms_requested=str(args.form or ""),
                mode=_run_mode_label(args),
                log_file=str(run_log.path),
                started_at_utc=_xbrl_started,
                finished_at_utc=_xbrl_finished,
                stages=[_stage],
                target_fiscal_year=args.fiscal_year,
                target_quarter=fiscal_quarter,
                target_statement=target_statement,
                status="success" if _ok else "partial_or_failed",
            )
            save_run_report(_report_db, _rep)
            _rendered = print_run_report(_rep, console=progress.console)
            run_log.write_raw(_rendered)

        # Cleanup
        if app is not None:
            app.cleanup()

    except KeyboardInterrupt:
        try:
            progress.close_all()
        except Exception:
            pass
        print("\nProcess interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)
    finally:
        try:
            run_log.close()
        except Exception:
            pass


def create_load_statement_parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(
        prog="load-statement",
        description=(
            "Load a specific financial statement for a specific quarter into the database.\n"
            "Convenience command wrapping SEC XBRL extraction and normalisation."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  load-statement --companies AAPL --fiscal-year 2023 --quarter Q2 --statement balance_sheet\n"
            "  load-statement --company 0000320193 --fiscal-year 2024 --quarter Q1 --statement income --upsert\n"
            "  load-statement --companies AAPL MSFT --fiscal-year 2023 --quarter Q3 --statement cash_flow\n"
        ),
    )
    src = parser.add_argument_group("Company selection")
    src.add_argument(
        "--companies",
        "--company",
        "-c",
        nargs="+",
        metavar="CIK_OR_TICKER",
        required=True,
        help="One or more company CIKs or ticker symbols to process (e.g. AAPL 0001065280).",
    )
    src.add_argument(
        "--file",
        metavar="FILE",
        help="Path to a plain-text file containing one CIK or ticker per line.",
    )

    period = parser.add_argument_group("Quarter and statement selection")
    period.add_argument(
        "--fiscal-year",
        "--year",
        "-y",
        type=int,
        required=True,
        metavar="YEAR",
        help="Fiscal year (e.g. 2023).",
    )
    period.add_argument(
        "--quarter",
        "--fiscal-quarter",
        "-q",
        required=True,
        metavar="QUARTER",
        help="Fiscal quarter (Q1, Q2, Q3, Q4, or 1, 2, 3, 4).",
    )
    period.add_argument(
        "--statement",
        "--statement-type",
        "-s",
        required=True,
        metavar="STATEMENT",
        help="Statement type to load: balance_sheet, income, cash_flow.",
    )

    proc = parser.add_argument_group("Processing options")
    proc.add_argument(
        "--upsert",
        action="store_true",
        dest="upsert",
        help="Non-destructive upsert: update differing values and fill missing gaps for this statement and quarter.",
    )
    proc.add_argument(
        "--replace",
        action="store_true",
        dest="replace",
        help="Hard replace: delete all existing values for this statement and quarter first, then insert fresh.",
    )
    proc.add_argument(
        "--no-dimensions", action="store_true", help="Skip dimensional data extraction."
    )
    proc.add_argument(
        "--no-reconciliation",
        action="store_true",
        help="Disable post-processing reconciliation.",
    )
    proc.add_argument(
        "--no-download-html-filings",
        action="store_true",
        help="Skip HTML filing downloads entirely. HTML downloading is enabled by default.",
    )

    log = parser.add_argument_group("Output / logging")
    log.add_argument(
        "--verbose", action="store_true", help="Print detailed per-filing log output."
    )
    log.add_argument("--debug", action="store_true", help="Print DEBUG-level logs.")

    return parser


def load_statement_cli(argv: Optional[Sequence[str]] = None) -> int:
    """Dedicated CLI entrypoint for loading a specific statement for a specific quarter."""
    parser = create_load_statement_parser()
    args = parser.parse_args(argv)

    cli_args = [
        "--companies",
        *args.companies,
        "--form",
        "10k-10q",
        "--fiscal-year",
        str(args.fiscal_year),
        "--fiscal-quarter",
        str(args.quarter),
        "--statement",
        str(args.statement),
    ]
    if args.file:
        cli_args.extend(["--file", args.file])
    if args.upsert:
        cli_args.append("--upsert")
    if args.replace:
        cli_args.append("--replace")
    if args.no_dimensions:
        cli_args.append("--no-dimensions")
    if args.no_reconciliation:
        cli_args.append("--no-reconciliation")
    if args.no_download_html_filings:
        cli_args.append("--no-download-html-filings")
    if args.debug:
        cli_args.append("--debug")
    elif args.verbose:
        cli_args.append("--verbose")

    return main(cli_args)


if __name__ == "__main__":
    main()
