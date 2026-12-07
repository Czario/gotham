"""Data classes and helpers of the XBRL parser (F10, D-139: split from parser.py)."""

import logging
from typing import TYPE_CHECKING, Dict, List, Optional, Any
from dataclasses import dataclass, field
import re


# The Arelle log filter is shared (C11f, D-66).


logger = logging.getLogger(__name__)

# The arelle-release package is the canonical Arelle installation; no manual path needed.


# Import SEC URL Detector for intelligent XBRL file discovery


@dataclass
class DimensionalContext:
    """Represents dimensional context information"""

    axis: str  # Dimension axis name
    member: str  # Dimension member value
    label: str  # Human-readable label


@dataclass
class FinancialLineItem:
    """Represents a single line item in financial statement"""

    concept_name: str  # XBRL concept QName
    label: str  # Human-readable label
    value: Optional[float]  # Extracted numeric value
    context_id: str  # XBRL context reference
    unit_id: Optional[str]  # Unit of measurement
    period: str  # Reporting period
    level: int  # Hierarchy depth (0 = root)
    order: float  # Presentation order
    abstract: bool  # Whether concept is abstract
    parent_concept: Optional[str] = None
    preferred_label_role: Optional[str] = None
    fact_id: Optional[str] = None
    dimensions: List[DimensionalContext] = field(
        default_factory=list
    )  # Dimensional breakdowns
    all_dimensional_facts: List[Dict[str, Any]] = field(
        default_factory=list
    )  # All facts with dimensions
    comparative_facts: List[Dict[str, Any]] = field(
        default_factory=list
    )  # Comparative prior-period main-line facts
    comparative_dimensional_facts: List[Dict[str, Any]] = field(
        default_factory=list
    )  # Comparative prior-period dimensional facts
    calculations: Dict[str, Any] = field(
        default_factory=dict
    )  # Calculation relationships
    children: List["FinancialLineItem"] = field(default_factory=list)


def _filing_date_from_accession(accession_number: str) -> Optional[str]:
    """Approximate a filing date from an SEC accession number.

    Accessions are ``{filer}-{YY}-{serial}``; the serial is NOT a date.  Returns
    Jan 1 of the accession's year (the URL detector only needs pre/post-2019),
    or ``None`` when the accession does not match.
    """
    match = re.search(r"-(\d{2})-\d{6}$", str(accession_number or ""))
    if not match:
        return None
    return f"20{match.group(1)}-01-01"


class ExtractorMixinBase:
    """Common base of the ``FlexibleXBRLExtractor`` mixins (F10, D-139).

    Each mixin uses state set in ``FlexibleXBRLExtractor.__init__`` and
    methods of the other mixins. For the type checker only, attribute access
    on a mixin resolves through ``__getattr__`` (typed ``Any``); at runtime the
    combined class provides every attribute and this adds nothing.
    """

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...
