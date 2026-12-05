"""Statement type names: map the many spellings to one canonical type.

Moved from ``core/extractors/sec_presentation_extractor.py`` (S3.3), which
re-exports it, so validation code does not depend on the XBRL extractor.
"""

from __future__ import annotations

from typing import Optional

_STATEMENT_MAP = {
    "income_statement": "income",
    "income": "income",
    "balance_sheet": "balancesheet",
    "balancesheet": "balancesheet",
    "balance": "balancesheet",
    "cash_flow": "cashflow",
    "cashflow": "cashflow",
}


def canonical_statement_type(raw: Optional[str]) -> str:
    """Normalize a statement type string to 'income', 'balancesheet', or 'cashflow'."""
    if not raw:
        return ""
    cleaned = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    return _STATEMENT_MAP.get(cleaned, cleaned)
