"""
Business logic services for financial data normalization.
"""

from typing import Dict, Set, Optional, NamedTuple, Any, List
from datetime import datetime
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import logging

from gotham.domain.periods.fiscal import ANNUAL_REPORT_FORMS, is_annual_form
from gotham.domain.statements.models import (
    ConceptKey,
    ConceptDocument,
    ValueDocument,
    Company,
    FinancialStatement,
    StatementBundle,
)
from gotham.infrastructure.storage.mongo.normalization_repos import (
    DatabaseConnection,
    FinancialStatementRepository,
    FilingRepository,
    ConceptRepository,
    ValueRepository,
    CompanyRepository,
)
from data_normalization_service.database.tracker import DatabaseTracker
from gotham.infrastructure.storage.mongo.normalization_repos import (
    is_polluted_path,
    _POLLUTED_PATH_RX,
)
from gotham.infrastructure.config.normalization import (
    AppConfig,
    restatement_llm_verify_enabled,
    sec_user_agent,
)
from gotham.domain.concepts.canonical import canonical_concept
from gotham.domain.concepts.row_identity import (
    row_key_str,
    dimension_signature as _dim_sig,
)
from gotham.infrastructure.observability.logging import get_status_logger
from gotham.domain.concepts.hierarchy import HierarchyManager
from gotham.infrastructure.observability.normalization_progress import (
    progress_wrapper,
    create_progress_bar,
)
from gotham.application.normalization.quarterly import (
    PeriodBasedFinancialCalculationService,
)
from data_normalization_service.utils.taxonomy import (
    get_taxonomy_manager,
    lookup_concept_label,
)
from gotham.application.normalization.duplicate_prevention import (
    DuplicatePreventionManager,
)
from gotham.domain.concepts.labels import clean_label, clean_labels_in_item

logger = logging.getLogger(__name__)

# Statement types materialized into normalized_concepts_* / concept_values_*.
# Core statements plus equity_changes (share buybacks, dividends, retained
# earnings).  comprehensive_income is intentionally excluded — its key metrics
# (NetIncomeLoss, ComprehensiveIncomeNetOfTax) are already captured from the
# income_statement.
_ALLOWED_STATEMENT_TYPES = {"income", "balancesheet", "cashflow"}
_ANNUAL_FORM_TYPES = ANNUAL_REPORT_FORMS
_is_annual_form_type = is_annual_form


# Structural / namespace guards used to reduce a statement hierarchy down to
# concrete financial line items (see ``_is_structural_concept``).
_NON_FIN_NS = ("dei:", "srt:", "country:", "invest:")
_ALWAYS_SKIP_CONTAINS = (
    "IncomeStatementAbstract",
    "StatementOfFinancialPositionAbstract",
    "StatementOfCashFlowsAbstract",
    "StatementOfIncomeAndComprehensiveIncomeAbstract",
    "StatementOfStockholdersEquityAbstract",
    "StatementTable",
    "StatementLineItems",
    "ComprehensiveIncomeNetOfTaxAbstract",
    "WeightedAverageNumberOfSharesOutstandingAbstract",
)


class DimensionalConceptInfo(NamedTuple):
    """Information about a dimensional concept to be created."""

    parent_concept: str
    segment_type: str
    concept: str


class FinancialNormalizationService:
    """Service for normalizing financial statement data."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.db_connection = DatabaseConnection(config.database)

        # Initialize status logger
        self.status_logger = get_status_logger(__name__)

        # Initialize repositories
        self.financial_repo = FinancialStatementRepository(self.db_connection)
        self.filing_repo = FilingRepository(self.db_connection)

        # Create separate concept repositories for annual and quarterly data
        self.annual_concept_repo = ConceptRepository(
            self.db_connection, "normalized_concepts_annual"
        )
        self.quarterly_concept_repo = ConceptRepository(
            self.db_connection, "normalized_concepts_quarterly"
        )

        # For backward compatibility, keep the general concept repo pointing to annual
        self.concept_repo = self.annual_concept_repo

        # Use separate repositories for annual and quarterly values
        self.annual_value_repo = ValueRepository(
            self.db_connection, "concept_values_annual"
        )
        self.quarterly_value_repo = ValueRepository(
            self.db_connection, "concept_values_quarterly"
        )
        self.value_repo = self.annual_value_repo

        self.company_repo = CompanyRepository(self.db_connection)

        # Initialize database tracker for intelligent processing
        self.db_tracker = DatabaseTracker(config.database, config.database)

        # Initialize hierarchy manager
        self.hierarchy_manager = HierarchyManager()

        # Initialize quarterly financial calculation service with tracker
        self.quarterly_service = PeriodBasedFinancialCalculationService(
            config, self.db_tracker
        )

        # Initialize duplicate prevention manager
        self.duplicate_manager = DuplicatePreventionManager(config)

        # Cache for concept lookups (includes both regular and dimensional concepts)
        # Key is (ConceptKey, form_type) to separate annual and quarterly concepts
        self.concept_cache: Dict[tuple, ObjectId] = {}

        # Taxonomy label fixing is not supported; taxonomy_manager is always None.
        self.taxonomy_manager = None

    def _get_concept_repo_by_form_type(self, form_type: str) -> ConceptRepository:
        """Get the appropriate concept repository based on form type."""
        if _is_annual_form_type(form_type):
            return self.annual_concept_repo
        elif form_type == "10-Q":
            return self.quarterly_concept_repo
        else:
            # Default to annual for unknown form types
            logger.warning(
                f"Unknown form type: {form_type}, defaulting to annual repository"
            )
            return self.annual_concept_repo

    def _get_value_repo_by_form_type(self, form_type: str) -> ValueRepository:
        """Get the appropriate value repository based on form type."""
        if _is_annual_form_type(form_type):
            return self.annual_value_repo
        elif form_type == "10-Q":
            return self.quarterly_value_repo
        else:
            # Default to annual for unknown form types
            logger.warning(
                f"Unknown form type: {form_type}, defaulting to annual value repository"
            )
            return self.annual_value_repo

    def normalize_data(self) -> None:
        """Main method to normalize financial data using database tracker with sync behavior (only insert new data)."""
        logger.info(
            "Starting normalization service with SYNC BEHAVIOR - only new data will be inserted, existing data preserved..."
        )

        try:
            # First, copy companies from source to target database
            self.status_logger.info(
                "🏢 Step 1: Copying companies from source to target database..."
            )
            self._copy_companies()

            # Initialize and refresh the database tracker
            self.status_logger.info(
                "🔍 Step 2: Analyzing database status (sync mode - only missing data)..."
            )
            self.db_tracker.refresh_cache()

            # Show database summary in console
            summary = self.db_tracker.get_processing_summary()
            self.status_logger.info(
                f"📋 Found {summary.total_companies} companies in source database"
            )
            self.status_logger.info(
                f"📋 {summary.processed_companies} companies already processed"
            )
            self.status_logger.info(
                f"📋 Current progress: {summary.overall_percentage:.1f}%"
            )
            self.status_logger.info(
                "🔄 SYNC MODE: Will only insert missing periods, concepts, and values"
            )

            self.db_tracker.log_summary()

            # Get companies that need processing
            companies_to_process = self.db_tracker.get_companies_to_process()

            if len(companies_to_process) == 0:
                self.status_logger.info("✅ All statements are already processed!")
                # Continue to quarterly calculations and accession number backfill
            else:
                self.status_logger.info(
                    f"📊 Step 3: Syncing {len(companies_to_process)} companies (insert missing data only)..."
                )

                # Use progress bar for company processing
                with create_progress_bar(
                    total=len(companies_to_process),
                    desc="Syncing Companies",
                    disable=False,
                ) as pbar:
                    for company_cik in companies_to_process:
                        unprocessed_statements = (
                            self.db_tracker.get_unprocessed_statements_for_company(
                                company_cik
                            )
                        )
                        if unprocessed_statements:
                            logger.debug(
                                f"Processing company {company_cik} with {len(unprocessed_statements)} unprocessed statements"
                            )
                            # Update progress bar description to show current company and statement count
                            pbar.set_description(
                                f"Processing Companies - {company_cik} ({len(unprocessed_statements)} statements)"
                            )
                            self._process_company_statements_with_tracker(
                                company_cik, unprocessed_statements
                            )
                        else:
                            logger.debug(
                                f"No unprocessed statements for company {company_cik}"
                            )
                            # Update progress bar description to show current company (no statements)
                            pbar.set_description(
                                f"Processing Companies - {company_cik} (0 statements)"
                            )
                        pbar.update(1)

            # PROCESS 2: Sync missing accession numbers to existing data
            self.status_logger.info(
                "🔄 Step 4: Updating existing records with missing accession numbers..."
            )
            total_accession_updates = 0
            processed_companies = [
                cik
                for cik in companies_to_process
                if not self.db_tracker.get_unprocessed_statements_for_company(cik)
            ]

            # Also check all existing companies in target DB for missing accession numbers
            all_target_companies = list(
                self.company_repo.target_collection.find({}, {"cik": 1})
            )
            all_company_ciks = list(
                set(
                    [company["cik"] for company in all_target_companies]
                    + companies_to_process
                )
            )

            for company_cik in all_company_ciks:
                try:
                    accession_stats = self._sync_missing_accession_numbers(company_cik)
                    total_accession_updates += accession_stats.get("updated_count", 0)
                except Exception as e:
                    logger.warning(
                        f"Error updating accession numbers for company {company_cik}: {e}"
                    )
                    continue

            if total_accession_updates > 0:
                self.status_logger.info(
                    f"✅ Updated {total_accession_updates} existing records with missing accession numbers"
                )
            else:
                self.status_logger.info(
                    "✅ All existing records already have accession numbers"
                )

            # Final summary
            self.status_logger.info("📋 Step 5: Generating final summary...")
            self.db_tracker.refresh_cache()
            summary = self.db_tracker.get_processing_summary()

            # Display final results
            self.status_logger.info("=" * 50)
            self.status_logger.info("📊 PROCESSING SUMMARY")
            self.status_logger.info("=" * 50)
            self.status_logger.info(f"Companies Total: {summary.total_companies}")
            self.status_logger.info(
                f"Companies Processed: {summary.processed_companies}"
            )
            self.status_logger.info(
                f"Overall Progress: {summary.overall_percentage:.1f}%"
            )
            self.status_logger.info("=" * 50)

            logger.info("Normalization completed successfully.")

        except Exception as e:
            logger.error(f"Error during normalization: {e}", exc_info=True)
            raise
        finally:
            self.db_tracker.close()
            self.db_connection.close()

    def normalize_data_without_quarterly(self) -> None:
        """Main method to normalize financial data without quarterly calculations using database tracker."""
        logger.info(
            "Starting normalization service with database tracker (skipping quarterly calculations)..."
        )

        try:
            # First, copy companies from source to target database
            self.status_logger.info(
                "🏢 Step 1: Copying companies from source to target database..."
            )
            self._copy_companies()

            # Initialize and refresh the database tracker
            self.status_logger.info("🔍 Step 2: Analyzing database status...")
            self.db_tracker.refresh_cache()

            # Show database summary in console
            summary = self.db_tracker.get_processing_summary()
            self.status_logger.info(
                f"📋 Found {summary.total_companies} companies in source database"
            )
            self.status_logger.info(
                f"📋 {summary.processed_companies} companies already processed"
            )
            self.status_logger.info(
                f"📋 Current progress: {summary.overall_percentage:.1f}%"
            )

            self.db_tracker.log_summary()

            # Get companies that need processing
            companies_to_process = self.db_tracker.get_companies_to_process()

            if len(companies_to_process) == 0:
                self.status_logger.info("✅ All companies are already processed!")
                return

            self.status_logger.info(
                f"📊 Step 3: Processing {len(companies_to_process)} companies..."
            )

            # Use progress bar for company processing
            with create_progress_bar(
                total=len(companies_to_process),
                desc="Processing Companies",
                disable=False,
            ) as pbar:
                for company_cik in companies_to_process:
                    unprocessed_statements = (
                        self.db_tracker.get_unprocessed_statements_for_company(
                            company_cik
                        )
                    )
                    if unprocessed_statements:
                        logger.debug(
                            f"Processing company {company_cik} with {len(unprocessed_statements)} unprocessed statements"
                        )
                        # Update progress bar description to show current company and statement count
                        pbar.set_description(
                            f"Processing Companies - {company_cik} ({len(unprocessed_statements)} statements)"
                        )
                        self._process_company_statements_with_tracker(
                            company_cik, unprocessed_statements
                        )
                    else:
                        logger.debug(
                            f"No unprocessed statements for company {company_cik}"
                        )
                        # Update progress bar description to show current company (no statements)
                        pbar.set_description(
                            f"Processing Companies - {company_cik} (0 statements)"
                        )
                    pbar.update(1)

            # Final summary
            self.status_logger.info("📋 Step 4: Generating final summary...")
            self.db_tracker.refresh_cache()
            summary = self.db_tracker.get_processing_summary()

            # Display final results
            self.status_logger.info("=" * 50)
            self.status_logger.info("📊 PROCESSING SUMMARY")
            self.status_logger.info("=" * 50)
            self.status_logger.info(f"Companies Total: {summary.total_companies}")
            self.status_logger.info(
                f"Companies Processed: {summary.processed_companies}"
            )
            self.status_logger.info(
                f"Overall Progress: {summary.overall_percentage:.1f}%"
            )
            self.status_logger.info("=" * 50)

            logger.info(
                "Normalization completed successfully (without quarterly calculations)."
            )

        except Exception as e:
            logger.error(f"Error during normalization: {e}", exc_info=True)
            raise
        finally:
            self.db_tracker.close()
            self.db_connection.close()

    def _ensure_company_in_target(self, company_cik: str) -> None:
        """
        Ensure a company document exists in the target database.
        If missing, copies it from source. Safe to call any time - will not
        overwrite or duplicate an existing record. Never raises - errors are
        only logged so the caller's normalisation flow is never interrupted.
        """
        try:
            existing = self.company_repo.find_by_cik_target(company_cik)
            if existing:
                return  # Already there - nothing to do

            # Look up the company in source and copy it
            source_company = None
            for company in self.company_repo.find_all_source():
                if company.cik == company_cik:
                    source_company = company
                    break

            if source_company:
                self.company_repo.insert_target(source_company)
                logger.info(
                    f"Inserted missing company document for CIK {company_cik} into target database"
                )
            else:
                logger.warning(
                    f"Company {company_cik} not found in source database - skipping company doc insert"
                )
        except Exception as e:
            # Log the problem but never bubble up so normalisation keeps going
            logger.error(
                f"Failed to ensure company {company_cik} in target database: {e}",
                exc_info=True,
            )

    def _copy_companies(self) -> None:
        """Copy companies from source to target database (sync mode - only copy missing companies)."""
        logger.info("Syncing companies from source to target database...")

        # Get total count first for status reporting
        total_companies = self.company_repo.source_collection.count_documents({})
        existing_count = self.company_repo.count_target()

        self.status_logger.info(
            f"📋 Found {existing_count} companies already in target database"
        )
        self.status_logger.info(
            f"📋 Checking {total_companies} companies from source database..."
        )

        # Copy companies from source to target (sync mode - only missing ones)
        copied_count = 0
        skipped_count = 0

        for company in self.company_repo.find_all_source():
            try:
                # Check if company already exists in target
                existing = self.company_repo.find_by_cik_target(company.cik)
                if not existing:
                    self.company_repo.insert_target(company)
                    copied_count += 1
                    logger.debug(
                        f"Copied missing company {company.cik}: {company.name}"
                    )
                else:
                    skipped_count += 1
                    logger.debug(
                        f"Company {company.cik} already exists in target database"
                    )

            except Exception as e:
                logger.error(f"Error copying company {company.cik}: {e}")
                continue

        if copied_count > 0:
            self.status_logger.info(
                f"📋 Copied {copied_count} missing companies to target database"
            )
        else:
            self.status_logger.info(
                f"📋 All {skipped_count} companies already exist in target database"
            )

        logger.info(
            f"Company sync complete: copied {copied_count}, skipped {skipped_count}"
        )

    def _process_financial_statement(self, statement) -> None:
        """Process a statement fetched from the source DB (legacy path).

        Resolves the filing from source DB then delegates to
        ``_process_financial_statement_with_filing``.
        """
        filing = self._get_filing(statement.filing_id)
        if not filing:
            logger.warning(f"Filing not found for id: {statement.filing_id}")
            return
        self._process_financial_statement_with_filing(statement, filing)

    # ------------------------------------------------------------------
    # In-memory API — used by the merged scraper pipeline (no source DB)
    # ------------------------------------------------------------------

    def _is_structural_concept(self, concept: str, is_abstract: bool) -> bool:
        """True when *concept* is structural/namespace noise, not a line item.

        Some filings report a zero-value fact for abstract/structural concepts
        (e.g. ``StatementOfFinancialPositionAbstract``), which makes them arrive
        with ``abstract=False`` — the name-pattern checks below catch those
        regardless of the abstract flag.
        """
        if concept.startswith(_NON_FIN_NS):
            return True  # DEI / SRT / country / invest are not financial line items
        if concept.endswith("Axis"):
            return True  # Axis concepts never carry values
        if any(p in concept for p in _ALWAYS_SKIP_CONTAINS):
            return True
        if is_abstract:
            local = concept.split(":")[-1]
            if local.endswith(("Abstract", "Domain")):
                return True
        return False

    # ------------------------------------------------------------------
    # In-memory API — pure compute (no DB) + explicit persist
    # ------------------------------------------------------------------

    def _build_bundle(
        self, statement, filing, company_doc: Optional[dict] = None
    ) -> StatementBundle:
        """PURE: build a ``StatementBundle`` from resolved model objects.

        No database reads or writes happen here.  Cross-company hierarchy
        reference resolution (path/order_key promotion) is deliberately a
        persistence concern — it happens in ``persist_statement_bundle``.
        """
        logger.debug(
            f"Building bundle for {statement.statement_type} / CIK {statement.company_cik}"
        )

        # Clean every label before it can reach the database.  Taxonomy labels
        # carry XBRL presentation tags such as "[Member]" ("Rest Of World
        # [Member]") and redundant "Segment" words; those must never be
        # persisted.  Done in place so hierarchy/source views stay consistent.
        for _item in statement.financial_data:
            clean_labels_in_item(_item)
            for _fact in _item.get("dimensional_facts") or []:
                clean_labels_in_item(_fact)

        try:
            from gotham.domain.concepts.derived import (
                enrich_statement_with_calculated_concepts,
            )

            statement.financial_data = enrich_statement_with_calculated_concepts(
                statement.financial_data, statement.statement_type
            )
        except Exception as _exc:
            logger.debug("Derived concept enrichment skipped: %s", _exc)

        # PHASE 1 (pure): dimensional concepts + their source facts
        all_dimensional_concepts, dimension_data_map = (
            self._extract_all_dimensional_concepts(statement.financial_data)
        )

        # PHASE 2 (pure): the filing's own hierarchy + concrete-concept filter
        hierarchy_data = self.hierarchy_manager.build_hierarchy_data(
            statement.financial_data
        )

        # Grouping headers: abstract rows that PARENT at least one non-abstract
        # row ("Operating expenses:", "Earnings per share:").  They carry no
        # value but must be persisted as rows, otherwise their children attach
        # to the nearest preceding line item instead (e.g. R&D under Gross
        # Profit).  They are handled SEPARATELY from the concrete concepts so
        # each row is resolved exactly once.
        def _parents_a_concrete_row(candidate: dict) -> bool:
            path = candidate.get("path")
            if not path:
                return False
            return any(
                (not other.get("abstract"))
                and (other.get("path") or "").startswith(f"{path}.")
                for other in hierarchy_data
            )

        def _is_statement_root_header(concept: str) -> bool:
            """Statement-level/table wrappers carry no grouping information.

            ``IncomeStatementAbstract`` / ``StatementTable`` / ``...LineItems``
            only restate the statement type, so they stay out; mid-statement
            groupings (``OperatingExpenses``, ``EarningsPerShareBasicAbstract``)
            are what give nested rows their real parent.
            """
            if concept.startswith(_NON_FIN_NS) or concept.endswith("Axis"):
                return True
            if any(p in concept for p in _ALWAYS_SKIP_CONTAINS):
                return True
            return concept.split(":")[-1].endswith(
                ("Table", "LineItems", "Domain", "Abstract")
            )

        abstract_concepts = [
            item
            for item in hierarchy_data
            if item.get("abstract")
            and _parents_a_concrete_row(item)
            and not _is_statement_root_header(item.get("concept", ""))
        ]
        header_names = {item.get("concept") for item in abstract_concepts}

        concrete_concepts = [
            item
            for item in hierarchy_data
            if item.get("concept") not in header_names
            and not self._is_structural_concept(
                item.get("concept", ""), item.get("abstract", False)
            )
        ]

        # Re-root: if all concrete concepts were nested under a dropped statement root header
        # (e.g. "001.001", "001.002", "001.004.001"), re-root them by stripping the
        # "001." prefix so Revenue starts at "001", Cost at "002", etc., matching
        # production reference companies (TSLA, GOOGL, MSFT, META) with zero orphans.
        concrete_paths = [
            item.get("path") for item in concrete_concepts if item.get("path")
        ]
        if (
            concrete_paths
            and not any(p == "001" for p in concrete_paths)
            and all(p.startswith("001.") for p in concrete_paths)
        ):
            for item in concrete_concepts:
                if item.get("path", "").startswith("001."):
                    item["path"] = item["path"][4:]
                    item["level"] = max(0, len(item["path"].split(".")) - 1)
                    item["hierarchy_level"] = item["level"]

        logger.info(
            f"Bundle: kept {len(concrete_concepts)} concrete concept(s) and "
            f"{len(abstract_concepts)} grouping header(s), "
            f"skipped {len(hierarchy_data) - len(concrete_concepts) - len(abstract_concepts)} "
            f"abstract/structural"
        )

        dimensional_concepts = []
        for dim_info in all_dimensional_concepts:
            dim_data = dimension_data_map.get(dim_info, {})
            label = None
            dim_details = dim_data.get("dimension_details", {})
            for _ax, _det in dim_details.items():
                if (
                    isinstance(_det, dict)
                    and _det.get("member_qname") == dim_info.concept
                ):
                    label = _det.get("member_label") or _det.get("member_local_name")
                    break
            if not label:
                label = (
                    dim_data.get("fact_label")
                    or dim_data.get("label")
                    or dim_info.concept.split(":")[-1]
                )
            dimensional_concepts.append(
                {
                    "parent_concept": dim_info.parent_concept,
                    "container_concept": dim_data.get("_container_concept"),
                    "segment_type": dim_info.segment_type,
                    "concept": dim_info.concept,
                    "label": clean_label(label),
                    "dimension_data": dim_data,
                }
            )

        # Informational flattened value view.  Persistence re-reads the items
        # (which carry fact_id/decimals/dimensional_facts) for the actual write.
        values = []
        for item in concrete_concepts:
            for period_key, value in self._extract_time_period_values(item).items():
                if value is None:
                    continue
                values.append(
                    {
                        "concept": item.get("concept"),
                        "period_key": period_key,
                        "value": value,
                        "fact_id": item.get("fact_id"),
                        "decimals": item.get("decimals"),
                        "unit": item.get("unit"),
                    }
                )

        comparative_periods: list[dict] = []
        try:
            from gotham.application.normalization.comparative import (
                extract_comparative_period_slices,
            )

            comparative_periods = extract_comparative_period_slices(
                concrete_concepts,
                statement_type=statement.statement_type,
                form_type=filing.form_type,
                primary_reporting_period=statement.reporting_period
                if isinstance(statement.reporting_period, dict)
                else {},
                company_doc=company_doc,
            )
        except Exception as _comp_exc:
            logger.debug("Comparative slice extraction skipped: %s", _comp_exc)

        return StatementBundle(
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=filing.filing_date,
            reporting_period=statement.reporting_period,
            created_at=statement.created_at,
            statement_id=statement.id,
            filing_id=filing.id,
            concepts=concrete_concepts,
            abstract_concepts=abstract_concepts,
            dimensional_concepts=dimensional_concepts,
            values=values,
            dimensional_values=[],
            hierarchy=hierarchy_data,
            source_items=list(statement.financial_data),
            company_doc=dict(company_doc or {}),
            comparative_periods=comparative_periods,
        )

    def normalize_statement_to_bundle(
        self,
        statement_doc: dict,
        filing_doc: dict,
        company_doc: dict,
    ) -> Optional[StatementBundle]:
        """PURE: normalize a single statement into an in-memory bundle.

        Primary entry point for the merged scraper pipeline.  Performs NO
        database reads or writes — the bundle is plain data.  The caller
        decides whether/when to persist it via ``persist_statement_bundle``
        (in the agent pipeline, validation and repair run in between).

        Args:
            statement_doc: Raw statement dict as produced by the scraper.  Must
                contain ``cik``, ``statement_type`` and ``data`` (list of
                line-item dicts); ``reporting_period`` (dict) is optional.
            filing_doc: Filing metadata dict.  Must contain ``form_type`` and
                optionally ``accession_number``.
            company_doc: Company master dict (same shape as the ``companies``
                collection).  Written to the target DB on persist if missing.
        """
        from datetime import datetime as _datetime
        from gotham.domain.statements.models import (
            FinancialStatement as _FS,
            Filing as _Filing,
        )

        filing = _Filing(
            id=filing_doc.get("_id", ObjectId()),
            form_type=filing_doc.get("form_type", filing_doc.get("form", "UNKNOWN")),
            accession_number=filing_doc.get(
                "accession_number", filing_doc.get("accessionNumber")
            ),
            filing_date=filing_doc.get("filing_date", filing_doc.get("filingDate")),
        )

        statement = _FS(
            id=statement_doc.get("_id", ObjectId()),
            company_cik=statement_doc["cik"],
            filing_id=filing.id,
            statement_type=statement_doc["statement_type"],
            reporting_period=statement_doc.get("reporting_period", {}),
            created_at=statement_doc.get("created_at", _datetime.utcnow()),
            financial_data=statement_doc.get(
                "data", statement_doc.get("financial_data", [])
            ),
        )

        return self._build_bundle(statement, filing, company_doc)

    def persist_statement_bundle(
        self,
        bundle: Optional[StatementBundle],
        *,
        enforce_allowed_types: bool = True,
        replace_existing: bool = False,
        allow_new_concepts: bool = True,
        enable_restatements: bool = True,
        only_if_restated: bool = False,
        source_html: Optional[str] = None,
        verifier: Any = None,
    ) -> bool:
        """WRITES: persist an approved bundle to the target database.

        The only in-memory entry point that mutates the database.  Mirrors the
        historical write order exactly: ensure company -> resolve concept paths
        -> create/reuse concepts -> create/reuse dimensional concepts -> write
        values.

        Args:
            bundle: The bundle to persist (``None`` is a no-op).
            enforce_allowed_types: When True (merged pipeline) statements
                outside ``_ALLOWED_STATEMENT_TYPES`` are skipped.  The legacy
                source-DB path passes False to preserve its historical
                behaviour of processing every statement type.
            replace_existing: True for a ``--reload``: an existing row for the
                same period is overwritten instead of skipped, so the reload
                actually replaces the period's values.

        Returns:
            True when the bundle was written, False when it was skipped.
        """
        if bundle is None:
            return False

        if (
            enforce_allowed_types
            and bundle.statement_type not in _ALLOWED_STATEMENT_TYPES
        ):
            if not only_if_restated:
                self._ensure_company_in_target_from_dict(bundle.company_doc)
            logger.debug(
                f"Skipping statement_type='{bundle.statement_type}' (not in allowed set)"
            )
            return False

        from gotham.infrastructure.verification.sec_html_gate import (
            SecHtmlSignVerifier,
            verify_statement_bundle,
        )

        active_verifier = verifier or SecHtmlSignVerifier(
            source_html,
            cik=bundle.company_cik,
            accession_number=bundle.accession_number,
        )
        self._active_verifier = active_verifier
        result = verify_statement_bundle(bundle, active_verifier)
        if result["withheld"]:
            logger.warning(
                "persist: withholding unverified SEC values: %s",
                result["withheld"][:10],
            )
        if not result["verified"]:
            raise ValueError("No value has a verified SEC HTML cell")

        # Recorded (never raised) per-item write defects for THIS call so the
        # caller can surface them without the statement being lost.
        self.last_write_failures: list[dict] = []
        self.last_restatements: list[dict] = []

        if only_if_restated:
            allow_new_concepts = False

        # Companies are ensured before the statement-type filter (historical
        # behaviour).  A bundle with an empty company_doc is a safe no-op.
        if not only_if_restated:
            self._ensure_company_in_target_from_dict(bundle.company_doc)

        from gotham.domain.statements.models import (
            FinancialStatement as _FS,
            Filing as _Filing,
        )

        filing = _Filing(
            id=bundle.filing_id,
            form_type=bundle.form_type,
            accession_number=bundle.accession_number,
            filing_date=getattr(bundle, "filing_date", None),
        )
        statement = _FS(
            id=bundle.statement_id,
            company_cik=bundle.company_cik,
            filing_id=bundle.filing_id,
            statement_type=bundle.statement_type,
            reporting_period=bundle.reporting_period,
            created_at=bundle.created_at,
            financial_data=bundle.source_items,
        )

        logger.debug(
            f"Persisting bundle: {statement.statement_type} for CIK {statement.company_cik}"
        )

        concept_repo = self._get_concept_repo_by_form_type(filing.form_type)
        concept_mapping: dict = {}

        # P5 hierarchy resolution normally runs before this method. Resolved
        # bundles keep their approved company-specific path/order_key. The
        # fallback below preserves the P1/legacy behavior for direct callers
        # that bypass the graph.
        def _promote(item: dict, index: int) -> dict:
            """Resolve an item's hierarchy placement.

            The hierarchy agent owns placement.  A resolved item keeps the
            agent's path/order_key/level.  An UNRESOLVED item is left unplaced
            (path/order_key stay as-is, i.e. None) — the agent's structural
            critic reports unplaced rows so they are fixed before finalize.
            We never invent a path or copy a reference from another company
            here: that silently corrupted the tree (wrong parents, duplicate
            slots, broken parent references).
            """
            promoted_item = item.copy()
            if item.get("_hierarchy_resolved"):
                promoted_item["level"] = item.get(
                    "hierarchy_level", item.get("level", 0)
                )
            return promoted_item

        # Do NOT insert abstract wrapper concepts into the database (matching production reference
        # companies TSLA, GOOGL, META, MSFT which have 0 abstract concepts in the DB).
        # Exception: ``custom:`` prefixed grouping headers (e.g. custom:ProductSegmentation)
        # are deliberately abstract rows inserted by the hierarchy agent to group multi-
        # dimensional segment breakdowns.  They must be stored with abstract=True so the
        # agent and UI can distinguish them from financial line items.
        all_concepts_to_persist = [
            item
            for item in (list(bundle.concepts) + list(bundle.abstract_concepts or []))
            if not item.get("concept", "").split(":")[-1].endswith("Abstract")
        ]
        promoted_concepts = [
            _promote(item, i) for i, item in enumerate(all_concepts_to_persist)
        ]
        promoted_ids: list = []
        for item in promoted_concepts:
            # Preserve abstract=True for custom: grouping headers; force False for everything else.
            if not item.get("concept", "").startswith("custom:"):
                item["abstract"] = False
            try:
                concept_id = self._get_or_create_concept(
                    statement.company_cik,
                    statement.statement_type,
                    item,
                    filing.form_type,
                    allow_create=allow_new_concepts,
                )
            except Exception as exc:  # noqa: BLE001 — one bad row must not lose the statement
                logger.error(
                    "persist: could not place concept %r (%s); skipping its values",
                    item.get("concept"),
                    exc,
                    exc_info=True,
                )
                self.last_write_failures.append(
                    {
                        "concept": item.get("concept"),
                        "stage": "concept",
                        "error": str(exc),
                    }
                )
                concept_id = None
            promoted_ids.append(concept_id)
            if concept_id:
                concept_mapping[item["concept"]] = concept_id

        # Parent linkage can only be resolved after every row exists (a parent
        # may be created after its child).  Without this a moved/duplicated
        # parent silently orphans its subtree, because the tree would then be
        # reconstructable only by string-prefix on ``path``.
        path_by_concept = {
            item["concept"]: item.get("path")
            for item in promoted_concepts
            if item.get("concept") and item.get("path")
        }
        if allow_new_concepts:
            for item, concept_id in zip(promoted_concepts, promoted_ids):
                parent = item.get("parent_concept")
                if not concept_id or not parent:
                    continue
                parent_id = concept_mapping.get(parent)
                if parent_id is None:
                    continue
                try:
                    concept_repo.collection.update_one(
                        {"_id": concept_id},
                        {
                            "$set": {
                                "parent_concept": parent,
                                "parent_concept_id": parent_id,
                                "parent_path": path_by_concept.get(parent),
                            }
                        },
                    )
                except Exception as exc:  # noqa: BLE001 — dangling link is reported, not fatal
                    logger.warning(
                        "persist: could not link parent for %r -> %r: %s",
                        item.get("concept"),
                        parent,
                        exc,
                    )
                    self.last_write_failures.append(
                        {
                            "concept": item.get("concept"),
                            "stage": "parent_link",
                            "error": str(exc),
                        }
                    )

        logger.info(
            f"Promotion: promoted {len(promoted_concepts)} concept(s) (abstract wrappers skipped)"
        )

        # PHASE 3: Dimensional concepts
        dimensional_concept_mapping: dict = {}
        for dim in bundle.dimensional_concepts:
            parent_concept_name = dim["parent_concept"]
            parent_concept_id = concept_mapping.get(parent_concept_name)
            if not parent_concept_id and dim.get("container_concept"):
                parent_concept_id = concept_mapping.get(dim["container_concept"])
                parent_concept_name = dim["container_concept"]
            if parent_concept_id:
                try:
                    dim_concept_id = self._get_or_create_dimensional_concept(
                        concept_id=parent_concept_id,
                        company_cik=statement.company_cik,
                        statement_type=statement.statement_type,
                        dimension_data=dim["dimension_data"],
                        form_type=filing.form_type,
                        assigned_path=dim.get("path"),
                        assigned_order_key=dim.get("order_key"),
                        parent_header=dim.get(
                            "parent_header"
                        ),  # NEW: grouping header awareness
                        alias_target=dim.get("_concept_target"),
                        allow_create=allow_new_concepts,
                    )
                    if dim_concept_id:
                        dimensional_concept_mapping[
                            (dim["parent_concept"], dim["concept"])
                        ] = dim_concept_id
                        if dim.get("container_concept"):
                            dimensional_concept_mapping[
                                (dim["container_concept"], dim["concept"])
                            ] = dim_concept_id
                except Exception as e:
                    logger.warning(
                        f"Error creating dimensional concept {dim['concept']}: {e}"
                    )

        # PHASE 4: Values
        for item in promoted_concepts:
            if item.get("abstract", False):
                continue
            concept_id = concept_mapping.get(item["concept"])
            if not concept_id:
                if allow_new_concepts:
                    logger.warning(f"Concept ID not found for: {item['concept']}")
                continue
            time_period_values = self._extract_time_period_values(item)
            for _, value in time_period_values.items():
                if value is not None:
                    try:
                        self._create_value_record(
                            concept_id=concept_id,
                            statement=statement,
                            filing=filing,
                            item=item,
                            value=value,
                            is_calculated=bool(item.get("calculated", False)),
                            replace_existing=replace_existing,
                            only_if_restated=only_if_restated,
                        )
                    except Exception as exc:  # noqa: BLE001 — skip the value, keep the row
                        logger.error(
                            "persist: value write failed for %r: %s",
                            item.get("concept"),
                            exc,
                            exc_info=True,
                        )
                        self.last_write_failures.append(
                            {
                                "concept": item.get("concept"),
                                "stage": "value",
                                "error": str(exc),
                            }
                        )
            if "dimensional_facts" in item:
                try:
                    self._process_dimensional_data_enhanced(
                        concept_id=concept_id,
                        statement=statement,
                        filing=filing,
                        item=item,
                        dimensional_concept_mapping=dimensional_concept_mapping,
                        replace_existing=replace_existing,
                        allow_new_concepts=allow_new_concepts,
                        concept_mapping=concept_mapping,
                        only_if_restated=only_if_restated,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "persist: dimensional value write failed for %r: %s",
                        item.get("concept"),
                        exc,
                        exc_info=True,
                    )
                    self.last_write_failures.append(
                        {
                            "concept": item.get("concept"),
                            "stage": "dimensional",
                            "error": str(exc),
                        }
                    )

        if self.last_write_failures:
            logger.error(
                "persist: %s %s wrote with %d non-fatal item defect(s): %s",
                statement.company_cik,
                statement.statement_type,
                len(self.last_write_failures),
                [f["concept"] for f in self.last_write_failures][:10],
            )

        # PHASE 5: Comparative prior-period restatements (enabled by default)
        if enable_restatements and getattr(bundle, "comparative_periods", None):
            try:
                self._persist_comparative_period_slices(
                    bundle=bundle,
                    filing=filing,
                    statement=statement,
                    concept_mapping=concept_mapping,
                    dimensional_concept_mapping=dimensional_concept_mapping,
                    allow_new_concepts=allow_new_concepts,
                    only_if_restated=only_if_restated,
                )
            except Exception as exc:  # noqa: BLE001 — comparative defect never fails primary statement
                logger.warning(
                    "persist: comparative restatement pass failed for %s %s: %s",
                    statement.company_cik,
                    statement.statement_type,
                    exc,
                    exc_info=True,
                )

        # Align dates and accession numbers across the fiscal period so older/divergent rows in the DB
        # (e.g. from 8-K or 6-K earnings releases with off-by-one dates or separate accession numbers)
        # do not produce split columns and use a unified canonical accession number.
        rp = statement.reporting_period or {}
        fy = rp.get("fiscal_year")
        pd = rp.get("period_date")
        ed = rp.get("end_date")
        q = rp.get("quarter") if not _is_annual_form_type(filing.form_type) else None
        if not only_if_restated and fy and pd:
            self._align_period_dates_for_fiscal_period(
                company_cik=statement.company_cik,
                fiscal_year=fy,
                quarter=q,
                canonical_period_date=pd,
                canonical_end_date=ed,
                form_type=filing.form_type,
                canonical_accession_number=filing.accession_number,
            )

        self._active_verifier = None
        return True

    def _persist_comparative_period_slices(
        self,
        *,
        bundle: StatementBundle,
        filing: Any,
        statement: Any,
        concept_mapping: Dict[str, ObjectId],
        dimensional_concept_mapping: Dict[tuple, ObjectId],
        allow_new_concepts: bool = True,
        only_if_restated: bool = False,
    ) -> None:
        """Persist comparative prior-period facts against stored periods to capture restatements."""
        from gotham.domain.statements.models import FinancialStatement as _FS

        same_cadence_annual = _is_annual_form_type(filing.form_type)

        for sl in getattr(bundle, "comparative_periods", None) or []:
            target_ft = sl.get("target_form_type") or filing.form_type
            p_kind = sl.get("period_kind") or ""
            comp_rp = dict(sl.get("reporting_period") or {})
            comp_fy = comp_rp.get("fiscal_year")
            comp_q = comp_rp.get("quarter")
            if not comp_fy:
                continue

            target_is_annual = _is_annual_form_type(target_ft)
            value_repo = self._get_value_repo_by_form_type(target_ft)
            concept_repo = self._get_concept_repo_by_form_type(target_ft)

            # Only apply comparative updates to historical periods that have already been loaded
            # in the database (prevents single-period --fiscal-year runs from creating unloaded years).
            period_probe: Dict[str, Any] = {
                "cik": statement.company_cik,
                "statement_type": statement.statement_type,
                "reporting_period.fiscal_year": comp_fy,
            }
            if not target_is_annual and comp_q is not None:
                period_probe["reporting_period.quarter"] = comp_q
            if value_repo.collection.find_one(period_probe, {"_id": 1}) is None:
                continue

            comp_stmt = _FS(
                id=statement.id,
                company_cik=statement.company_cik,
                filing_id=filing.id,
                statement_type=statement.statement_type,
                reporting_period=comp_rp,
                created_at=statement.created_at,
                financial_data=[],
            )

            def _resolve_target_cid(
                c_name: str, lbl: Optional[str] = None
            ) -> Optional[ObjectId]:
                if (
                    target_is_annual == same_cadence_annual
                    and c_name in concept_mapping
                ):
                    return concept_mapping[c_name]
                existing = concept_repo.find_existing(
                    statement.company_cik,
                    statement.statement_type,
                    c_name,
                    dimension_concept=False,
                    label=lbl,
                )
                return existing["_id"] if existing else None

            if (
                p_kind in ("ytd_6m", "ytd_9m")
                and statement.statement_type == "cashflow"
                and comp_q in (2, 3)
            ):
                prior_qs = [1] if comp_q == 2 else [1, 2]
                for c_item in sl.get("concepts") or []:
                    cid = _resolve_target_cid(c_item["concept"], c_item.get("label"))
                    if not cid:
                        continue
                    prior_docs = list(
                        value_repo.collection.find(
                            {
                                "cik": statement.company_cik,
                                "concept_id": cid,
                                "reporting_period.fiscal_year": comp_fy,
                                "reporting_period.quarter": {"$in": prior_qs},
                                "dimension_value": {"$ne": True},
                            }
                        )
                    )
                    by_q = {
                        (d.get("reporting_period") or {}).get("quarter"): float(
                            d["value"]
                        )
                        for d in prior_docs
                        if isinstance(d.get("value"), (int, float))
                    }
                    if not all(pq in by_q for pq in prior_qs):
                        continue
                    standalone_val = round(
                        float(c_item["value"]) - sum(by_q[pq] for pq in prior_qs), 6
                    )
                    self._create_value_record(
                        concept_id=cid,
                        statement=comp_stmt,
                        filing=filing,
                        item=c_item,
                        value=standalone_val,
                        is_calculated=True,
                        is_comparative=True,
                        only_if_restated=only_if_restated,
                        target_form_override=target_ft,
                    )
                continue

            if p_kind not in ("annual", "quarterly"):
                continue

            for c_item in sl.get("concepts") or []:
                cid = _resolve_target_cid(c_item["concept"], c_item.get("label"))
                if not cid:
                    continue
                self._create_value_record(
                    concept_id=cid,
                    statement=comp_stmt,
                    filing=filing,
                    item=c_item,
                    value=float(c_item["value"]),
                    is_calculated=bool(c_item.get("calculated", False)),
                    is_comparative=True,
                    only_if_restated=True,
                    target_form_override=target_ft,
                )

            for df_entry in sl.get("dimensional_facts") or []:
                p_concept = df_entry.get("parent_concept")
                dim_data = df_entry.get("dimension_data") or {}
                if not p_concept or dim_data.get("value") is None:
                    continue
                seg_type, dim_concept = self._determine_segment_info(dim_data)
                if seg_type == "unknown" and dim_concept == "unknown":
                    continue
                dim_cid = None
                if target_is_annual == same_cadence_annual:
                    dim_cid = dimensional_concept_mapping.get((p_concept, dim_concept))
                if not dim_cid:
                    p_cid = _resolve_target_cid(p_concept)
                    if p_cid:
                        dim_cid = self._get_or_create_dimensional_concept(
                            concept_id=p_cid,
                            company_cik=statement.company_cik,
                            statement_type=statement.statement_type,
                            dimension_data=dim_data,
                            form_type=target_ft,
                            allow_create=False,
                        )
                if not dim_cid:
                    continue
                self._create_dimensional_value_record(
                    dimensional_concept_id=dim_cid,
                    statement=comp_stmt,
                    filing=filing,
                    dimension_data=dim_data,
                    is_comparative=True,
                    only_if_restated=True,
                    target_form_override=target_ft,
                )

    def _align_period_dates_for_fiscal_period(
        self,
        company_cik: str,
        fiscal_year: int,
        quarter: Optional[int],
        canonical_period_date: str,
        canonical_end_date: Any,
        form_type: str = "10-Q",
        canonical_accession_number: Optional[str] = None,
    ) -> None:
        """Align all existing records for this fiscal period to the canonical filing period date and accession number.

        When a filing is processed, its period_date, end_date, and accession_number are canonical. Any pre-existing
        records for the same company and fiscal period (e.g. from 8-K or 6-K earnings releases with slightly
        different dates or accession numbers) must be aligned to the canonical period date, end date, and accession
        number so that duplicate/split period columns do not appear and a single unified accession number is used
        for the complete column.
        """
        value_repo = self._get_value_repo_by_form_type(form_type)
        query: Dict[str, Any] = {
            "cik": company_cik,
            "reporting_period.fiscal_year": fiscal_year,
            "is_restated": {"$ne": True},
        }
        if quarter is not None:
            query["reporting_period.quarter"] = quarter

        or_conditions: list[Dict[str, Any]] = [
            {"reporting_period.period_date": {"$ne": canonical_period_date}},
            {"dimensional_concept_id": {"$exists": True}},
        ]
        if canonical_end_date:
            or_conditions.append(
                {"reporting_period.end_date": {"$ne": canonical_end_date}}
            )
        if canonical_accession_number:
            or_conditions.append(
                {"accession_number": {"$ne": canonical_accession_number}}
            )
            or_conditions.append(
                {
                    "reporting_period.accession_number": {
                        "$exists": True,
                        "$ne": canonical_accession_number,
                    }
                }
            )

        query["$or"] = or_conditions

        update_set: Dict[str, Any] = {
            "reporting_period.period_date": canonical_period_date,
        }
        if canonical_end_date:
            update_set["reporting_period.end_date"] = canonical_end_date
        if canonical_accession_number:
            update_set["accession_number"] = canonical_accession_number

        try:
            res = value_repo.collection.update_many(
                query,
                {
                    "$set": update_set,
                    "$unset": {
                        "reporting_period.start_date": "",
                        "dimensional_concept_id": "",
                    },
                },
            )
            if res.modified_count > 0:
                logger.info(
                    "Aligned %d existing record(s) for %s FY%s Q%s to canonical period date %s, accession %s",
                    res.modified_count,
                    company_cik,
                    fiscal_year,
                    quarter,
                    canonical_period_date,
                    canonical_accession_number,
                )
        except Exception as exc:
            logger.warning(
                "Failed to align period dates/accession for %s FY%s Q%s: %s",
                company_cik,
                fiscal_year,
                quarter,
                exc,
            )

    def normalize_statement_in_memory(
        self,
        statement_doc: dict,
        filing_doc: dict,
        company_doc: dict,
    ) -> None:
        """Backward-compatible wrapper: compute a bundle, then persist it.

        Equivalent to ``normalize_statement_to_bundle`` followed by
        ``persist_statement_bundle``.  Kept so existing callers/tests keep
        working; new code should call the two methods explicitly so a
        validation/repair agent can sit between compute and persist.
        """
        bundle = self.normalize_statement_to_bundle(
            statement_doc, filing_doc, company_doc
        )
        self.persist_statement_bundle(bundle)

    def _process_financial_statement_with_filing(self, statement, filing) -> None:
        """Legacy source-DB path: build a bundle from model objects, then persist.

        Preserves the historical behaviour of processing every statement type
        (no allowed-type filter) and not touching the company doc here (the
        caller ensures the company before processing).
        """
        bundle = self._build_bundle(statement, filing, None)
        self.persist_statement_bundle(bundle, enforce_allowed_types=False)

    def apply_hierarchy_updates(self, updates: list[dict]) -> None:
        """Apply agent-approved repairs to existing concept hierarchy metadata.

        The hierarchy agent owns these fields (path/order_key/parent/level) via
        its tool calls; this is a dumb writer that persists exactly what the
        agent finalized.
        """
        for update in updates or []:
            concept_id = update.get("_id")
            if not concept_id:
                continue
            repo = self._get_concept_repo_by_form_type(
                "10-Q" if update.get("form_type") == "10-Q" else "10-K"
            )
            fields = {
                key: update[key]
                for key in (
                    "path",
                    "order_key",
                    "hide",
                    "abstract",
                    "hierarchy_level",
                    "level",
                    "parent_concept",
                )
                if update.get(key) is not None
            }
            if fields:
                # User rule: don't hide any concept, instead put in path 555
                if fields.get("path") == "555":
                    fields["hide"] = False
                fields["hierarchy_repaired_at"] = datetime.utcnow()
                fields["hierarchy_repair_reason"] = update.get("reason", "agent_repath")
                res = repo.collection.update_one({"_id": concept_id}, {"$set": fields})
                if res.matched_count == 0:
                    other_repo = (
                        self.annual_concept_repo
                        if repo == self.quarterly_concept_repo
                        else self.quarterly_concept_repo
                    )
                    other_repo.collection.update_one(
                        {"_id": concept_id}, {"$set": fields}
                    )

    def update_hierarchy_seed_metadata(self, cik: str, hierarchy_plan: dict) -> None:
        """Persist P5 hierarchy seed metadata after financial data writes."""
        if not cik or not hierarchy_plan:
            return
        seeded_types = hierarchy_plan.get("seeded_statement_types") or []
        now = datetime.utcnow()
        update = {
            "hierarchy_seed_version": 1,
            "hierarchy_last_updated_at": now,
        }
        if seeded_types:
            update["hierarchy_seeded_at"] = now
            self.company_repo.target_collection.update_one(
                {"cik": str(cik)},
                {
                    "$set": update,
                    "$addToSet": {
                        "hierarchy_seeded_statement_types": {"$each": seeded_types}
                    },
                },
                upsert=False,
            )
        else:
            self.company_repo.target_collection.update_one(
                {"cik": str(cik)},
                {"$set": update},
                upsert=False,
            )

    def _ensure_company_in_target_from_dict(self, company_doc: dict) -> None:
        """Write company to target DB from an in-memory dict (no source DB read)."""
        cik = company_doc.get("cik")
        if not cik:
            return
        try:
            existing = self.company_repo.find_by_cik_target(cik)
            if existing:
                return
            from gotham.domain.statements.models import Company as _Company

            company = _Company.from_dict(company_doc)
            self.company_repo.insert_target(company)
            logger.info(f"Inserted company {cik} into target DB")
        except Exception as e:
            logger.error(f"Failed to insert company {cik}: {e}", exc_info=True)

    def _get_filing(self, filing_id: ObjectId):
        """Get filing by ID from source DB (legacy path — not used in merged pipeline)."""
        filing = self.filing_repo.find_by_id(filing_id)
        if not filing:
            logger.warning(f"Filing not found for id: {filing_id}")
        return filing

    def _get_or_create_concept(
        self,
        cik: str,
        statement_type: str,
        item: dict,
        form_type: str = "10-K",
        allow_create: bool = True,
    ) -> Optional[ObjectId]:
        """
        Get existing concept or create new one using the appropriate repository based on form type.
        Always prioritizes existing concepts to avoid duplicates and maintain consistency.

        SYNC BEHAVIOR FOR REPROCESSING:
        - If concept exists in database: REUSE IT (preserve existing concept with all its properties)
        - If concept doesn't exist: CREATE IT

        This ensures that when all values are deleted but concepts remain for any statement,
        we keep those concepts as-is and only add new values to them during reprocessing.
        """
        if item.get("concept", "").split(":")[-1].endswith("Abstract"):
            return None
        # Preserve abstract=True for custom: grouping headers; force False for all others.
        if not item.get("concept", "").startswith("custom:"):
            item["abstract"] = False

        # ``custom:`` grouping headers are identified by (name, parent): the same
        # header exists under several line items, so name-only matching would
        # collapse them into a single row and orphan every other parent.
        parent_scope = (
            item.get("parent_concept")
            if item.get("concept", "").startswith("custom:")
            else None
        )

        concept_key = ConceptKey(cik, statement_type, item["concept"])

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Agent-decided concept equivalence: when the concept-resolution agent
        # (or a stored alias decision) judged this incoming concept name to be
        # the SAME economic line item as an already-stored concept under a
        # different tag, we must NOT create a duplicate row — the values attach
        # to the existing concept instead.
        alias_target = self._resolve_concept_alias(
            cik, statement_type, item, form_type, concept_repo
        )
        if alias_target:
            logger.info(
                f"Concept '{item['concept']}' resolved by alias to '{alias_target}' "
                f"for {cik} {statement_type} — reusing existing concept (no duplicate)"
            )
            existing = concept_repo.find_existing(
                cik,
                statement_type,
                alias_target,
                dimension_concept=item.get("dimension", False),
            )
            if existing:
                concept_id = existing["_id"]
                logger.debug(
                    f"Alias reuse: {item['concept']} -> {alias_target} "
                    f"(ID: {concept_id}), skipping separate creation"
                )
                self.concept_cache[(concept_key, form_type, parent_scope)] = concept_id
                return concept_id
            # Target concept is gone (deleted/migrated): fall through unless
            # new-concept creation is disabled.
            if not allow_create:
                logger.debug(
                    f"no-new-concept: alias target '{alias_target}' not found for "
                    f"{cik} {statement_type}; skipping '{item['concept']}'"
                )
                return None
            logger.warning(
                f"Alias target '{alias_target}' not found for {cik} {statement_type} "
                f"— creating '{item['concept']}' as its own concept"
            )

        # Check cache first (make cache form-type specific; headers also scoped by parent)
        cache_key = (concept_key, form_type, parent_scope)
        if cache_key in self.concept_cache:
            logger.debug(f"Found concept in cache: {item['concept']}")
            return self.concept_cache[cache_key]

        # Always check database first for existing concept
        # Pass dimension_concept parameter to ensure correct matching
        existing = concept_repo.find_existing(
            cik,
            statement_type,
            item["concept"],
            dimension_concept=item.get("dimension", False),
            parent_concept=parent_scope,
            label=item.get("label"),
        )
        adopted_legacy_header = False
        if existing is None and parent_scope is not None:
            # Older custom grouping headers were persisted without
            # ``parent_concept``. A new filing now supplies the parent, so the
            # correctly parent-scoped lookup above misses that legacy row and
            # would insert the same header a second time. Adopt only an
            # unparented legacy row, preferring an unambiguous path match when
            # multiple legacy rows already exist.
            legacy_query = {
                "cik": cik,
                "statement_type": statement_type,
                "concept": item["concept"],
                "dimension_concept": item.get("dimension", False),
                "$or": [
                    {"parent_concept": {"$exists": False}},
                    {"parent_concept": None},
                    {"parent_concept": ""},
                ],
            }
            legacy_rows = list(concept_repo.collection.find(legacy_query))
            if len(legacy_rows) == 1:
                existing = legacy_rows[0]
            elif len(legacy_rows) > 1:
                same_path = [
                    row
                    for row in legacy_rows
                    if item.get("path") and row.get("path") == item.get("path")
                ]
                if len(same_path) == 1:
                    existing = same_path[0]
                else:
                    raise ValueError(
                        f"Ambiguous legacy custom concept {item['concept']!r}: "
                        f"{len(legacy_rows)} unparented rows exist for {cik} "
                        f"{statement_type}; refusing to insert another duplicate"
                    )
            adopted_legacy_header = existing is not None

        if existing:
            concept_id = existing["_id"]
            incoming_concept = item.get("concept")
            if not allow_create:
                # Freeze stored hierarchy completely when --no-new-concept is active.
                self.concept_cache[cache_key] = concept_id
                return concept_id
            if adopted_legacy_header:
                # The hierarchy agent approved the new placement. Repair the
                # legacy row in place; the later parent-link phase fills in the
                # parent's ID/path once all concepts have been resolved.
                placement = {
                    "parent_concept": parent_scope,
                    **{
                        key: item[key]
                        for key in ("path", "order_key", "hierarchy_level", "level")
                        if item.get(key) is not None
                    },
                }
                concept_repo.collection.update_one(
                    {"_id": concept_id}, {"$set": placement}
                )
                logger.info(
                    "Adopted legacy unparented custom concept %s under %s "
                    "for %s %s (ID %s); skipped duplicate creation",
                    item["concept"],
                    parent_scope,
                    cik,
                    statement_type,
                    concept_id,
                )
            else:
                # Self-heal / in-place update of concept document:
                # - Reuses existing concept_id
                # - Updates label if cleaned incoming label differs
                # - Updates form_type if provided and differs
                # - Adds both existing concept and incoming concept to aliases array
                # - Updates updated_at timestamp
                # - Keeps path and order_key strictly frozen!
                cleaned_existing_label = clean_label(existing.get("label"))
                cleaned_incoming_label = clean_label(item.get("label"))
                update_fields: Dict[str, Any] = {"updated_at": datetime.utcnow()}
                if cleaned_incoming_label and cleaned_incoming_label != existing.get(
                    "label"
                ):
                    update_fields["label"] = cleaned_incoming_label
                elif cleaned_existing_label and cleaned_existing_label != existing.get(
                    "label"
                ):
                    update_fields["label"] = cleaned_existing_label

                if form_type and form_type != existing.get("form_type"):
                    update_fields["form_type"] = form_type

                incoming_concept = item.get("concept")
                existing_concept = existing.get("concept")
                aliases_to_add = set()
                if existing.get("aliases") and isinstance(
                    existing.get("aliases"), list
                ):
                    aliases_to_add.update(existing["aliases"])
                if existing_concept:
                    aliases_to_add.add(existing_concept)
                if incoming_concept:
                    aliases_to_add.add(incoming_concept)

                if incoming_concept and incoming_concept != existing_concept:
                    update_fields["concept"] = incoming_concept

                # Completely ignore 404/555 concepts: never modify their path/order_key/hide.
                if is_polluted_path(existing.get("path")):
                    self.concept_cache[cache_key] = concept_id
                    return concept_id

                # Fill missing path/order_key only if existing had NONE (unplaced).
                inc_path = item.get("path")
                if (
                    inc_path
                    and not is_polluted_path(inc_path)
                    and not existing.get("path")
                ):
                    update_fields["path"] = inc_path
                    update_fields["hierarchy_level"] = len(str(inc_path).split(".")) - 1
                    update_fields["level"] = update_fields["hierarchy_level"]
                    if item.get("order_key") and not existing.get("order_key"):
                        update_fields["order_key"] = item["order_key"]
                    if item.get("parent_concept") and not existing.get(
                        "parent_concept"
                    ):
                        update_fields["parent_concept"] = item["parent_concept"]

                update_op: Dict[str, Any] = {"$set": update_fields}
                if aliases_to_add:
                    update_op["$addToSet"] = {
                        "aliases": {"$each": sorted(list(aliases_to_add))}
                    }

                concept_repo.collection.update_one({"_id": concept_id}, update_op)
            logger.debug(
                f"Reusing existing concept: {incoming_concept} (ID: {concept_id}) - updated in-place"
            )
        else:
            if not allow_create:
                logger.debug(
                    f"no-new-concept: skipping unstored concept {item['concept']} "
                    f"for {cik} {statement_type}"
                )
                return None
            # Only create new concept if it doesn't exist
            logger.debug(f"Creating new concept: {item['concept']}")
            concept_id = self._create_concept(cik, statement_type, item, form_type)

        # Cache the result with form type
        self.concept_cache[cache_key] = concept_id
        return concept_id

    def _resolve_concept_alias(
        self,
        cik: str,
        statement_type: str,
        item: dict,
        form_type: str,
        concept_repo: "ConceptRepository" = None,
    ) -> Optional[str]:
        """Return the alias target concept name for an incoming concept, if one
        has been decided in-memory this run via ``_concept_target``."""
        target = item.get("_concept_target")
        if target:
            return target if isinstance(target, str) and target else None
        return None

    # ------------------------------------------------------------------ #
    # Newest-period concept promotion
    # ------------------------------------------------------------------ #
    def promote_concept(
        self,
        cik: str,
        statement_type: str,
        form_type: str,
        from_concept: str,
        to_concept: str,
        *,
        winner_item: Optional[dict] = None,
        children: Optional[list] = None,
    ) -> dict:
        """Newest-period concept wins: move ALL values of ``from_concept`` onto
        ``to_concept`` and hard-delete the ``from_concept`` concept row.

        Historical values are never dropped: each value row is repointed to the
        winner's concept ``_id``.  The only exception is a genuine same-period
        duplicate — the value collections have a unique key
        (cik, concept_id, fiscal_year, quarter), so if the winner already holds
        the exact period the loser's redundant row cannot coexist and is
        removed (the winner's row is kept).  That is reported as
        ``duplicate_values_dropped`` in the receipt.

        The delete of the losing concept row is the very last step, so a crash
        at any point can be retried safely.

        Scope is a single form type: a 10-Q promotion only ever touches the
        quarterly collections and a 10-K promotion only the annual ones.  The
        two never influence each other.

        Returns a small receipt (counts) for logging/audit.
        """
        receipt = {
            "cik": cik,
            "statement_type": statement_type,
            "form_type": form_type,
            "from_concept": from_concept,
            "to_concept": to_concept,
            "values_moved": 0,
            "duplicate_values_dropped": 0,
            "dimensional_children_moved": 0,
            "unplaced_children": [],
            "alias_rows_repointed": 0,
            "deleted": False,
            "skipped": None,
        }
        if not from_concept or not to_concept or from_concept == to_concept:
            receipt["skipped"] = "invalid_names"
            return receipt

        concept_repo = self._get_concept_repo_by_form_type(form_type)
        value_repo = self._get_value_repo_by_form_type(form_type)

        loser = concept_repo.find_existing(
            cik, statement_type, from_concept, dimension_concept=False
        )
        is_dim_promo = False
        if not loser:
            loser = concept_repo.find_existing(
                cik, statement_type, from_concept, dimension_concept=True
            )
            if loser:
                is_dim_promo = True
        if not loser:
            # Already promoted (or never existed): make sure the old tag still
            # resolves to the winner, then stop.  Idempotent retry path.
            receipt["skipped"] = "from_concept_absent"
            receipt["alias_rows_repointed"] = self._repoint_concept_aliases(
                cik, statement_type, form_type, from_concept, to_concept
            )
            return receipt

        winner = concept_repo.find_existing(
            cik, statement_type, to_concept, dimension_concept=is_dim_promo
        )
        winner_created = False
        if not winner:
            # IN-PLACE ID-BASED UPDATE:
            # When the target tag does not already exist as a separate row in the DB,
            # update the stored concept row in-place by its _id.
            # Its _id, path, order_key, hierarchy_level, and all values pointing to it
            # remain completely untouched — zero movement, zero collision, zero deletion.
            aliases = list(loser.get("aliases") or [])
            if from_concept not in aliases:
                aliases.append(from_concept)
            new_label = (winner_item or {}).get("label") or loser.get("label")
            update_fields: dict[str, Any] = {
                "concept": to_concept,
                "label": new_label,
                "aliases": aliases,
            }
            if loser.get("canonical_concept") in (None, from_concept):
                update_fields["canonical_concept"] = to_concept
            concept_repo.collection.update_one(
                {"_id": loser["_id"]},
                {"$set": update_fields},
            )
            concept_repo.collection.update_many(
                {
                    "cik": cik,
                    "statement_type": statement_type,
                    "parent_concept": from_concept,
                },
                {"$set": {"parent_concept": to_concept}},
            )
            receipt["values_moved"] = 0
            receipt["deleted"] = False
            receipt["in_place_updated"] = True
            receipt["alias_rows_repointed"] = self._repoint_concept_aliases(
                cik, statement_type, form_type, from_concept, to_concept
            )
            return receipt
        winner_id = winner["_id"]

        # 1) MOVE values — repoint, never delete.  The value collection has a
        #    unique key (cik, concept_id, fiscal_year, quarter), so if the
        #    winner already holds the same period the bulk repoint trips it;
        #    fall back to a per-row move that keeps the winner's row and drops
        #    only the genuine same-period duplicate.
        try:
            moved = value_repo.collection.update_many(
                {
                    "$or": [
                        {"concept_id": loser["_id"]},
                        {"dimensional_concept_id": loser["_id"]},
                    ]
                },
                {
                    "$set": {"concept_id": winner_id},
                    "$unset": {"dimensional_concept_id": ""},
                },
            )
            receipt["values_moved"] = getattr(moved, "modified_count", 0)
        except Exception as exc:  # noqa: BLE001 — likely a unique-key collision
            logger.info(
                "Concept promotion %s -> %s: bulk value move hit %s; "
                "retrying collision-safe",
                from_concept,
                to_concept,
                type(exc).__name__,
            )
            moved_count, dropped = self._move_values_collision_safe(
                value_repo, loser["_id"], winner_id, cik
            )
            receipt["values_moved"] = moved_count
            receipt["duplicate_values_dropped"] = dropped

        # 2) Re-parent the loser's dimensional children under the winner.  Their
        #    new PATH is owned by the hierarchy agent (move_row + preview); this
        #    is a mechanical identity repair only — it NEVER invents a path.  A
        #    child the agent did not place keeps its existing path and is
        #    reported loudly so it can be fixed.
        # The winner will take over the loser's slot (see step 4b), so the
        # children re-parent onto that same path.
        winner_path = str(winner.get("path") or loser.get("path") or "")
        plan_by_child: dict[str, dict] = {}
        for ch in children or []:
            if isinstance(ch, dict) and ch.get("concept"):
                plan_by_child.setdefault(str(ch["concept"]), ch)
        moved_children = 0
        unplaced_children: list[str] = []
        for child in concept_repo.collection.find(
            {
                "cik": cik,
                "statement_type": statement_type,
                "concept_id": loser["_id"],
                "dimension_concept": True,
            }
        ):
            plan = plan_by_child.get(str(child.get("concept")))
            fields = {
                "concept_id": winner_id,
                "parent_concept": to_concept,
                "parent_path": winner_path or None,
            }
            if plan and plan.get("path"):
                new_path = str(plan["path"])
                fields["path"] = new_path
                fields["hierarchy_level"] = len(new_path.split(".")) - 1
                fields["level"] = fields["hierarchy_level"]
                if plan.get("order_key"):
                    fields["order_key"] = plan["order_key"]
                if plan.get("parent_header"):
                    fields["parent_header"] = plan["parent_header"]
            else:
                unplaced_children.append(str(child.get("concept")))
            concept_repo.collection.update_one({"_id": child["_id"]}, {"$set": fields})
            moved_children += 1
        receipt["dimensional_children_moved"] = moved_children
        if unplaced_children:
            receipt["unplaced_children"] = unplaced_children
            logger.error(
                "Concept promotion %s -> %s left %d dimensional child(ren) "
                "without an agent-placed path (kept their existing path): %s",
                from_concept,
                to_concept,
                len(unplaced_children),
                unplaced_children,
            )

        # 2b) Non-dimensional rows hanging directly under the loser — most
        #     importantly custom grouping headers, whose identity is keyed by
        #     their parent — must follow the rename too.  Otherwise the parent
        #     rename creates a fresh copy under the winner while a stale copy
        #     keeps pointing at the retired name (duplicate path + broken
        #     parent).  Purely mechanical: paths are never invented.
        stale_deleted = 0
        reparented = 0
        for row in list(
            concept_repo.collection.find(
                {
                    "cik": cik,
                    "statement_type": statement_type,
                    "parent_concept": from_concept,
                    "dimension_concept": {"$ne": True},
                }
            )
        ):
            fresh = concept_repo.collection.find_one(
                {
                    "cik": cik,
                    "statement_type": statement_type,
                    "concept": row.get("concept"),
                    "parent_concept": to_concept,
                    "dimension_concept": {"$ne": True},
                }
            )
            if fresh:
                concept_repo.collection.delete_one({"_id": row["_id"]})
                stale_deleted += 1
            else:
                concept_repo.collection.update_one(
                    {"_id": row["_id"]},
                    {
                        "$set": {
                            "parent_concept": to_concept,
                            "parent_path": winner_path or None,
                        }
                    },
                )
                reparented += 1
        receipt["children_reparented"] = reparented
        receipt["stale_children_deleted"] = stale_deleted

        # 3) Decision store: members of the loser now resolve to the winner.
        receipt["alias_rows_repointed"] = self._repoint_concept_aliases(
            cik, statement_type, form_type, from_concept, to_concept
        )

        # 4) Hard-delete the losing concept row only if NO values remain pointing to it!
        count_fn = getattr(value_repo.collection, "count_documents", None)
        remaining = (
            count_fn(
                {
                    "$or": [
                        {"concept_id": loser["_id"]},
                        {"dimensional_concept_id": loser["_id"]},
                    ]
                }
            )
            if callable(count_fn)
            else 0
        )
        if isinstance(remaining, int) and remaining > 0:
            logger.error(
                "promote_concept: REFUSING to delete concept %s (%s) because %s value(s) still point to it!",
                loser["_id"],
                from_concept,
                remaining,
            )
            receipt["deleted"] = False
        else:
            deleted = concept_repo.collection.delete_one({"_id": loser["_id"]})
            receipt["deleted"] = bool(getattr(deleted, "deleted_count", 0))

        # 4b) A freshly-created winner was inserted unplaced; the loser's slot
        #     is free now, so hand it over so the line item keeps its position.
        #     An already-existing winner keeps its own placement untouched.
        if winner_created and loser.get("path"):
            loser_path = str(loser["path"])
            concept_repo.collection.update_one(
                {"_id": winner_id},
                {
                    "$set": {
                        "path": loser_path,
                        "order_key": loser.get("order_key"),
                        "hierarchy_level": len(loser_path.split(".")) - 1,
                        "level": len(loser_path.split(".")) - 1,
                        "parent_concept": loser.get("parent_concept"),
                        "parent_path": loser.get("parent_path"),
                    }
                },
            )

        # 5) Drop stale in-process concept-id cache entries for the loser.
        self._invalidate_concept_cache(cik, statement_type, from_concept, form_type)

        logger.info(
            "Concept promotion %s -> %s for %s %s/%s: moved %s value(s), "
            "re-parented %s dimensional child(ren), deleted loser=%s",
            from_concept,
            to_concept,
            cik,
            statement_type,
            form_type,
            receipt["values_moved"],
            receipt["dimensional_children_moved"],
            receipt["deleted"],
        )
        return receipt

    def _move_values_collision_safe(
        self,
        value_repo: "ValueRepository",
        loser_id: ObjectId,
        winner_id: ObjectId,
        cik: str,
    ) -> tuple[int, int]:
        """Repoint each remaining loser value onto the winner.

        When the winner already has a value for the same period (the unique
        key that would collide), the loser's row is a genuine same-period
        duplicate: the winner's row is kept and only the duplicate is removed.
        Returns ``(moved, duplicates_removed)``.
        """
        moved = 0
        dropped = 0
        for doc in list(value_repo.collection.find({"concept_id": loser_id})):
            reporting_period = doc.get("reporting_period") or {}
            query = {
                "concept_id": winner_id,
                "cik": cik,
                "dimension_value": {"$ne": True},
                "reporting_period.fiscal_year": reporting_period.get("fiscal_year"),
            }
            if reporting_period.get("quarter") is not None:
                query["reporting_period.quarter"] = reporting_period.get("quarter")
            if value_repo.collection.find_one(query):
                value_repo.collection.delete_one({"_id": doc["_id"]})
                dropped += 1
            else:
                value_repo.collection.update_one(
                    {"_id": doc["_id"]}, {"$set": {"concept_id": winner_id}}
                )
                moved += 1
        return moved, dropped

    def _repoint_concept_aliases(
        self,
        cik: str,
        statement_type: str,
        form_type: str,
        from_concept: str,
        to_concept: str,
    ) -> int:
        """No-op: concept_aliases collection is not used."""
        return 0

    def _invalidate_concept_cache(
        self, cik: str, statement_type: str, concept: str, form_type: str
    ) -> None:
        """Forget any cached concept id for a name that was just promoted away."""
        try:
            self.concept_cache.pop(
                (ConceptKey(cik, statement_type, concept), form_type), None
            )
        except Exception:  # noqa: BLE001 — cache hygiene only
            pass

    def _create_concept(
        self, cik: str, statement_type: str, item: dict, form_type: str = "10-K"
    ) -> ObjectId:
        """
        Create a new concept document with taxonomy-based label and proper hierarchy placement.
        Ensures concepts are fitted into hierarchy correctly and preserves abstract concepts for hierarchy.
        """
        if item.get("concept", "").split(":")[-1].endswith("Abstract"):
            return None
        # custom: grouping headers (e.g. custom:ProductSegmentation) are allowed through
        # with abstract=True — they are NOT structural XBRL noise.
        is_custom_grouping = item.get("concept", "").startswith("custom:")
        if not is_custom_grouping and item.get("abstract"):
            return None
        if not is_custom_grouping:
            item["abstract"] = False

        # Use taxonomy label only if taxonomy manager is enabled
        if self.taxonomy_manager:
            taxonomy_label = lookup_concept_label(item["concept"])
            # If taxonomy label is not found, use the label from the source database if available
            if taxonomy_label == item["concept"] and "label" in item and item["label"]:
                taxonomy_label = item["label"]
        else:
            # Use the label from the source database if available, otherwise use concept name
            taxonomy_label = item.get("label", item["concept"])

        # Never persist XBRL presentation tags ("[Member]", "[Text Block]" ...).
        taxonomy_label = clean_label(taxonomy_label) or item["concept"]

        # custom: grouping headers are stored with abstract=True; everything else is False.
        is_abstract = bool(is_custom_grouping and item.get("abstract"))

        # Compute the cross-era canonical concept name so equivalent concepts
        # (e.g. ASC 606 revenue, continuing-operations cash-flow variants) form a
        # single continuous time series for downstream consumers.
        canonical = canonical_concept(item["concept"])

        # Ensure proper hierarchy placement by preserving path and order_key
        concept_doc = ConceptDocument(
            company_cik=cik,
            statement_type=statement_type,
            concept=item["concept"],
            form_type=form_type,  # Add form_type to the document
            label=taxonomy_label,  # Use taxonomy-based label or fallback
            canonical_concept=canonical,  # Cross-era canonical name
            path=item.get("path"),  # Preserve hierarchy path for correct placement
            order_key=item.get(
                "order_key"
            ),  # Preserve order for correct hierarchy position
            abstract=is_abstract,  # True for custom: grouping headers, False for all others
            calculated=bool(item.get("calculated", False)),
            dimension=item.get("dimension", False),
            parent_concept=item.get("parent_concept"),
            parent_path=item.get("parent_path"),
            parent_concept_id=item.get("parent_concept_id"),
        )

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Use DuplicatePreventionManager with the specific repository for this form type
        duplicate_manager = DuplicatePreventionManager(self.config, concept_repo)
        concept_id = duplicate_manager.safe_insert_concept(concept_doc)

        if concept_id is None:
            # Fallback to finding existing concept
            existing = concept_repo.find_existing(
                cik,
                statement_type,
                item["concept"],
                dimension_concept=item.get("dimension", False),
                parent_concept=(
                    item.get("parent_concept")
                    if item["concept"].startswith("custom:")
                    else None
                ),
            )
            if existing:
                logger.warning(
                    f"Using existing concept for {item['concept']} after failed creation"
                )
                return existing["_id"]
            else:
                raise ValueError(f"Failed to create or find concept {item['concept']}")

        logger.debug(
            f"Successfully created new concept: {item['concept']} with hierarchy path: {item.get('path', 'N/A')}"
        )
        return concept_id

    def register_filing_dates(self, mapping: Dict[str, str]) -> None:
        """Cache SEC accession_number -> filing_date (YYYY-MM-DD) for hydrating legacy docs."""
        cache = getattr(self, "_accession_filing_dates", None)
        if cache is None:
            cache = {}
            self._accession_filing_dates = cache
        for acc, fd in (mapping or {}).items():
            if acc and fd:
                cache[str(acc).strip()] = str(fd).strip()[:10]

    def register_primary_documents(self, mapping: Dict[str, str]) -> None:
        """Cache SEC accession_number -> primary_document filename for 8-K & legacy HTML verification."""
        cache = getattr(self, "_accession_primary_docs", None)
        if cache is None:
            cache = {}
            self._accession_primary_docs = cache
        for acc, doc in (mapping or {}).items():
            if acc and doc:
                cache[str(acc).strip()] = str(doc).strip()

    def register_item_402_filings(self, cik: str, submissions_filings: Any) -> None:
        """Cache Form 8-K Item 4.02 (Non-Reliance) filings for a company CIK."""
        from gotham.application.normalization.restatements.evidence import (
            extract_item_402_filings,
        )

        cache = getattr(self, "_item_402_by_cik", None)
        if cache is None:
            cache = {}
            self._item_402_by_cik = cache
        cache[str(cik).zfill(10)] = extract_item_402_filings(submissions_filings or [])

    def _is_legacy_stale_extraction(
        self,
        company_cik: str,
        existing_value: Dict[str, Any],
        incoming_value: float,
        incoming_accession: Optional[str],
        item: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """When an incoming verified value differs from a legacy unverified DB row
        (missing ``sec_html_sign``), re-check the original filing's HTML.

        Returns metadata dict if the original filing actually reported ``incoming_value``
        (proving the stored DB value was a stale pre-fix extraction bug, not a revision).
        """
        if not isinstance(existing_value, dict):
            return None
        if existing_value.get("sec_html_sign"):
            return None
        if not item.get("sec_html_sign"):
            return None
        existing_val = existing_value.get("value")
        if existing_val is None:
            return None
        try:
            if abs(float(existing_val) - float(incoming_value)) <= max(
                abs(float(incoming_value)) * 1e-6, 1.0
            ):
                return None
        except (TypeError, ValueError):
            return None

        as_rep = (
            existing_value.get("as_reported")
            if isinstance(existing_value.get("as_reported"), dict)
            else {}
        )
        orig_acc = (
            as_rep.get("accession_number")
            or existing_value.get("accession_number")
            or (existing_value.get("reporting_period") or {}).get("accession_number")
        )
        if not orig_acc or orig_acc == incoming_accession:
            return None

        from gotham.application.normalization.restatements.evidence import (
            XBRL_MAPPING_DIFFERENCE,
            check_original_html_stale_extraction,
            fetch_sec_filing_html,
        )

        pdoc_cache = getattr(self, "_accession_primary_docs", None) or {}
        orig_pdoc = pdoc_cache.get(str(orig_acc).strip())
        fetcher = getattr(self, "_sec_html_fetcher", None)
        orig_html = fetch_sec_filing_html(
            company_cik,
            orig_acc,
            orig_pdoc,
            fetcher=fetcher,
            user_agent=sec_user_agent(),
        )
        if not orig_html:
            return None

        is_stale = check_original_html_stale_extraction(
            orig_html,
            stored_original_value=float(existing_val),
            incoming_value=float(incoming_value),
            concept=item.get("concept"),
            label=item.get("label") or item.get("original_label"),
        )
        if not is_stale:
            return None

        return {
            "previous_stale_value": existing_val,
            "healed_value": incoming_value,
            "reason": XBRL_MAPPING_DIFFERENCE,
            "verified_against_accession": orig_acc,
            "verified_by_accession": incoming_accession,
            "healed_at": datetime.utcnow(),
        }

    def _enrich_restated_info_with_evidence(
        self,
        company_cik: str,
        merged: Dict[str, Any],
        filing: Any,
        *,
        concept: Optional[str] = None,
        label: Optional[str] = None,
        reporting_period: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Attach evidence-based revision_type, verification_status, and disclosure quote."""
        restated_info = merged.get("restated_info")
        if not merged.get("is_restated") or not isinstance(restated_info, dict):
            return restated_info
        from gotham.application.normalization.restatements.evidence import (
            classify_revision,
        )

        verifier = getattr(self, "_active_verifier", None)
        visible_lines = (
            getattr(verifier, "_visible_lines", ()) if verifier is not None else ()
        )
        rendered_tables = (
            getattr(verifier, "_tables", ()) if verifier is not None else ()
        )
        item_402 = (getattr(self, "_item_402_by_cik", None) or {}).get(
            str(company_cik).zfill(10), ()
        )
        as_rep = merged.get("as_reported") or {}
        rp = reporting_period or {}
        period_end = rp.get("period_date") or rp.get("end_date")
        fiscal_year = rp.get("fiscal_year")
        evidence = classify_revision(
            original_value=as_rep.get("value", restated_info.get("previous_value")),
            latest_value=merged.get("value"),
            original_filing_date=as_rep.get("filing_date"),
            revising_form_type=restated_info.get("restated_by_form")
            or getattr(filing, "form_type", None),
            revising_accession=restated_info.get("restated_by_accession")
            or getattr(filing, "accession_number", None),
            revising_filing_date=restated_info.get("restated_filing_date")
            or getattr(filing, "filing_date", None),
            item_402_filings=item_402,
            visible_lines=visible_lines,
            rendered_tables=rendered_tables,
            company_cik=company_cik,
            concept=concept,
            label=label,
            period_end=str(period_end) if period_end else None,
            fiscal_year=int(fiscal_year) if fiscal_year is not None else None,
            fetch_8k_body=True,
            sec_html_fetcher=getattr(self, "_sec_html_fetcher", None),
            enable_llm=True,
            llm_client=getattr(self, "_restatement_llm_client", None),
            user_agent=sec_user_agent(),
            llm_verify_enabled=restatement_llm_verify_enabled(),
        )
        return {**restated_info, **evidence.to_dict()}

    def _hydrate_existing_filing_dates(
        self, existing_doc: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Fill missing or mismatched filing_date on a stored doc from authoritative SEC accession dates."""
        cache = getattr(self, "_accession_filing_dates", None)
        if not cache or not isinstance(existing_doc, dict):
            return existing_doc
        doc = dict(existing_doc)
        acc = doc.get("accession_number") or (doc.get("reporting_period") or {}).get(
            "accession_number"
        )
        if acc:
            known = cache.get(str(acc).strip())
            if known and doc.get("filing_date") != known:
                doc["filing_date"] = known
        as_rep = doc.get("as_reported")
        if isinstance(as_rep, dict) and as_rep.get("accession_number"):
            known = cache.get(str(as_rep["accession_number"]).strip())
            if known and as_rep.get("filing_date") != known:
                doc["as_reported"] = {**as_rep, "filing_date": known}
        ri = doc.get("restated_info")
        if isinstance(ri, dict) and ri.get("restated_by_accession"):
            known = cache.get(str(ri["restated_by_accession"]).strip())
            if known and ri.get("restated_filing_date") != known:
                doc["restated_info"] = {**ri, "restated_filing_date": known}
        revs = doc.get("revisions")
        if isinstance(revs, list) and revs:
            new_revs = []
            for r in revs:
                if isinstance(r, dict) and r.get("accession_number"):
                    known = cache.get(str(r["accession_number"]).strip())
                    if known and r.get("filing_date") != known:
                        new_revs.append({**r, "filing_date": known})
                    else:
                        new_revs.append(r)
                else:
                    new_revs.append(r)
            doc["revisions"] = new_revs
        return doc

    def _create_value_record(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        item: dict,
        value: float,
        is_calculated: bool = False,
        replace_existing: bool = False,
        *,
        is_comparative: bool = False,
        only_if_restated: bool = False,
        target_form_override: Optional[str] = None,
    ) -> Optional[ObjectId]:
        """
        Create or revision-merge a value record for a specific time period.
        Preserves immutable ``as_reported`` provenance and chronological ``revisions[]``
        while keeping ``value`` at the latest authoritative (restated) figure.
        """
        from gotham.application.normalization.restatements.revision_tracker import (
            merge_value_observation,
        )

        effective_repo_form = target_form_override or filing.form_type
        # Extract period information from the item
        period_info = self._extract_period_info_from_item(item)

        # Clean reporting_period — keep only canonical fields
        _ALLOWED_RP_KEYS = {"end_date", "period_date", "fiscal_year", "quarter"}
        clean_reporting_period = {
            k: v
            for k, v in (statement.reporting_period or {}).items()
            if k in _ALLOWED_RP_KEYS
        }
        # Annual values are keyed by fiscal year, without a quarter.
        if _is_annual_form_type(effective_repo_form):
            clean_reporting_period.pop("quarter", None)

        # Never insert values for polluted 404/555 concepts (mirrors earning_agent)
        concept_path = item.get("path")
        if not concept_path:
            concept_repo = self._get_concept_repo_by_form_type(effective_repo_form)
            finder = getattr(concept_repo, "find_by_id", None)
            concept_doc = finder(concept_id) if callable(finder) else None
            concept_path = (concept_doc or {}).get("path")
        if is_polluted_path(concept_path):
            logger.info(
                "Skipping value record for concept %s with polluted path %s",
                concept_id,
                concept_path,
            )
            return None

        # Get the appropriate value repository based on form type
        value_repo = self._get_value_repo_by_form_type(effective_repo_form)

        existing_value = value_repo.find_existing_value(
            concept_id,
            clean_reporting_period,
            dimension_value=False,
            company_cik=statement.company_cik,
        )

        if existing_value:
            existing_value = self._hydrate_existing_filing_dates(existing_value)
            existing_val = existing_value.get("value")

            # Upgrade 2: If an incoming verified value differs from a legacy unverified
            # DB row (missing sec_html_sign), check the original filing's HTML. If the
            # original filing actually reported the incoming value, heal the stale row
            # as XBRL_MAPPING_DIFFERENCE instead of recording a fake restatement.
            stale_heal = self._is_legacy_stale_extraction(
                statement.company_cik,
                existing_value,
                value,
                filing.accession_number,
                item,
            )
            if stale_heal is not None:
                orig_as_rep = (
                    dict(existing_value["as_reported"])
                    if isinstance(existing_value.get("as_reported"), dict)
                    else {
                        "value": value,
                        "accession_number": existing_value.get("accession_number"),
                        "form_type": existing_value.get("form_type"),
                        "filing_date": existing_value.get("filing_date"),
                    }
                )
                orig_as_rep["value"] = value
                healed_fields: Dict[str, Any] = {
                    "value": value,
                    "as_reported": orig_as_rep,
                    "is_restated": False,
                    "revisions": [orig_as_rep],
                    "legacy_correction": stale_heal,
                    "sec_html_sign": item["sec_html_sign"],
                    "corrected_from": existing_val,
                    "corrected_at": datetime.utcnow(),
                }
                if existing_value.get("filing_date"):
                    healed_fields["filing_date"] = existing_value["filing_date"]
                value_repo.collection.update_one(
                    {"_id": existing_value["_id"]},
                    {"$set": healed_fields, "$unset": {"restated_info": ""}},
                )
                logger.info(
                    "Healed stale legacy DB value for %s: %s -> %s (verified against original %s; XBRL_MAPPING_DIFFERENCE)",
                    item.get("concept") or concept_id,
                    existing_val,
                    value,
                    stale_heal.get("verified_against_accession"),
                )
                return existing_value.get("_id")

            merged = merge_value_observation(
                existing_value,
                value=value,
                form_type=filing.form_type,
                accession_number=filing.accession_number,
                filing_date=getattr(filing, "filing_date", None),
                decimals=item.get("decimals"),
                fact_id=item.get("fact_id"),
                source=item.get("source"),
                is_comparative=is_comparative,
                only_if_restated=only_if_restated,
            )
            if merged["action"] == "skip":
                return existing_value.get("_id")

            canonical_val = merged["value"]
            win = merged["winning_revision"]
            win_is_incoming = win.get("accession_number") == filing.accession_number
            try:
                val_differs = existing_val is None or abs(
                    float(existing_val) - float(canonical_val)
                ) > max(abs(float(canonical_val)) * 1e-6, 1.0)
            except (TypeError, ValueError):
                val_differs = existing_val != canonical_val

            eff_rp = (
                clean_reporting_period
                if (not is_comparative and win_is_incoming)
                or not existing_value.get("reporting_period")
                else existing_value.get("reporting_period")
            )
            update_fields: Dict[str, Any] = {
                "value": canonical_val,
                "reporting_period": eff_rp,
                "calculated": is_calculated,
                "is_restated": merged["is_restated"],
                "revisions": merged["revisions"],
            }
            if merged.get("as_reported") is not None:
                update_fields["as_reported"] = merged["as_reported"]
            if merged.get("restated_info") is not None:
                update_fields["restated_info"] = (
                    self._enrich_restated_info_with_evidence(
                        statement.company_cik,
                        merged,
                        filing,
                        concept=item.get("concept"),
                        label=item.get("label") or item.get("original_label"),
                        reporting_period=eff_rp,
                    )
                )

            eff_acc = (
                win.get("accession_number")
                if win.get("accession_number") is not None
                else (
                    filing.accession_number
                    if win_is_incoming
                    else existing_value.get("accession_number")
                )
            )
            eff_ft = (
                win.get("form_type")
                if win.get("form_type") is not None
                else (
                    filing.form_type
                    if win_is_incoming
                    else existing_value.get("form_type")
                )
            )
            eff_fd = (
                win.get("filing_date")
                if win.get("filing_date") is not None
                else (
                    getattr(filing, "filing_date", None)
                    if win_is_incoming
                    else existing_value.get("filing_date")
                )
            )
            if eff_acc:
                update_fields["accession_number"] = eff_acc
            if eff_ft and not (
                is_comparative
                and target_form_override
                and target_form_override != eff_ft
            ):
                update_fields["form_type"] = eff_ft
            if eff_fd:
                update_fields["filing_date"] = eff_fd
            if statement.statement_type:
                update_fields["statement_type"] = statement.statement_type
            if win_is_incoming:
                if item.get("sec_html_sign"):
                    update_fields["sec_html_sign"] = item["sec_html_sign"]
                if item.get("source"):
                    update_fields["source"] = item.get("source")
                if item.get("fact_id"):
                    update_fields["fact_id"] = item.get("fact_id")
                if item.get("decimals") is not None:
                    update_fields["decimals"] = item.get("decimals")

            if val_differs and existing_val is not None:
                update_fields["corrected_from"] = existing_val
                update_fields["corrected_at"] = datetime.utcnow()

            unset_fields: Dict[str, Any] = {}
            if "earning_data" in existing_value:
                unset_fields["earning_data"] = ""
            if (
                merged.get("restated_info") is None
                and "restated_info" in existing_value
            ):
                unset_fields["restated_info"] = ""

            update_op: Dict[str, Any] = {"$set": update_fields}
            if unset_fields:
                update_op["$unset"] = unset_fields

            value_repo.collection.update_one(
                {"_id": existing_value["_id"]},
                update_op,
            )
            if merged["is_restated"] and merged["value_changed"]:
                if (
                    not hasattr(self, "last_restatements")
                    or self.last_restatements is None
                ):
                    self.last_restatements = []
                self.last_restatements.append(
                    {
                        "concept_id": str(concept_id),
                        "concept": item.get("concept"),
                        "statement_type": statement.statement_type,
                        "fiscal_year": clean_reporting_period.get("fiscal_year"),
                        "quarter": clean_reporting_period.get("quarter"),
                        "as_reported_value": (merged.get("as_reported") or {}).get(
                            "value"
                        ),
                        "restated_value": canonical_val,
                        "restated_by_accession": eff_acc,
                        "dimension_value": False,
                    }
                )
            if val_differs:
                logger.info(
                    "Upsert: updated value for concept %s: %s -> %s (period %s, accession %s, restated=%s)",
                    concept_id,
                    existing_val,
                    canonical_val,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                    merged["is_restated"],
                )
            else:
                logger.debug(
                    "Upsert: updated dates/accession/metadata for concept %s (period %s, accession %s)",
                    concept_id,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                )
            return existing_value["_id"]

        # Extract metadata from metadata-only dimensional facts
        metadata_from_dimensional_facts = self._extract_metadata_from_dimensional_facts(
            item
        )
        eff_decimals = (
            item.get("decimals")
            if item.get("decimals") is not None
            else metadata_from_dimensional_facts.get("decimals")
        )
        merged_new = merge_value_observation(
            None,
            value=value,
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
            decimals=eff_decimals,
            fact_id=item.get("fact_id"),
            source=item.get("source"),
            is_comparative=is_comparative,
            only_if_restated=only_if_restated,
        )
        if merged_new["action"] == "skip":
            return None

        value_doc = ValueDocument(
            concept_id=concept_id,
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=effective_repo_form if is_comparative else filing.form_type,
            reporting_period=clean_reporting_period,
            value=merged_new["value"],
            created_at=statement.created_at,
            fact_id=item.get("fact_id"),  # Preserve fact_id for auditing
            decimals=eff_decimals,  # Preserve decimals from item or dimensional facts
            source=item.get("source"),
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
        )

        # Add calculated field to distinguish direct vs derived data
        value_doc_dict = value_doc.to_dict()
        if item.get("sec_html_sign"):
            value_doc_dict["sec_html_sign"] = item["sec_html_sign"]
        value_doc_dict["calculated"] = is_calculated
        value_doc_dict["is_restated"] = merged_new["is_restated"]
        value_doc_dict["revisions"] = merged_new["revisions"]
        if merged_new.get("as_reported") is not None:
            value_doc_dict["as_reported"] = merged_new["as_reported"]
        if merged_new.get("restated_info") is not None:
            value_doc_dict["restated_info"] = merged_new["restated_info"]
        if filing.accession_number:
            value_doc_dict["accession_number"] = filing.accession_number
        # Insert the value (only new data)
        try:
            insert_result = value_repo.collection.insert_one(value_doc_dict)
            logger.debug(
                f"Inserted new value for concept {concept_id}, period {clean_reporting_period.get('period_date', 'unknown')}"
            )
        except DuplicateKeyError:
            dup_query: Dict[str, Any] = {
                "concept_id": concept_id,
                "cik": statement.company_cik,
                "reporting_period.fiscal_year": clean_reporting_period.get(
                    "fiscal_year"
                ),
            }
            if clean_reporting_period.get("quarter") is not None:
                dup_query["reporting_period.quarter"] = clean_reporting_period[
                    "quarter"
                ]
            dup_update: Dict[str, Any] = {"$set": value_doc_dict}
            dup_update["$unset"] = {"earning_data": ""}
            value_repo.collection.update_one(dup_query, dup_update)
            logger.info(
                "Upsert (DuplicateKeyError): updated value for concept %s (period %s, accession %s)",
                concept_id,
                clean_reporting_period.get("period_date", "unknown"),
                filing.accession_number,
            )
            existing_doc = value_repo.collection.find_one(dup_query)
            return existing_doc["_id"] if existing_doc else None

        # Validate critical data preservation
        if item.get("fact_id") and not value_doc.fact_id:
            logger.warning(
                f"CRITICAL: Lost fact_id during value processing for concept_id {concept_id}"
            )
        if item.get("decimals") and not value_doc.decimals:
            logger.warning(
                f"CRITICAL: Lost decimals during value processing for concept_id {concept_id}"
            )

        # Log when we preserve metadata from dimensional facts
        if metadata_from_dimensional_facts:
            logger.debug(
                f"Preserved metadata from dimensional facts for {item.get('concept', 'unknown')}: {metadata_from_dimensional_facts}"
            )

        return insert_result.inserted_id

    def _extract_period_info_from_item(self, item: dict) -> dict:
        """Extract period information from a financial data item."""
        period_info = {}

        if "period" in item:
            period_info["item_period"] = item["period"]

        if "context_id" in item:
            period_info["context_id"] = item["context_id"]

        if "unit" in item:
            period_info["unit"] = item["unit"]

        return period_info

    def _extract_metadata_from_dimensional_facts(self, item: dict) -> dict:
        """Extract metadata from metadata-only dimensional facts."""
        metadata = {}

        if "dimensional_facts" not in item:
            return metadata

        dimensional_facts = item.get("dimensional_facts", [])
        if not isinstance(dimensional_facts, list):
            return metadata

        for dimension_data in dimensional_facts:
            if not isinstance(dimension_data, dict):
                continue

            # Check if this is a metadata-only fact (no dimensions or value)
            has_dimensions = bool(
                dimension_data.get("dimensions")
                or dimension_data.get("dimension_details")
            )
            has_value = "value" in dimension_data

            if not has_dimensions and not has_value:
                # Extract all metadata from this fact
                for key, value in dimension_data.items():
                    if (
                        key not in ["dimensions", "dimension_details", "value"]
                        and value is not None
                    ):
                        # Use the first occurrence of each metadata field
                        if key not in metadata:
                            metadata[key] = value

        return metadata

    def _validate_no_fact_loss(
        self,
        item: dict,
        processed_dimensional_count: int,
        processed_metadata_count: int,
    ) -> None:
        """Validate that no dimensional facts are being lost during processing."""
        if "dimensional_facts" not in item:
            return

        dimensional_facts = item.get("dimensional_facts", [])
        if not isinstance(dimensional_facts, list):
            return

        total_facts = len(dimensional_facts)
        total_processed = processed_dimensional_count + processed_metadata_count

        if total_processed < total_facts:
            lost_count = total_facts - total_processed
            logger.warning(
                f"POTENTIAL DATA LOSS: {lost_count} dimensional facts may have been lost for concept {item.get('concept', 'unknown')}. "
                f"Total: {total_facts}, Processed: {total_processed} (dimensional: {processed_dimensional_count}, metadata: {processed_metadata_count})"
            )
        elif total_processed == total_facts:
            logger.debug(
                f"All {total_facts} dimensional facts processed for concept {item.get('concept', 'unknown')} "
                f"(dimensional: {processed_dimensional_count}, metadata: {processed_metadata_count})"
            )

    def _group_statements_by_company(self) -> Dict[str, list]:
        """Group financial statements by company CIK."""
        statements_by_company = {}

        for statement in self.financial_repo.find_all():
            company_cik = statement.company_cik
            if company_cik not in statements_by_company:
                statements_by_company[company_cik] = []
            statements_by_company[company_cik].append(statement)

        logger.info(f"Found statements for {len(statements_by_company)} companies")
        return statements_by_company

    def _process_company_statements(self, company_cik: str, statements: list) -> None:
        """Process all statements for a single company."""
        logger.info(
            f"Processing {len(statements)} statements for company {company_cik}"
        )

        for statement in statements:
            logger.debug(
                f"Processing statement {statement.id} for company {company_cik}"
            )

            try:
                self._process_financial_statement(statement)

            except Exception as e:
                logger.error(f"Error processing statement {statement.id}: {e}")
                continue

    def _process_company_statements_with_tracker(
        self, company_cik: str, unprocessed_statements: List[FinancialStatement]
    ) -> None:
        """Process unprocessed statements for a single company using database tracker."""
        logger.debug(
            f"Processing {len(unprocessed_statements)} unprocessed statements for company {company_cik}"
        )

        # Guarantee the company document exists in target before writing any statement data.
        # This is a no-op when the doc is already there, and never interrupts processing on failure.
        self._ensure_company_in_target(company_cik)

        # Use progress bar for statement processing if there are many statements
        statements_iterable = unprocessed_statements
        if (
            len(unprocessed_statements) > 5
        ):  # Only show progress bar if more than 5 statements
            statements_iterable = progress_wrapper(
                unprocessed_statements,
                desc=f"Company {company_cik} Statements",
                disable=False,
            )

        for statement in statements_iterable:
            logger.debug(
                f"Processing statement {statement.id} for company {company_cik}"
            )

            try:
                # Process the statement using existing normalization logic
                self._process_financial_statement(statement)

                # Mark as processed in the tracker
                self.db_tracker.mark_statement_processed(statement)

                # Log progress periodically
                status = self.db_tracker.get_company_status(company_cik)
                if status:
                    logger.debug(
                        f"Company {company_cik} progress: {status.processing_percentage:.1f}%"
                    )

            except Exception as e:
                logger.error(
                    f"Error processing statement {statement.id}: {e}", exc_info=True
                )
                continue

        # Show completion status for this company
        status = self.db_tracker.get_company_status(company_cik)
        if status:
            # Use tqdm.write to properly display completion message without interfering with progress bars
            try:
                from tqdm import tqdm

                tqdm.write(
                    f"📊 ✅ Company {company_cik} completed ({status.processing_percentage:.1f}% processed)"
                )
            except ImportError:
                self.status_logger.info(
                    f"✅ Company {company_cik} completed ({status.processing_percentage:.1f}% processed)"
                )

    def show_processing_summary(self) -> None:
        """Display current processing summary using database tracker."""
        if not hasattr(self, "db_tracker"):
            logger.warning(
                "Database tracker not initialized. Call normalize_data() first."
            )
            return

        self.db_tracker.refresh_cache()
        self.db_tracker.log_summary()

    def get_companies_needing_processing(self) -> List[str]:
        """Get list of companies that still need processing."""
        if not hasattr(self, "db_tracker"):
            logger.warning(
                "Database tracker not initialized. Call normalize_data() first."
            )
            return []

        self.db_tracker.refresh_cache()
        return self.db_tracker.get_companies_to_process()

    def process_specific_company(self, company_cik: str) -> None:
        """Process a specific company using database tracker."""
        if not hasattr(self, "db_tracker"):
            logger.warning(
                "Database tracker not initialized. Call normalize_data() first."
            )
            return

        logger.info(f"Processing specific company: {company_cik}")

        try:
            self.db_tracker.refresh_cache()
            unprocessed_statements = (
                self.db_tracker.get_unprocessed_statements_for_company(company_cik)
            )

            if not unprocessed_statements:
                logger.info(f"Company {company_cik} is already fully processed")
                return

            self._process_company_statements_with_tracker(
                company_cik, unprocessed_statements
            )

            # Show final status for this company
            status = self.db_tracker.get_company_status(company_cik)
            if status:
                logger.info(
                    f"Company {company_cik} processing completed. Final progress: {status.processing_percentage:.1f}%"
                )

        except Exception as e:
            logger.error(f"Error processing company {company_cik}: {e}")
            raise

    def _sync_missing_accession_numbers(self, company_cik: str) -> Dict[str, int]:
        """
        Find and update value records that are missing accession_numbers.
        This handles cases where data was normalized before accession_number feature was added.
        """
        stats = {"checked_count": 0, "updated_count": 0}

        try:
            # Check both annual and quarterly collections
            for collection_name, value_repo in [
                ("concept_values_annual", self.annual_value_repo),
                ("concept_values_quarterly", self.quarterly_value_repo),
            ]:
                # Find values missing the canonical top-level accession_number.
                # Older records may have it nested under reporting_period; those
                # are also normalized to the top-level field below.
                missing_accession_query = {
                    "cik": company_cik,
                    "accession_number": {"$exists": False},
                }

                values_missing_accession = list(
                    value_repo.collection.find(missing_accession_query)
                )
                stats["checked_count"] += len(values_missing_accession)

                if values_missing_accession:
                    logger.info(
                        f"Found {len(values_missing_accession)} values missing accession_number in {collection_name}"
                    )

                # Create a mapping of period+statement_type to filing for efficiency
                period_to_filing_map = {}

                # Get all financial statements for this company to create the mapping
                source_statements = self.financial_repo.collection.find(
                    {"cik": company_cik}
                )

                for stmt in source_statements:
                    reporting_period = stmt.get("reporting_period", {})
                    if isinstance(reporting_period, dict):
                        period_key = (
                            stmt.get("statement_type"),
                            reporting_period.get("fiscal_year"),
                            reporting_period.get("period_date"),
                        )

                        # Get filing for this statement
                        filing_id = stmt.get("filing_id")
                        if filing_id and period_key not in period_to_filing_map:
                            filing = self.filing_repo.find_by_id(filing_id)
                            if filing and filing.accession_number:
                                period_to_filing_map[period_key] = (
                                    filing.accession_number
                                )

                logger.debug(
                    f"Created period-to-filing mapping with {len(period_to_filing_map)} entries"
                )

                # Update values with missing accession numbers
                for value_record in values_missing_accession:
                    try:
                        reporting_period = value_record.get("reporting_period", {})
                        period_key = (
                            value_record.get("statement_type"),
                            reporting_period.get("fiscal_year"),
                            reporting_period.get("period_date"),
                        )

                        accession_number = period_to_filing_map.get(period_key)

                        if accession_number:
                            # Update the value record with accession_number
                            update_result = value_repo.collection.update_one(
                                {"_id": value_record["_id"]},
                                {"$set": {"accession_number": accession_number}},
                            )

                            if update_result.modified_count > 0:
                                stats["updated_count"] += 1
                                logger.debug(
                                    f"Added accession_number {accession_number} to value record {value_record['_id']}"
                                )
                        else:
                            logger.debug(
                                f"No accession_number found for period {period_key}"
                            )

                    except Exception as e:
                        logger.warning(
                            f"Could not add accession_number to value record {value_record.get('_id', 'unknown')}: {e}"
                        )
                        continue

        except Exception as e:
            logger.error(
                f"Error syncing accession numbers for company {company_cik}: {e}"
            )

        return stats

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

    def _extract_time_period_values(self, item: dict) -> Dict[str, float]:
        """Extract time-period values from financial data item - NEW STRUCTURE: single value with period."""
        time_period_values = {}

        # In the new structure, each item has a single 'value' field and a 'period' field
        if "value" in item and item["value"] is not None and "period" in item:
            period = item["period"]
            value = item["value"]

            # Handle different value types
            if isinstance(value, (int, float)):
                # Extract end date from period string (e.g., "2024-12-29 00:00:00 to 2025-03-30 00:00:00")
                period_key = self._extract_period_key_from_period_string(period)
                if period_key:
                    time_period_values[period_key] = float(value)
            elif isinstance(value, str):
                # Try to convert string numbers to float
                try:
                    period_key = self._extract_period_key_from_period_string(period)
                    if period_key:
                        time_period_values[period_key] = float(value)
                except ValueError:
                    logger.debug(
                        f"Skipping non-numeric value for period '{period}': {value}"
                    )

        return time_period_values

    def _extract_period_key_from_period_string(self, period: str) -> str:
        """Extract period key from period string like '2024-12-29 00:00:00 to 2025-03-30 00:00:00'."""
        import re

        # For period ranges, extract the end date
        if " to " in period:
            end_part = period.split(" to ")[1].strip()
            # Extract date part (YYYY-MM-DD) from datetime string
            match = re.match(r"^(\d{4}-\d{2}-\d{2})", end_part)
            if match:
                return match.group(1)

        # For single dates, extract the date part
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", period.strip())
        if match:
            return match.group(1)

        # Fallback: return the original period if no date pattern found
        return period

    def process_quarterly_calculations(self) -> None:
        """Process quarterly financial calculations for all companies."""
        logger.info("Starting quarterly financial calculations...")

        try:
            self.quarterly_service.process_all_companies()
            logger.info("Quarterly financial calculations completed successfully")

        except Exception as e:
            logger.error(f"Error during quarterly calculations: {e}")
            raise

    def generate_period_report(self, company_cik: str, fiscal_year: int) -> Dict:
        """Generate period calculation report for a specific company and year."""
        return self.quarterly_service.generate_period_report(company_cik, fiscal_year)

    def _process_cashflow_statement_with_normalization(self, statement, filing) -> None:
        """Process cashflow statement with cumulative-to-individual normalization."""
        # For cashflow statements, we need to normalize cumulative quarterly data to individual quarters
        # This integrates the quarterly service logic directly into the main normalization

        # Build hierarchy data for cashflow
        hierarchy_data = self.hierarchy_manager.build_hierarchy_data(
            statement.financial_data
        )

        # Group concepts by their base name (without time periods)
        concepts_by_name = {}
        for item in hierarchy_data:
            concept_name = item.get("concept")
            if concept_name:
                if concept_name not in concepts_by_name:
                    concepts_by_name[concept_name] = []
                concepts_by_name[concept_name].append(item)

        # Process each concept across all time periods for normalization
        for concept_name, concept_items in concepts_by_name.items():
            self._process_cashflow_concept_normalization(
                statement, filing, concept_name, concept_items
            )

    def _process_cashflow_concept_normalization(
        self, statement, filing, concept_name: str, concept_items: list
    ) -> None:
        """Normalize a single cashflow concept across time periods."""
        # Extract all time periods and values for this concept
        all_periods = {}
        concept_item = concept_items[0]  # Use first item for concept metadata

        for item in concept_items:
            time_period_values = self._extract_time_period_values(item)
            all_periods.update(time_period_values)

        if not all_periods:
            return

        # Get or create the concept
        concept_id = self._get_or_create_concept(
            statement.company_cik,
            statement.statement_type,
            concept_item,
            filing.form_type,  # Pass form_type for repository selection
        )

        # Group periods by fiscal year and quarter vs annual
        periods_by_year = {}
        annual_periods = {}

        for period_key, value in all_periods.items():
            # Parse period to determine if it's quarterly or annual
            fiscal_year, quarter = self._parse_period_key(period_key)

            if quarter:  # Quarterly data
                if fiscal_year not in periods_by_year:
                    periods_by_year[fiscal_year] = {}
                periods_by_year[fiscal_year][quarter] = value
            else:  # Annual data
                annual_periods[fiscal_year] = value

        # Process each fiscal year
        for fiscal_year, quarterly_data in periods_by_year.items():
            annual_value = annual_periods.get(fiscal_year)

            # Normalize cumulative quarterly data to individual quarters
            individual_quarters = self._normalize_cashflow_quarters(
                quarterly_data, annual_value or 0.0, fiscal_year
            )

            # Save normalized individual quarterly values
            for quarter, individual_value in individual_quarters.items():
                # Create a normalized period key
                normalized_period_key = f"{fiscal_year}-Q{quarter}"

                # Create value record with normalized individual quarter value
                self._create_normalized_cashflow_value_record(
                    concept_id=concept_id,
                    statement=statement,
                    filing=filing,
                    fiscal_year=fiscal_year,
                    quarter=quarter,
                    value=individual_value,
                    is_calculated=True,  # Mark as calculated since it's normalized
                )

    def _normalize_cashflow_quarters(
        self, quarterly_data: dict, annual_value: float, fiscal_year: int
    ) -> dict:
        """Apply cashflow normalization logic: convert cumulative to individual quarters."""
        # quarterly_data format: {1: cumulative_q1, 2: cumulative_q2, 3: cumulative_q3, ...}
        individual_quarters = {}

        # Sort quarters to process in order
        available_quarters = sorted(quarterly_data.keys())

        # Q1: Use as-is (already individual quarter)
        if 1 in quarterly_data:
            individual_quarters[1] = quarterly_data[1]

        # Q2: Q2_individual = Q2_cumulative - Q1_individual
        if 2 in quarterly_data:
            q1_value = individual_quarters.get(1, 0)
            individual_quarters[2] = quarterly_data[2] - q1_value

        # Q3: Q3_individual = Q3_cumulative - (Q1_individual + Q2_individual)
        if 3 in quarterly_data:
            q1_value = individual_quarters.get(1, 0)
            q2_value = individual_quarters.get(2, 0)
            individual_quarters[3] = quarterly_data[3] - (q1_value + q2_value)

        return individual_quarters

    def _parse_period_key(self, period_key: str) -> tuple:
        """Parse period key to extract fiscal year and quarter."""
        # Period keys are typically like "2024-03-31", "2024-06-30", etc.
        # We need to map these to fiscal year and quarter

        try:
            from datetime import datetime

            # Extract date from period key
            date_str = period_key.split()[0] if " " in period_key else period_key
            period_date = datetime.strptime(date_str, "%Y-%m-%d")

            fiscal_year = period_date.year
            month = period_date.month

            # Map month to quarter (approximate)
            if month in [1, 2, 3]:
                quarter = 1
            elif month in [4, 5, 6]:
                quarter = 2
            elif month in [7, 8, 9]:
                quarter = 3
            elif month in [10, 11, 12]:
                quarter = 4
            else:
                quarter = None

            return fiscal_year, quarter

        except (ValueError, AttributeError):
            # If parsing fails, assume it's annual data
            try:
                # Try to extract just the year
                fiscal_year = int(period_key[:4])
                return fiscal_year, None
            except:
                logger.warning(f"Could not parse period key: {period_key}")
                return None, None

    def _create_normalized_cashflow_value_record(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        fiscal_year: int,
        quarter: int,
        value: float,
        is_calculated: bool = True,
    ) -> None:
        """Create a value record for normalized cashflow data - with sync behavior (only insert if not exists)."""
        from gotham.infrastructure.verification.sec_html_gate import (
            reject_unverified_value,
        )

        reject_unverified_value("Derived quarterly cash-flow value")
        # Create reporting period for the normalized quarter (canonical fields only)
        end_date = self._get_quarter_end_date(fiscal_year, quarter)
        reporting_period = {
            "fiscal_year": fiscal_year,
            "quarter": quarter,
            "period_date": end_date.strftime("%Y-%m-%d")
            if hasattr(end_date, "strftime")
            else str(end_date),
            "end_date": end_date,
        }

        # Get the appropriate value repository based on form_type
        value_repo = self._get_value_repo_by_form_type(filing.form_type)

        # Check if value already exists to implement sync behavior (only insert new data)
        existing_query = {
            "concept_id": concept_id,
            "cik": statement.company_cik,
            "statement_type": statement.statement_type,
            "form_type": filing.form_type,
            "reporting_period.fiscal_year": fiscal_year,
            "reporting_period.quarter": quarter,
            "calculated": is_calculated,
        }

        existing_value = value_repo.collection.find_one(existing_query)

        if existing_value:
            update_fields: Dict[str, Any] = {
                "value": value,
                "reporting_period": reporting_period,
                "calculated": is_calculated,
            }
            if filing.accession_number:
                update_fields["accession_number"] = filing.accession_number
            if filing.form_type:
                update_fields["form_type"] = filing.form_type
            if statement.statement_type:
                update_fields["statement_type"] = statement.statement_type

            existing_val = existing_value.get("value")
            try:
                val_differs = existing_val is None or abs(
                    float(existing_val) - float(value)
                ) > max(abs(float(value)) * 1e-6, 1.0)
            except (TypeError, ValueError):
                val_differs = existing_val != value

            if val_differs and existing_val is not None:
                update_fields["corrected_from"] = existing_val
                update_fields["corrected_at"] = datetime.utcnow()

            update_op: Dict[str, Any] = {"$set": update_fields}
            if "earning_data" in existing_value:
                update_op["$unset"] = {"earning_data": ""}

            value_repo.collection.update_one(
                {"_id": existing_value["_id"]},
                update_op,
            )
            logger.debug(
                f"Upserted normalized cashflow value for concept {concept_id}, Q{quarter} {fiscal_year}"
            )
            return

        from gotham.domain.statements.models import ValueDocument

        # KB-24 (D-116): no local ``datetime`` import here; it made the name
        # local to the whole function and broke the correction branch above.
        value_doc = ValueDocument(
            concept_id=concept_id,
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=filing.form_type,
            reporting_period=reporting_period,
            value=value,
            created_at=datetime.now(),
            accession_number=filing.accession_number,
        )

        # Add calculated field to distinguish normalized data
        value_doc_dict = value_doc.to_dict()
        value_doc_dict["calculated"] = is_calculated
        if filing.accession_number:
            value_doc_dict["accession_number"] = filing.accession_number

        # Insert the normalized value using the appropriate repository based on form_type
        value_repo.collection.insert_one(value_doc_dict)
        logger.debug(
            f"Inserted new normalized cashflow Q{quarter} {fiscal_year}: {concept_id}"
        )

    def _get_quarter_start_date(self, fiscal_year: int, quarter: int):
        """Get start date for a quarter."""
        from datetime import datetime

        # Standard calendar quarters
        quarter_starts = {
            1: (1, 1),  # Q1: Jan 1
            2: (4, 1),  # Q2: Apr 1
            3: (7, 1),  # Q3: Jul 1
            4: (10, 1),  # Q4: Oct 1
        }

        month, day = quarter_starts.get(quarter, (1, 1))
        return datetime(fiscal_year, month, day)

    def _get_quarter_end_date(self, fiscal_year: int, quarter: int):
        """Get end date for a quarter."""
        from datetime import datetime
        import calendar

        # Standard calendar quarters
        quarter_ends = {
            1: (3, 31),  # Q1: Mar 31
            2: (6, 30),  # Q2: Jun 30
            3: (9, 30),  # Q3: Sep 30
            4: (12, 31),  # Q4: Dec 31
        }

        month, day = quarter_ends.get(quarter, (12, 31))
        return datetime(fiscal_year, month, day)

    def _process_dimensional_data_enhanced(
        self,
        concept_id: ObjectId,
        statement,
        filing,
        item: dict,
        dimensional_concept_mapping: Dict[tuple, ObjectId],
        replace_existing: bool = False,
        allow_new_concepts: bool = True,
        concept_mapping: Optional[Dict[str, ObjectId]] = None,
        only_if_restated: bool = False,
    ) -> None:
        """Process dimensional values using pre-created dimensional concepts."""
        if "dimensional_facts" not in item:
            return

        dimensional_facts = item["dimensional_facts"]
        if not isinstance(dimensional_facts, list):
            logger.warning(
                f"Dimensional facts is not a list for concept {item['concept']}"
            )
            return

        logger.debug(
            f"Processing dimensional values for {len(dimensional_facts)} dimensional concepts for concept {item['concept']}"
        )

        processed_dimensional_count = 0
        processed_metadata_count = 0

        for dimension_data in dimensional_facts:
            if not isinstance(dimension_data, dict):
                logger.debug(f"Skipping non-dict dimensional data: {dimension_data}")
                continue

            # Check if this is a metadata-only dimensional fact (like {"decimals": "-6"})
            has_dimensions = bool(
                dimension_data.get("dimensions")
                or dimension_data.get("dimension_details")
            )
            has_value = "value" in dimension_data

            if not has_dimensions and not has_value:
                # This is a metadata-only fact (like {"decimals": "-6"})
                # This metadata will be preserved with the parent concept via _extract_metadata_from_dimensional_facts
                metadata_fields = {
                    k: v
                    for k, v in dimension_data.items()
                    if k not in ["dimensions", "dimension_details", "value"]
                }
                if metadata_fields:
                    logger.debug(
                        f"Found metadata-only dimensional fact for {item['concept']} (will be preserved with parent): {metadata_fields}"
                    )
                    processed_metadata_count += 1
                continue

            # Process dimensional facts that have dimensions (with or without values)
            try:
                # Determine segment info to find the pre-created dimensional concept
                segment_type, concept = self._determine_segment_info(dimension_data)

                # Skip if we couldn't determine meaningful segment info
                if segment_type == "unknown" and concept == "unknown":
                    logger.debug(
                        f"Skipping dimensional fact with unknown segment info: {dimension_data}"
                    )
                    continue

                true_parent = dimension_data.get("concept_name", item["concept"])
                dimensional_concept_id = dimensional_concept_mapping.get(
                    (item["concept"], concept)
                ) or dimensional_concept_mapping.get((true_parent, concept))

                # Dynamic fallback: ensure all segmentation data across all companies is captured
                if not dimensional_concept_id and allow_new_concepts:
                    cmap = concept_mapping or {}
                    parent_id = (
                        cmap.get(true_parent) or cmap.get(item["concept"]) or concept_id
                    )
                    if parent_id:
                        try:
                            dimensional_concept_id = (
                                self._get_or_create_dimensional_concept(
                                    concept_id=parent_id,
                                    company_cik=statement.company_cik,
                                    statement_type=statement.statement_type,
                                    dimension_data=dimension_data,
                                    form_type=filing.form_type,
                                    allow_create=allow_new_concepts,
                                )
                            )
                            if dimensional_concept_id:
                                dimensional_concept_mapping[
                                    (item["concept"], concept)
                                ] = dimensional_concept_id
                                dimensional_concept_mapping[(true_parent, concept)] = (
                                    dimensional_concept_id
                                )
                        except Exception as e:
                            logger.warning(
                                f"Error dynamically creating dimensional concept {concept} for {item['concept']}: {e}"
                            )

                if dimensional_concept_id:
                    # Only create value record if there's an actual value
                    if has_value:
                        # Create dimensional value record linking to pre-created concept
                        self._create_dimensional_value_record(
                            dimensional_concept_id=dimensional_concept_id,
                            statement=statement,
                            filing=filing,
                            dimension_data=dimension_data,
                            replace_existing=replace_existing,
                            only_if_restated=only_if_restated,
                        )
                        processed_dimensional_count += 1
                    else:
                        # Log that we found dimensional metadata without value
                        metadata_fields = [
                            k
                            for k in dimension_data.keys()
                            if k not in ["dimensions", "dimension_details", "value"]
                        ]
                        if metadata_fields:
                            logger.debug(
                                f"Found dimensional metadata without value for {item['concept']} -> {concept}: {metadata_fields}"
                            )
                        processed_dimensional_count += 1
                else:
                    logger.warning(
                        f"Dimensional concept could not be resolved for {item['concept']} -> {concept}"
                    )
            except Exception as e:
                logger.warning(
                    f"Error processing dimensional data for {item['concept']}: {e}"
                )

        # Validate that no facts were lost
        self._validate_no_fact_loss(
            item, processed_dimensional_count, processed_metadata_count
        )

    def _process_dimensional_data(
        self, concept_id: ObjectId, statement, filing, item: dict
    ) -> None:
        """Process dimensional breakdown data for a concept."""
        if "dimensional_facts" not in item:
            return

        dimensional_facts = item["dimensional_facts"]
        if not isinstance(dimensional_facts, list):
            logger.warning(
                f"Dimensional facts is not a list for concept {item['concept']}"
            )
            return

        logger.debug(
            f"Processing {len(dimensional_facts)} dimensional facts for concept {item['concept']}"
        )

        for dimension_data in dimensional_facts:
            if not isinstance(dimension_data, dict):
                logger.warning(
                    f"Invalid dimensional data structure (not dict): {dimension_data}"
                )
                continue

            # Only process if there's a value (skip metadata-only dimensional facts in legacy mode)
            if "value" not in dimension_data:
                logger.debug(
                    f"Skipping dimensional data without value in legacy mode: {dimension_data}"
                )
                continue

            # Get or create dimensional concept
            dimensional_concept_id = self._get_or_create_dimensional_concept(
                concept_id=concept_id,
                company_cik=statement.company_cik,
                statement_type=statement.statement_type,
                dimension_data=dimension_data,
            )

            # Create dimensional value record
            self._create_dimensional_value_record(
                dimensional_concept_id=dimensional_concept_id,
                statement=statement,
                filing=filing,
                dimension_data=dimension_data,
            )

    def _get_or_create_dimensional_concept(
        self,
        concept_id: ObjectId,
        company_cik: str,
        statement_type: str,
        dimension_data: dict,
        form_type: str = "10-K",
        assigned_path: Optional[str] = None,
        assigned_order_key: Optional[str] = None,
        parent_header: Optional[str] = None,
        alias_target: Optional[str] = None,
        allow_create: bool = True,
    ) -> Optional[ObjectId]:
        """
        Get existing dimensional concept or create new one using the appropriate repository based on form type.
        Always prioritizes existing concepts to avoid duplicates.

        SYNC BEHAVIOR FOR REPROCESSING:
        - If dimensional concept exists: REUSE IT (preserve existing, update path/order_key if assigned)
        - If dimensional concept doesn't exist: CREATE IT

        This ensures dimensional concepts follow the same sync pattern as regular concepts.
        """
        # Determine segment type and identifier
        segment_type, concept = self._determine_segment_info(dimension_data)
        _signature = _dim_sig(
            dimension_data.get("dimensions"), dimension_data.get("dimension_details")
        )

        # Create cache key for dimensional concepts with form type, parent concept ID,
        # parent_header, AND dimension_signature so multi-axis slices (e.g.
        # GoogleServicesMember + GoogleSearchAndOtherMember) never collide in cache
        # with single-axis slices (GoogleServicesMember alone).
        dimensional_key = ConceptKey(
            company_cik,
            statement_type,
            f"dim_{concept}_{concept_id}_{parent_header or ''}_{_signature}",
        )
        cache_key = (dimensional_key, form_type)

        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Check cache first
        if cache_key in self.concept_cache:
            logger.debug(f"Found dimensional concept in cache: {concept}")
            return self.concept_cache[cache_key]

        incoming_label = dimension_data.get("label")
        existing = None
        if alias_target:
            alias_q: Dict[str, Any] = {
                "cik": company_cik,
                "statement_type": statement_type,
                "dimension_concept": True,
                "$or": [{"concept": alias_target}, {"aliases": alias_target}],
            }
            if concept_id:
                alias_q["concept_id"] = concept_id
            if parent_header:
                alias_q["parent_header"] = parent_header
            existing = concept_repo.collection.find_one(alias_q)
            if not existing and concept_id:
                alias_q.pop("parent_header", None)
                existing = concept_repo.collection.find_one(alias_q)

        parent_doc = (
            concept_repo.collection.find_one({"_id": concept_id}, {"path": 1})
            if concept_id
            else None
        )
        parent_path = str((parent_doc or {}).get("path") or "").strip()
        valid_parent_prefix = (
            f"{parent_path}."
            if parent_path and not is_polluted_path(parent_path)
            else None
        )

        if not existing:
            existing = concept_repo.find_dimensional_existing(
                company_cik,
                statement_type,
                segment_type,
                concept,
                concept_id,
                dimension_signature=_signature,
                parent_header=parent_header,
                label=incoming_label,
            )
        if (
            existing
            and valid_parent_prefix
            and existing.get("path")
            and not str(existing.get("path")).startswith(valid_parent_prefix)
        ):
            # Legacy safety guard: never allow a parent (e.g. 017.005 CostsAndExpenses)
            # to write into a dimensional row placed under a different branch (e.g. 001.001 Revenues).
            existing = None

        parent_concept_name = dimension_data.get("concept_name")
        semantic_candidates = []
        candidate_finder = getattr(
            concept_repo, "find_dimensional_candidates_by_parent_name", None
        )
        if parent_concept_name and callable(candidate_finder):
            semantic_candidates = list(
                candidate_finder(
                    company_cik,
                    statement_type,
                    concept,
                    parent_concept_name,
                    _signature,
                    parent_header=parent_header,
                    label=incoming_label,
                )
                or []
            )
            if semantic_candidates and valid_parent_prefix:
                semantic_candidates = [
                    row
                    for row in semantic_candidates
                    if not row.get("path")
                    or str(row.get("path")).startswith(valid_parent_prefix)
                ]

        if semantic_candidates:
            candidate_ids = {row.get("_id") for row in semantic_candidates}
            if not existing or existing.get("_id") not in candidate_ids:
                same_placement = [
                    row
                    for row in semantic_candidates
                    if assigned_path
                    and row.get("path") == assigned_path
                    and (
                        not assigned_order_key
                        or row.get("order_key") == assigned_order_key
                    )
                ]
                if len(same_placement) == 1:
                    existing = same_placement[0]
                else:
                    # Prefer a stable, older ID when a stale parent reference
                    # left multiple identical rows. If the strict current-parent
                    # lookup succeeded, its result remains authoritative.
                    existing = min(
                        semantic_candidates,
                        key=lambda row: (
                            getattr(
                                getattr(row.get("_id"), "generation_time", None),
                                "timestamp",
                                lambda: float("inf"),
                            )(),
                            str(row.get("_id")),
                        ),
                    )
            # Only unplaced or polluted rows with matching label can be treated as duplicate
            duplicates = [
                row
                for row in semantic_candidates
                if row.get("_id") != existing.get("_id")
                and not is_polluted_path(row.get("path"))
                and row.get("path") in (None, "", "404", "555", existing.get("path"))
                and clean_label(row.get("label")) == clean_label(existing.get("label"))
            ]
            if duplicates and allow_create:
                self._coalesce_dimensional_concept_rows(
                    concept_repo,
                    self._get_value_repo_by_form_type(form_type),
                    existing["_id"],
                    duplicates,
                    company_cik,
                )

        if existing:
            dimensional_concept_id = existing["_id"]
            if not allow_create:
                # Freeze stored dimensional concept completely when --no-new-concept is active.
                self.concept_cache[cache_key] = dimensional_concept_id
                return dimensional_concept_id
            logger.debug(
                f"Reusing existing dimensional concept: {concept} (ID: {dimensional_concept_id})"
            )
            # If found, update the segment_type if it was determined differently this time
            if existing.get("segment_type") != segment_type:
                logger.debug(
                    f"Dimensional concept {concept} found with different segment_type: "
                    f"existing={existing.get('segment_type')}, determined={segment_type}. Using existing."
                )
            updates = {}
            is_stored_winner_alias = bool(
                alias_target or concept in (existing.get("aliases") or [])
            )
            if existing.get("concept") != concept:
                if is_stored_winner_alias:
                    # Stored concept is the newer surviving tag; record incoming older tag in aliases
                    concept_repo.collection.update_one(
                        {"_id": dimensional_concept_id},
                        {"$addToSet": {"aliases": concept}},
                    )
                else:
                    updates["concept"] = concept
                    old_concept = existing.get("concept")
                    if old_concept:
                        concept_repo.collection.update_one(
                            {"_id": dimensional_concept_id},
                            {"$addToSet": {"aliases": old_concept}},
                        )
            # Update label when merging / reusing (keep stored winner's label if incoming is older alias)
            cleaned_incoming_label = clean_label(dimension_data.get("label"))
            cleaned_existing_label = clean_label(existing.get("label"))
            if (
                not is_stored_winner_alias
                and cleaned_incoming_label
                and cleaned_incoming_label != existing.get("label")
            ):
                updates["label"] = cleaned_incoming_label
            elif cleaned_existing_label and cleaned_existing_label != existing.get(
                "label"
            ):
                updates["label"] = cleaned_existing_label

            # Completely ignore 404/555 dimensional concepts: never change path/order_key/hide.
            if is_polluted_path(existing.get("path")):
                return existing["_id"]

            # When merging or reusing any concept, KEEP existing path and order_key AS IS!
            # Only set path/order_key if existing had NONE (unplaced legacy concept).
            if (
                not existing.get("path")
                and assigned_path
                and not is_polluted_path(assigned_path)
            ):
                updates["path"] = assigned_path
                updates["hierarchy_level"] = len(assigned_path.split(".")) - 1
                updates["level"] = updates["hierarchy_level"]
            if not existing.get("order_key") and assigned_order_key:
                updates["order_key"] = assigned_order_key
            # Parent ObjectIds can change when a parent concept is promoted or
            # repaired. Keep this member attached to the current parent while
            # preserving its dimensional concept ID across filings.
            parent_doc = concept_repo.collection.find_one(
                {"_id": concept_id}, {"concept": 1, "path": 1}
            )
            parent_fields = parent_doc if isinstance(parent_doc, dict) else {}
            current_parent_name = parent_fields.get("concept") or parent_concept_name
            if existing.get("concept_id") != concept_id:
                updates["concept_id"] = concept_id
            if (
                current_parent_name
                and existing.get("concept_name") != current_parent_name
            ):
                updates["concept_name"] = current_parent_name
            if (
                current_parent_name
                and existing.get("parent_concept") != current_parent_name
            ):
                updates["parent_concept"] = current_parent_name
            if (
                parent_fields.get("path")
                and existing.get("parent_path") != parent_fields["path"]
            ):
                updates["parent_path"] = parent_fields["path"]
            if existing.get("dimension_signature") != _signature:
                updates["dimension_signature"] = _signature
            # Refresh the canonical row key when the parent id has changed.
            updates["row_key"] = row_key_str(
                {
                    "cik": company_cik,
                    "form_type": form_type,
                    "statement_type": statement_type,
                    "period": dimension_data.get("period"),
                    "concept": concept,
                    "concept_id": concept_id,
                    "concept_name": current_parent_name,
                    "dimensions": dimension_data.get("dimensions"),
                    "dimension_details": dimension_data.get("dimension_details"),
                }
            )
            # Persist parent_header if provided (so future lookups can distinguish
            # members under different grouping headers).
            if parent_header and not existing.get("parent_header"):
                updates["parent_header"] = parent_header
            if updates:
                concept_repo.collection.update_one(
                    {"_id": dimensional_concept_id}, {"$set": updates}
                )
        else:
            if not allow_create:
                logger.debug(
                    f"no-new-concept: skipping unstored dimensional concept {concept} "
                    f"for {company_cik} {statement_type}"
                )
                return None
            # Only create new dimensional concept if it doesn't exist
            logger.debug(f"Creating new dimensional concept: {concept}")
            dimensional_concept_id = self._create_dimensional_concept(
                concept_id,
                company_cik,
                statement_type,
                dimension_data,
                segment_type,
                concept,
                form_type,
                assigned_path=assigned_path,
                assigned_order_key=assigned_order_key,
                parent_header=parent_header,
            )

        # Cache the result
        self.concept_cache[cache_key] = dimensional_concept_id
        return dimensional_concept_id

    def _coalesce_dimensional_concept_rows(
        self,
        concept_repo: "ConceptRepository",
        value_repo: "ValueRepository",
        winner_id: ObjectId,
        duplicate_rows: list[dict],
        company_cik: str,
    ) -> None:
        """Merge stale-parent copies into the canonical dimensional row.

        Candidates have already been matched on company, statement, member,
        semantic parent name, grouping header, and recomputed dimension slice.
        Move their value history before deleting duplicate concept documents;
        same-period collisions keep the winner's value, matching the existing
        concept-promotion policy.
        """
        values = value_repo.collection
        moved = dropped = removed_rows = 0
        winner_doc = concept_repo.collection.find_one({"_id": winner_id})
        winner_label = clean_label((winner_doc or {}).get("label"))
        for duplicate in duplicate_rows:
            duplicate_id = duplicate.get("_id")
            if not duplicate_id or duplicate_id == winner_id:
                continue
            dup_path = duplicate.get("path")
            # Hard refusal: Placed concepts are structural hierarchy rows and must NEVER be deleted or coalesced!
            if not is_polluted_path(dup_path) and dup_path not in (
                None,
                "",
                "404",
                "555",
            ):
                logger.warning(
                    "Refusing to coalesce placed concept %s (path %s, label %r) into %s",
                    duplicate_id,
                    dup_path,
                    duplicate.get("label"),
                    winner_id,
                )
                continue
            dup_label = clean_label(duplicate.get("label"))
            if winner_label and dup_label and winner_label != dup_label:
                logger.warning(
                    "Refusing to coalesce concept %s (label %r) into %s (label %r): labels differ",
                    duplicate_id,
                    duplicate.get("label"),
                    winner_id,
                    (winner_doc or {}).get("label"),
                )
                continue
            old_values = list(
                values.find(
                    {
                        "$or": [
                            {"dimensional_concept_id": duplicate_id},
                            {"concept_id": duplicate_id},
                        ],
                    }
                )
            )
            for value in old_values:
                reporting_period = value.get("reporting_period") or {}
                collision_query = {
                    "cik": value.get("cik") or company_cik,
                    "$or": [
                        {"concept_id": winner_id},
                        {"dimensional_concept_id": winner_id},
                    ],
                }
                if reporting_period.get("fiscal_year") is not None:
                    collision_query["reporting_period.fiscal_year"] = reporting_period[
                        "fiscal_year"
                    ]
                if reporting_period.get("quarter") is not None:
                    collision_query["reporting_period.quarter"] = reporting_period[
                        "quarter"
                    ]
                collision = (
                    values.find_one(collision_query)
                    if reporting_period.get("fiscal_year") is not None
                    else None
                )
                if collision and collision.get("_id") != value.get("_id"):
                    values.delete_one({"_id": value["_id"]})
                    dropped += 1
                else:
                    try:
                        values.update_one(
                            {"_id": value["_id"]},
                            {
                                "$set": {
                                    "concept_id": winner_id,
                                },
                                "$unset": {
                                    "dimensional_concept_id": "",
                                },
                            },
                        )
                        moved += 1
                    except DuplicateKeyError:
                        values.delete_one({"_id": value["_id"]})
                        dropped += 1

            # Safety check: do NOT delete if any value still references duplicate_id
            count_fn = getattr(values, "count_documents", None)
            remaining_vals = (
                count_fn(
                    {
                        "$or": [
                            {"concept_id": duplicate_id},
                            {"dimensional_concept_id": duplicate_id},
                        ]
                    }
                )
                if callable(count_fn)
                else 0
            )
            if isinstance(remaining_vals, int) and remaining_vals > 0:
                logger.error(
                    "Refusing to delete concept %s because %s value(s) still point to it!",
                    duplicate_id,
                    remaining_vals,
                )
            else:
                deleted = concept_repo.collection.delete_one({"_id": duplicate_id})
                removed_rows += bool(getattr(deleted, "deleted_count", 0))

        if removed_rows:
            logger.warning(
                "Coalesced %s duplicate dimensional row(s) for CIK %s into %s "
                "(moved %s values, dropped %s same-period duplicate values)",
                removed_rows,
                company_cik,
                winner_id,
                moved,
                dropped,
            )

    def _extract_all_dimensional_concepts(
        self, financial_data: list
    ) -> tuple[
        Set[DimensionalConceptInfo], Dict[DimensionalConceptInfo, Dict[str, Any]]
    ]:
        """Extract all dimensional concepts from financial data, regardless of values."""
        dimensional_concepts = set()
        dimension_data_map = {}

        for item in financial_data:
            if "dimensional_facts" not in item:
                continue

            dimensional_facts = item["dimensional_facts"]
            if not isinstance(dimensional_facts, list):
                continue

            for dimension_data in dimensional_facts:
                if not isinstance(dimension_data, dict):
                    continue

                # Skip metadata-only dimensional facts (like {"decimals": "-6"})
                has_dimensions = bool(
                    dimension_data.get("dimensions")
                    or dimension_data.get("dimension_details")
                )
                if not has_dimensions:
                    logger.debug(
                        f"Skipping metadata-only dimensional fact during concept extraction: {dimension_data}"
                    )
                    continue

                try:
                    # Extract dimensional concept info
                    segment_type, concept = self._determine_segment_info(dimension_data)

                    # Skip if we couldn't determine meaningful segment info
                    if segment_type == "unknown" and concept == "unknown":
                        logger.debug(
                            f"Skipping dimensional fact with unknown segment info during concept extraction: {dimension_data}"
                        )
                        continue

                    # CRITICAL FIX: Use concept_name from dimensional fact itself as the true parent
                    # This ensures dimensional concepts are assigned to their semantically correct parent,
                    # not just whatever array they happen to be stored in
                    true_parent_concept = dimension_data.get(
                        "concept_name", item["concept"]
                    )

                    # Log when we find a mismatch (indicates potential data quality issue)
                    if true_parent_concept != item["concept"]:
                        logger.debug(
                            f"Dimensional fact parent mismatch: array container='{item['concept']}', "
                            f"concept_name='{true_parent_concept}' - using concept_name as true parent"
                        )

                    dimension_data["_container_concept"] = item["concept"]
                    dim_info = DimensionalConceptInfo(
                        parent_concept=true_parent_concept,  # Use the explicit parent from concept_name
                        segment_type=segment_type,
                        concept=concept,
                    )
                    dimensional_concepts.add(dim_info)
                    dimension_data_map[dim_info] = dimension_data
                except Exception as e:
                    logger.warning(
                        f"Error extracting dimensional concept from {dimension_data}: {e}"
                    )
                    continue

        logger.info(
            f"Extracted {len(dimensional_concepts)} unique dimensional concepts from financial data"
        )
        return dimensional_concepts, dimension_data_map

    def _determine_segment_info(self, dimension_data: dict) -> tuple[str, str]:
        """Determine segment type and identifier from dimensional data."""
        # Get dimensions and dimension_details from the new structure
        dimensions = dimension_data.get("dimensions", {})
        dimension_details = dimension_data.get("dimension_details", {})

        # If no dimensions, fall back to legacy structure
        if not dimensions:
            return self._determine_segment_info_legacy(dimension_data)

        # Helper function to get qualified member name from dimension_details
        def get_qualified_member_name(axis_name: str, member_name: str) -> str:
            """Get the qualified member name from dimension_details, fallback to member_name."""
            if axis_name in dimension_details:
                details = dimension_details[axis_name]
                member_qname = details.get("member_qname")
                if member_qname:
                    return member_qname
            return member_name

        # Filter out metadata axes to get meaningful dimensions
        meaningful_dimensions = {
            k: v for k, v in dimensions.items() if k != "explicitMember"
        }

        # Skip aggregate/total-segment members that duplicate the consolidated value.
        # e.g. nflx:ReportableSegmentMember, srt:OperatingSegmentsMember (alone),
        # AllSegmentsMember.  These are "we only have one segment" or "sum of all segments"
        # declarations that equal the parent line-item value exactly.
        # Reconciling/elimination members (MaterialReconcilingItemsMember, EliminationsMember)
        # are internal accounting adjustments, not real segment breakdowns.
        _AGGREGATE_MEMBER_SUFFIXES = (
            "reportablesegmentmember",  # *ReportableSegmentMember - total of all reportable segs
            "reportablesegmentsmember",  # plural variant
            "allsegmentsmember",  # *AllSegmentsMember - all segments combined
            "operatingsegmentsmember",  # srt:OperatingSegmentsMember when used as sole member
            "materialsreconcilingitemsmember",  # srt:MaterialReconcilingItemsMember
            "materialreconcilingitemsmember",
            "eliminationsmember",  # srt:EliminationsMember
            "intersegmenteliminationmember",  # us-gaap:IntersegmentEliminationMember
            "intersubsegmenteliminationsmember",
        )
        all_member_values = [
            v for v in meaningful_dimensions.values() if isinstance(v, str)
        ]
        if all_member_values and all(
            any(v.lower().endswith(sfx) for sfx in _AGGREGATE_MEMBER_SUFFIXES)
            for v in all_member_values
        ):
            return "unknown", "unknown"

        # Prioritized mapping of axis types based on actual data patterns
        segment_type = None
        concept = None
        primary_axis = None
        primary_member = None

        # Priority 1: Product/Service segments (most specific operational breakdown)
        for axis_name, member_name in meaningful_dimensions.items():
            axis_lower = axis_name.lower()
            if "product" in axis_lower or "service" in axis_lower:
                segment_type = "product_service"
                concept = get_qualified_member_name(axis_name, member_name)
                primary_axis = axis_name
                primary_member = concept
                break

        # Priority 2: Cash/Securities/Investment schedule breakdowns
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if (
                    (
                        "scheduleof" in axis_lower
                        and ("cash" in axis_lower or "securities" in axis_lower)
                    )
                    or "investmenttype" in axis_lower
                    or "fairvaluebyfairvaluehierarchylevel" in axis_lower
                ):
                    if "investmenttype" in axis_lower:
                        segment_type = "investment_type"
                    elif "fairvalue" in axis_lower:
                        segment_type = "fair_value_level"
                    else:
                        segment_type = "cash_securities_schedule"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 3: Geographic segments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementgeographical" in axis_lower or "geographic" in axis_lower:
                    segment_type = "geographic_segment"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 4: Business segments (container segments)
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementbusinesssegments" in axis_lower:
                    segment_type = "business_segment"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 5: Equity/Comprehensive income components
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "statementequitycomponents" in axis_lower:
                    segment_type = "equity_component"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break
                elif "reclassificationoutofaccumulated" in axis_lower:
                    segment_type = "comprehensive_income"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 6: Derivative/Risk instruments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "derivativeinstrumentrisk" in axis_lower:
                    segment_type = "derivative_risk"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 7: Nature of expense
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "natureofexpense" in axis_lower:
                    segment_type = "expense_nature"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 8: Typed date dimensions
        if not segment_type:
            import re as _re

            _DATE_RE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")
            for axis_name, member_name in meaningful_dimensions.items():
                if _DATE_RE.match(str(member_name)):
                    axis_lower = axis_name.lower()
                    if (
                        "revenueremainingperformanceobligation" in axis_lower
                        or "performanceobligation" in axis_lower
                    ):
                        segment_type = "performance_obligation"
                        concept = f"us-gaap:RevenueRemainingPerformanceObligation_{member_name}"
                    else:
                        axis_clean = axis_name.replace("Axis", "").lower()
                        segment_type = (
                            f"typed_date_{axis_clean}" if axis_clean else "typed_date"
                        )
                        concept = (
                            f"{axis_clean}_{member_name}" if axis_clean else member_name
                        )
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Priority 9: Consolidation segments
        if not segment_type:
            for axis_name, member_name in meaningful_dimensions.items():
                axis_lower = axis_name.lower()
                if "consolidationitems" in axis_lower:
                    segment_type = "consolidation"
                    concept = get_qualified_member_name(axis_name, member_name)
                    primary_axis = axis_name
                    primary_member = concept
                    break

        # Fallback: use a deterministic primary dimension and derive a descriptive
        # segment type from its axis.
        def _primary_dimension_key(axis_name: str) -> tuple:
            lowered = str(axis_name).lower()
            return (
                0 if "product" in lowered or "service" in lowered else 1,
                0
                if "cash" in lowered or "securit" in lowered or "investment" in lowered
                else 1,
                0 if "geograph" in lowered else 1,
                0 if "segment" in lowered else 1,
                lowered,
            )

        if not segment_type and meaningful_dimensions:
            first_axis, first_member = sorted(
                meaningful_dimensions.items(),
                key=lambda kv: _primary_dimension_key(kv[0]),
            )[0]

            # Create segment type from axis name
            axis_clean = first_axis.replace("Axis", "").lower()
            for prefix in ["statementof", "scheduleof", "us_gaap_", "usgaap"]:
                axis_clean = axis_clean.replace(prefix, "")

            segment_type = axis_clean if axis_clean else "dimensional"
            concept = get_qualified_member_name(first_axis, first_member)
            primary_axis = first_axis
            primary_member = concept

        # Never synthesize composite concepts with '_' (e.g. 'A_B').
        # Concepts must remain clean, authentic single XBRL members.
        # The full multi-dimensional slice is preserved in dimension_signature.

        # Don't clean up concept name - preserve the qualified names with namespaces
        # The qualified names are needed to match existing dimensional concepts in the database

        # Ensure we have valid values
        if not segment_type:
            segment_type = "unknown"
        if not concept:
            concept = "unknown"

        # Legacy fallback for old structure compatibility
        if segment_type == "unknown":
            return self._determine_segment_info_legacy(dimension_data)

        return str(segment_type), str(concept)

    def _determine_segment_info_legacy(self, dimension_data: dict) -> tuple[str, str]:
        """Handle legacy dimension data structure."""
        segment_type = "unknown"
        concept = "unknown"

        if "consolidation_id" in dimension_data or "segment_id" in dimension_data:
            segment_type = "business"
            concept = (
                dimension_data.get("consolidation_id")
                or dimension_data.get("segment_id")
                or "unknown"
            )
        elif "product_id" in dimension_data:
            segment_type = "product_service"
            concept = dimension_data["product_id"] or "unknown"
        elif dimension_data.get("segment_type") and "concept" in dimension_data:
            segment_type = dimension_data["segment_type"]
            concept = dimension_data["concept"]
        elif dimension_data.get("segment_type"):
            segment_type = dimension_data["segment_type"]
            concept = dimension_data.get("concept", "unknown")

        return str(segment_type), str(concept)

    def _create_dimensional_concept(
        self,
        concept_id: ObjectId,
        company_cik: str,
        statement_type: str,
        dimension_data: dict,
        segment_type: str,
        concept: str,
        form_type: str = "10-K",
        assigned_path: Optional[str] = None,
        assigned_order_key: Optional[str] = None,
        parent_header: Optional[str] = None,
    ) -> ObjectId:
        """Create a new dimensional concept document using the appropriate repository based on form type."""
        # Get the appropriate concept repository based on form type
        concept_repo = self._get_concept_repo_by_form_type(form_type)

        # Get parent concept to fetch its path
        parent_concept = concept_repo.collection.find_one({"_id": concept_id})
        parent_concept_path = parent_concept.get("path", "") if parent_concept else ""

        # The hierarchy agent owns placement.  Use ONLY the agent-provided
        # path/order_key — never invent one deterministically.  An unresolved
        # member is left unplaced (None); the agent's check_hierarchy() critic
        # reports it so it is fixed before finalize.
        path = assigned_path
        order_key = assigned_order_key

        # Create base dimensional concept document using ConceptDocument with dimension_concept=True
        dimensional_concept_doc = ConceptDocument(
            company_cik=company_cik,
            statement_type=statement_type,
            concept=concept,
            form_type=form_type,  # Add form_type to dimensional concepts
            path=path,
            order_key=order_key,
            dimension_concept=True,
            concept_id=concept_id,  # Store parent concept ID (use correct field name in ConceptDocument)
            segment_type=segment_type,
        )

        # Extract member_label as label and member_qname as concept from source database
        dimension_details = dimension_data.get("dimension_details", {})

        # For multi-axis facts (e.g. ConsolidationItemsAxis + StatementBusinessSegmentsAxis),
        # the `concept` parameter was already correctly identified by _determine_segment_info
        # as the semantically meaningful member (e.g. aapl:AmericasSegmentMember).
        # We must find the axis whose member_qname MATCHES `concept` so we use the right label,
        # rather than blindly taking the first axis (which may be a consolidation/wrapper axis).
        def _find_primary_axis_details() -> dict:
            """Return the dimension_details entry whose member_qname matches `concept` (or the last component of a composite concept)."""
            target_members = [concept]
            if "_" in concept:
                target_members.append(concept.split("_")[-1])
            for target in target_members:
                for _ax, _details in dimension_details.items():
                    if (
                        isinstance(_details, dict)
                        and _details.get("member_qname") == target
                    ):
                        return _details
            # Fallback: return first axis details that has a member_qname
            for _ax, _details in dimension_details.items():
                if isinstance(_details, dict) and "member_qname" in _details:
                    return _details
            return {}

        primary_axis_details = _find_primary_axis_details()

        # Use label from the primary (semantically correct) axis
        if primary_axis_details.get("member_label"):
            dimensional_concept_doc.label = primary_axis_details["member_label"]
        elif primary_axis_details.get("member_local_name"):
            dimensional_concept_doc.label = primary_axis_details["member_local_name"]
        elif "fact_label" in dimension_data:
            dimensional_concept_doc.label = dimension_data["fact_label"]
        elif "label" in dimension_data:
            dimensional_concept_doc.label = dimension_data["label"]

        # For typed-date concepts the member has no label at all; build one from
        # the fact label (e.g. "Revenue, Remaining Performance Obligation, Percentage")
        # and the date qualifier so the UI shows something meaningful.
        if not dimensional_concept_doc.label:
            import re as _re2

            _date_match = _re2.search(
                r"(\d{4}-\d{2}-\d{2})$", dimensional_concept_doc.concept or ""
            )
            if _date_match:
                date_str = _date_match.group(1)
                base_label = (
                    dimension_data.get("fact_label")
                    or dimension_data.get("label")
                    or "Revenue Remaining Performance Obligation"
                )
                dimensional_concept_doc.label = f"{base_label} ({date_str})"

        # The `concept` parameter is already correct — do NOT overwrite it from dimension_details,
        # which would pick the wrong axis for dual-axis facts (regression fix).

        # Labels come straight from the taxonomy linkbase and carry XBRL
        # presentation tags ("Rest Of World [Member]", "Rest of Asia Pacific
        # Segment [Member]").  Clean them before the row is written.
        if not dimensional_concept_doc.label and concept:
            import re as _re3

            local_name = str(concept).split(":")[-1]
            if local_name.endswith("Member"):
                local_name = local_name[:-6]
            dimensional_concept_doc.label = _re3.sub(
                r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])",
                " ",
                local_name,
            ).strip()
        if dimensional_concept_doc.label:
            dimensional_concept_doc.label = clean_label(dimensional_concept_doc.label)

        # Store new dimensional data fields
        dimensional_fields = {
            "context_id": dimension_data.get("context_id"),
            "unit_id": dimension_data.get("unit_id"),
            "period": dimension_data.get("period"),
            "concept_name": dimension_data.get("concept_name"),
            "fact_label": dimension_data.get("fact_label"),
            "dimensions": dimension_data.get("dimensions"),
            "dimension_details": dimension_data.get("dimension_details"),
        }

        # Set only non-null new fields
        for field_name, field_value in dimensional_fields.items():
            if field_value is not None:
                setattr(dimensional_concept_doc, field_name, field_value)

        # Parent linkage + canonical identity.  The member name alone cannot
        # identify this row (the same member is a child of Revenues and of
        # CostOfRevenue), so stamp the parent and the full identity here — the
        # hierarchy layer reads both back and must never have to guess a parent
        # from the concept name.
        dimensional_concept_doc.parent_concept = (
            parent_concept.get("concept") if parent_concept else None
        ) or dimension_data.get("concept_name")
        dimensional_concept_doc.parent_path = parent_concept_path or None
        # Stamp parent_header so dim members under custom grouping headers
        # are identifiable as distinct from bare members under the same parent.
        if parent_header:
            dimensional_concept_doc.parent_header = parent_header
        dimensional_concept_doc.dimension_signature = _dim_sig(
            dimension_data.get("dimensions"), dimension_data.get("dimension_details")
        )
        dimensional_concept_doc.row_key = row_key_str(
            {
                "cik": company_cik,
                "form_type": form_type,
                "statement_type": statement_type,
                "period": dimension_data.get("period"),
                "concept": concept,
                "concept_id": concept_id,
                "concept_name": dimension_data.get("concept_name"),
                "dimensions": dimension_data.get("dimensions"),
                "dimension_details": dimension_data.get("dimension_details"),
            }
        )

        # Use the appropriate repository for insertion with duplicate prevention
        duplicate_manager = DuplicatePreventionManager(self.config, concept_repo)
        dimensional_concept_id = duplicate_manager.safe_insert_concept(
            dimensional_concept_doc
        )

        if dimensional_concept_id is None:
            # Fallback to finding existing with enhanced parameters
            context_id = dimension_data.get("context_id")
            existing = concept_repo.find_dimensional_existing(
                company_cik,
                statement_type,
                segment_type,
                concept,
                concept_id,
                context_id,
            )
            if existing:
                logger.warning(
                    f"Using existing dimensional concept for {concept} (parent: {concept_id}, context: {context_id})"
                )
                dimensional_concept_id = existing["_id"]
            else:
                raise ValueError(
                    f"Failed to create dimensional concept: {segment_type} - {concept}"
                )

        # Log creation with original concept if available
        original_concept = dimension_data.get("concept_name", concept)
        logger.debug(
            f"Created dimensional concept: {segment_type} - {original_concept} (path: {path}, order: {order_key})"
        )
        return dimensional_concept_id

    def _create_dimensional_value_record(
        self,
        dimensional_concept_id: ObjectId,
        statement,
        filing,
        dimension_data: dict,
        replace_existing: bool = False,
        *,
        is_comparative: bool = False,
        only_if_restated: bool = False,
        target_form_override: Optional[str] = None,
    ) -> None:
        """
        Create or revision-merge a dimensional value record with duplicate prevention
        and Original vs. Restated tracking.
        """
        from gotham.application.normalization.restatements.revision_tracker import (
            merge_value_observation,
        )

        effective_repo_form = target_form_override or filing.form_type
        # Clean reporting_period — keep only canonical fields (same as regular values)
        _ALLOWED_RP_KEYS = {"end_date", "period_date", "fiscal_year", "quarter"}
        clean_reporting_period = {
            k: v
            for k, v in (statement.reporting_period or {}).items()
            if k in _ALLOWED_RP_KEYS
        }
        if _is_annual_form_type(effective_repo_form):
            clean_reporting_period.pop("quarter", None)

        # Never insert values for polluted 404/555 concepts (mirrors earning_agent)
        concept_repo = self._get_concept_repo_by_form_type(effective_repo_form)
        finder = getattr(concept_repo, "find_by_id", None)
        dim_doc = finder(dimensional_concept_id) if callable(finder) else None
        if dim_doc and is_polluted_path(dim_doc.get("path")):
            logger.info(
                "Skipping dimensional value write for polluted concept %s with path %s",
                dimensional_concept_id,
                dim_doc.get("path"),
            )
            return

        # Get the appropriate value repository based on form type
        value_repo = self._get_value_repo_by_form_type(effective_repo_form)

        existing_value = value_repo.find_dimensional_existing_value(
            dimensional_concept_id,
            clean_reporting_period,
            company_cik=statement.company_cik,
        )
        new_val = dimension_data.get("value")
        if new_val is None:
            return

        if existing_value:
            existing_value = self._hydrate_existing_filing_dates(existing_value)
            existing_val = existing_value.get("value")

            dim_item = {
                "concept": (dim_doc or {}).get("concept"),
                "label": (dim_doc or {}).get("label") or dimension_data.get("label"),
                "sec_html_sign": dimension_data.get("sec_html_sign"),
            }
            stale_heal = self._is_legacy_stale_extraction(
                statement.company_cik,
                existing_value,
                float(new_val),
                filing.accession_number,
                dim_item,
            )
            if stale_heal is not None:
                healed_val = float(new_val)
                orig_as_rep = (
                    dict(existing_value["as_reported"])
                    if isinstance(existing_value.get("as_reported"), dict)
                    else {
                        "value": healed_val,
                        "accession_number": existing_value.get("accession_number"),
                        "form_type": existing_value.get("form_type"),
                        "filing_date": existing_value.get("filing_date"),
                    }
                )
                orig_as_rep["value"] = healed_val
                healed_fields: Dict[str, Any] = {
                    "value": healed_val,
                    "as_reported": orig_as_rep,
                    "is_restated": False,
                    "revisions": [orig_as_rep],
                    "legacy_correction": stale_heal,
                    "sec_html_sign": dimension_data["sec_html_sign"],
                    "corrected_from": existing_val,
                    "corrected_at": datetime.utcnow(),
                }
                if existing_value.get("filing_date"):
                    healed_fields["filing_date"] = existing_value["filing_date"]
                value_repo.collection.update_one(
                    {"_id": existing_value["_id"]},
                    {"$set": healed_fields, "$unset": {"restated_info": ""}},
                )
                logger.info(
                    "Healed stale legacy dimensional DB value for %s: %s -> %s (verified against original %s; XBRL_MAPPING_DIFFERENCE)",
                    dim_item.get("concept") or dimensional_concept_id,
                    existing_val,
                    healed_val,
                    stale_heal.get("verified_against_accession"),
                )
                return

            merged = merge_value_observation(
                existing_value,
                value=float(new_val),
                form_type=filing.form_type,
                accession_number=filing.accession_number,
                filing_date=getattr(filing, "filing_date", None),
                decimals=dimension_data.get("decimals"),
                fact_id=dimension_data.get("fact_id"),
                source=dimension_data.get("source"),
                is_comparative=is_comparative,
                only_if_restated=only_if_restated,
            )
            if merged["action"] == "skip":
                return

            canonical_val = merged["value"]
            win = merged["winning_revision"]
            win_is_incoming = win.get("accession_number") == filing.accession_number
            try:
                val_differs = existing_val is None or abs(
                    float(existing_val) - float(canonical_val)
                ) > max(abs(float(canonical_val)) * 1e-6, 1.0)
            except (TypeError, ValueError):
                val_differs = existing_val != canonical_val

            eff_rp = (
                clean_reporting_period
                if (not is_comparative and win_is_incoming)
                or not existing_value.get("reporting_period")
                else existing_value.get("reporting_period")
            )
            replacement: Dict[str, Any] = {
                "reporting_period": eff_rp,
                "calculated": False,
                "dimension_value": True,
                "concept_id": dimensional_concept_id,
                "value": canonical_val,
                "is_restated": merged["is_restated"],
                "revisions": merged["revisions"],
            }
            if merged.get("as_reported") is not None:
                replacement["as_reported"] = merged["as_reported"]
            if merged.get("restated_info") is not None:
                replacement["restated_info"] = self._enrich_restated_info_with_evidence(
                    statement.company_cik,
                    merged,
                    filing,
                    concept=(dim_doc or {}).get("concept"),
                    label=(dim_doc or {}).get("label") or dimension_data.get("label"),
                    reporting_period=eff_rp,
                )

            eff_acc = (
                win.get("accession_number")
                if win.get("accession_number") is not None
                else (
                    filing.accession_number
                    if win_is_incoming
                    else existing_value.get("accession_number")
                )
            )
            eff_ft = (
                win.get("form_type")
                if win.get("form_type") is not None
                else (
                    filing.form_type
                    if win_is_incoming
                    else existing_value.get("form_type")
                )
            )
            eff_fd = (
                win.get("filing_date")
                if win.get("filing_date") is not None
                else (
                    getattr(filing, "filing_date", None)
                    if win_is_incoming
                    else existing_value.get("filing_date")
                )
            )
            if eff_ft and not (
                is_comparative
                and target_form_override
                and target_form_override != eff_ft
            ):
                replacement["form_type"] = eff_ft
            if statement.statement_type:
                replacement["statement_type"] = statement.statement_type
            if eff_acc:
                replacement["accession_number"] = eff_acc
            if eff_fd:
                replacement["filing_date"] = eff_fd
            if win_is_incoming:
                if dimension_data.get("sec_html_sign"):
                    replacement["sec_html_sign"] = dimension_data["sec_html_sign"]
                if dimension_data.get("fact_id") is not None:
                    replacement["fact_id"] = dimension_data.get("fact_id")
                if dimension_data.get("decimals") is not None:
                    replacement["decimals"] = dimension_data.get("decimals")

            if val_differs and existing_val is not None:
                replacement["corrected_from"] = existing_val
                replacement["corrected_at"] = datetime.utcnow()

            unset_fields: Dict[str, Any] = {"dimensional_concept_id": ""}
            if "earning_data" in existing_value:
                unset_fields["earning_data"] = ""
            if (
                merged.get("restated_info") is None
                and "restated_info" in existing_value
            ):
                unset_fields["restated_info"] = ""
            update_op: Dict[str, Any] = {
                "$set": replacement,
                "$unset": unset_fields,
            }

            value_repo.collection.update_one({"_id": existing_value["_id"]}, update_op)
            if merged["is_restated"] and merged["value_changed"]:
                if (
                    not hasattr(self, "last_restatements")
                    or self.last_restatements is None
                ):
                    self.last_restatements = []
                self.last_restatements.append(
                    {
                        "concept_id": str(dimensional_concept_id),
                        "concept": (dim_doc or {}).get("concept"),
                        "statement_type": statement.statement_type,
                        "fiscal_year": clean_reporting_period.get("fiscal_year"),
                        "quarter": clean_reporting_period.get("quarter"),
                        "as_reported_value": (merged.get("as_reported") or {}).get(
                            "value"
                        ),
                        "restated_value": canonical_val,
                        "restated_by_accession": eff_acc,
                        "dimension_value": True,
                    }
                )
            if val_differs:
                logger.info(
                    "Upsert: updated dimensional value for %s: %s -> %s (period %s, accession %s, restated=%s)",
                    dimensional_concept_id,
                    existing_val,
                    canonical_val,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                    merged["is_restated"],
                )
            else:
                logger.debug(
                    "Upsert: updated dimensional metadata/dates for %s (period %s, accession %s)",
                    dimensional_concept_id,
                    clean_reporting_period.get("period_date", "unknown"),
                    eff_acc,
                )
            return

        merged_new = merge_value_observation(
            None,
            value=float(new_val),
            form_type=filing.form_type,
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
            decimals=dimension_data.get("decimals"),
            fact_id=dimension_data.get("fact_id"),
            source=dimension_data.get("source"),
            is_comparative=is_comparative,
            only_if_restated=only_if_restated,
        )
        if merged_new["action"] == "skip":
            return

        dimensional_value_doc = ValueDocument(
            concept_id=dimensional_concept_id,
            company_cik=statement.company_cik,
            statement_type=statement.statement_type,
            form_type=effective_repo_form if is_comparative else filing.form_type,
            reporting_period=clean_reporting_period,
            value=merged_new["value"],
            created_at=statement.created_at,
            dimension_value=True,
            fact_id=dimension_data.get("fact_id"),
            decimals=dimension_data.get("decimals"),
            accession_number=filing.accession_number,
            filing_date=getattr(filing, "filing_date", None),
        )

        value_doc_dict = dimensional_value_doc.to_dict()
        if dimension_data.get("sec_html_sign"):
            value_doc_dict["sec_html_sign"] = dimension_data["sec_html_sign"]
        value_doc_dict["calculated"] = False
        value_doc_dict["is_restated"] = merged_new["is_restated"]
        value_doc_dict["revisions"] = merged_new["revisions"]
        if merged_new.get("as_reported") is not None:
            value_doc_dict["as_reported"] = merged_new["as_reported"]
        if merged_new.get("restated_info") is not None:
            value_doc_dict["restated_info"] = merged_new["restated_info"]
        value_doc_dict.pop("dimensional_concept_id", None)
        if filing.accession_number:
            value_doc_dict["accession_number"] = filing.accession_number
        try:
            value_repo.collection.insert_one(value_doc_dict)
            logger.debug(
                f"Created dimensional value: {dimension_data.get('value')} for concept_id {dimensional_concept_id}"
            )
        except DuplicateKeyError:
            dup_query: Dict[str, Any] = {
                "concept_id": dimensional_concept_id,
                "cik": statement.company_cik,
                "reporting_period.fiscal_year": clean_reporting_period.get(
                    "fiscal_year"
                ),
            }
            if clean_reporting_period.get("quarter") is not None:
                dup_query["reporting_period.quarter"] = clean_reporting_period[
                    "quarter"
                ]
            dup_unset: Dict[str, Any] = {"dimensional_concept_id": ""}
            if "earning_data" in value_doc_dict:
                dup_unset["earning_data"] = ""
            dup_update: Dict[str, Any] = {
                "$set": value_doc_dict,
                "$unset": dup_unset,
            }
            value_repo.collection.update_one(dup_query, dup_update)
            logger.info(
                "Upsert (DuplicateKeyError): updated dimensional value for %s (period %s, accession %s)",
                dimensional_concept_id,
                clean_reporting_period.get("period_date", "unknown"),
                filing.accession_number,
            )
