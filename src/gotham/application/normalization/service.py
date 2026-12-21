"""
Business logic services for financial data normalization.
"""

from gotham.domain.forms import is_quarterly_form
from typing import Any, Dict, Optional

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

        # Initialize hierarchy manager
        self.hierarchy_manager = HierarchyManager()

        # Initialize quarterly financial calculation service
        self.quarterly_service = PeriodBasedFinancialCalculationService(config)

        # Initialize duplicate prevention manager
        self.duplicate_manager = DuplicatePreventionManager(config)

        # Cache for concept lookups (includes both regular and dimensional concepts)
        # Key is (ConceptKey, form_type) to separate annual and quarterly concepts
        self.concept_cache: Dict[tuple, ObjectId] = {}
        # (accession, statement type) -> {tag: row id}, as this load decided (D-236)
        self.rows_of_statement: Dict[tuple[str, str], Dict[str, ObjectId]] = {}

    def reset_caches(self) -> None:
        """Forget everything this service remembers about the database.

        A long-lived process (the worker) keeps concept ids and period dates in
        memory. When data is deleted behind its back, those ids point at rows
        that no longer exist, so concepts are not created again and a load
        writes almost nothing. Called at the start of every worker job.
        """
        self.concept_cache.clear()
        self.rows_of_statement.clear()
        quarterly = getattr(self, "quarterly_service", None)
        period_dates = getattr(quarterly, "_canonical_period_date_cache", None)
        if isinstance(period_dates, dict):
            period_dates.clear()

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
