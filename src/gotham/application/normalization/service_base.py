"""Shared names of the ``FinancialNormalizationService`` modules (D-144)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

from gotham.domain.periods.fiscal import ANNUAL_REPORT_FORMS, is_annual_form

# one logger name for the whole service, as before the split
logger = logging.getLogger("gotham.application.normalization.service")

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
    #: The full slice (every axis and member). Two facts with the same lead member
    #: but another second member are different rows (D-199).
    signature: str = ""


class ServiceMixinBase:
    """Base of the service mixins: names owned by other mixins or by
    ``FinancialNormalizationService`` resolve on the combined class."""

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...
