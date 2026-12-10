"""``SECDataScraperApp``: configuration and lifecycle; behaviour is in the mixins (D-145)."""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from gotham.infrastructure.config.mongodb import DatabaseConfig
from gotham.infrastructure.sec.submissions import SECAPIClient
from gotham.infrastructure.xbrl.statement_processor import (
    EnhancedFinancialStatementProcessor,
)
from gotham.infrastructure.xbrl.data_transformers import (
    CompanyDataTransformer,
    FilingDataTransformer,
    FinancialDataTransformer,
)
from gotham.interface.cli.progress_ui import (
    ProgressManager,
)
from gotham.domain.forms import (
    DEFAULT_XBRL_FORMS,
    canonicalize_statement_type,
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
from gotham.interface.cli.scraper_base import logger
from gotham.interface.cli.scraper_cashflow import CashflowMixin
from gotham.interface.cli.scraper_agents import AgentWiringMixin
from gotham.interface.cli.scraper_existing import ExistingFilingMixin
from gotham.interface.cli.scraper_fiscal import FiscalCalendarMixin
from gotham.interface.cli.scraper_company import CompanyRunMixin
from gotham.interface.cli.scraper_filing import FilingRunMixin
from gotham.interface.cli.scraper_statements import StatementMixin
from gotham.interface.cli.scraper_agent_write import AgentWriteMixin


class SECDataScraperApp(
    CashflowMixin,
    AgentWiringMixin,
    ExistingFilingMixin,
    FiscalCalendarMixin,
    CompanyRunMixin,
    FilingRunMixin,
    StatementMixin,
    AgentWriteMixin,
):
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
        enable_revisions: bool = True,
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
        self.enable_revisions = bool(enable_revisions)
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
        self._last_period_label: Optional[str] = None
        self._last_form_type: Optional[str] = None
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
        from gotham.infrastructure.storage.mongo.client import create_mongo_client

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
        _mongo_client = create_mongo_client(_mongo_uri)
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
        from gotham.infrastructure.documents.http_gateway import (
            RequestsHttpGateway,
        )

        self._norm_service = _NormService(_norm_config, http=RequestsHttpGateway())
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

    def reset_job_caches(self) -> None:
        """Start a job with nothing remembered from the last one.

        The worker keeps one app for every job. Concept ids, period dates and
        fiscal-year lookups cached in memory go stale when the data is deleted
        or changed outside the process.
        """
        reset = getattr(self._norm_service, "reset_caches", None)
        if callable(reset):
            reset()
        for name in ("_fye_cache", "_fy_convention_cache"):
            cache = getattr(self, name, None)
            if isinstance(cache, dict):
                cache.clear()

    def cleanup(self):
        """Clean up resources"""
        try:
            self.db_config.disconnect()
            logger.info("Application cleanup completed")
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")
