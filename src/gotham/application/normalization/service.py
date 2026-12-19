"""
Business logic services for financial data normalization.
"""

from gotham.domain.forms import is_quarterly_form
from typing import Any, Dict, List, Optional

from bson import ObjectId

from gotham.application.normalization.duplicate_prevention import (
    DuplicatePreventionManager,
)
from gotham.application.normalization.quarterly import (
    PeriodBasedFinancialCalculationService,
)
from gotham.application.normalization.runtime import NormalizationConfig, runtime
from gotham.application.normalization.service_base import (  # noqa: F401
    _ALLOWED_STATEMENT_TYPES,
    _ALWAYS_SKIP_CONTAINS,
    _ANNUAL_FORM_TYPES,
    _NON_FIN_NS,
    DimensionalConceptInfo,
    _is_annual_form_type,
    logger,
)
from gotham.application.normalization.service_aliases import AliasMixin
from gotham.application.normalization.service_bundle import BundleMixin
from gotham.application.normalization.service_concepts import ConceptMixin
from gotham.application.normalization.service_dimensions import DimensionalMixin
from gotham.application.normalization.service_persist import PersistMixin
from gotham.application.normalization.service_revision import RevisionContextMixin
from gotham.application.normalization.service_segments import SegmentMixin
from gotham.application.normalization.service_values import ValueWriteMixin
from gotham.domain.concepts.hierarchy import HierarchyManager
from gotham.domain.statements.models import (
    FinancialStatement,
)
from gotham.harness.tracing.progress import (
    create_progress_bar,
    progress_wrapper,
)
from gotham.harness.tracing.status import get_status_logger


class FinancialNormalizationService(
    BundleMixin,
    PersistMixin,
    ConceptMixin,
    DimensionalMixin,
    SegmentMixin,
    ValueWriteMixin,
    RevisionContextMixin,
    AliasMixin,
):
    """Service for normalizing financial statement data."""

    def __init__(self, config: NormalizationConfig, *, http: Optional[Any] = None):
        """*http*: the ``HttpGateway`` for revision evidence from SEC
        (F2, D-138); ``None`` means no network evidence fetches."""
        self.config = config
        self._http = http
        rt = runtime()  # D-140: repositories come from the installed adapters
        self.db_connection = rt.connect(config.database)

        # Initialize status logger
        self.status_logger = get_status_logger(__name__)

        # Initialize repositories
        self.financial_repo = rt.financial_repo(self.db_connection)
        self.filing_repo = rt.filing_repo(self.db_connection)

        # Create separate concept repositories for annual and quarterly data
        self.annual_concept_repo = rt.concept_repo(
            self.db_connection, "normalized_concepts_annual"
        )
        self.quarterly_concept_repo = rt.concept_repo(
            self.db_connection, "normalized_concepts_quarterly"
        )

        # For backward compatibility, keep the general concept repo pointing to annual
        self.concept_repo = self.annual_concept_repo

        # Use separate repositories for annual and quarterly values
        self.annual_value_repo = rt.value_repo(
            self.db_connection, "concept_values_annual"
        )
        self.quarterly_value_repo = rt.value_repo(
            self.db_connection, "concept_values_quarterly"
        )
        self.value_repo = self.annual_value_repo

        self.company_repo = rt.company_repo(self.db_connection)

        # Initialize database tracker for intelligent processing
        self.db_tracker = rt.tracker(config.database, config.database)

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

    def reset_caches(self) -> None:
        """Forget everything this service remembers about the database.

        A long-lived process (the worker) keeps concept ids and period dates in
        memory. When data is deleted behind its back, those ids point at rows
        that no longer exist, so concepts are not created again and a load
        writes almost nothing. Called at the start of every worker job.
        """
        self.concept_cache.clear()
        quarterly = getattr(self, "quarterly_service", None)
        period_dates = getattr(quarterly, "_canonical_period_date_cache", None)
        if isinstance(period_dates, dict):
            period_dates.clear()
        tracker = getattr(self, "db_tracker", None)
        if tracker is not None and hasattr(tracker, "_cache_valid"):
            tracker._cache_valid = False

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

    def _get_filing(self, filing_id: ObjectId):
        """Get filing by ID from source DB (legacy path — not used in merged pipeline)."""
        filing = self.filing_repo.find_by_id(filing_id)
        if not filing:
            logger.warning(f"Filing not found for id: {filing_id}")
        return filing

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

    def generate_period_report(self, company_cik: str, fiscal_year: int) -> Dict:
        """Generate period calculation report for a specific company and year."""
        return self.quarterly_service.generate_period_report(company_cik, fiscal_year)
