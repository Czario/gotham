"""canonical_statement_type moved from core/extractors to the domain (S3.3).

The table pins the current mapping; the identity test keeps the old import
path pointing at the same function.
"""

from __future__ import annotations

import pytest

from gotham.domain.statements.statement_type import canonical_statement_type


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("income_statement", "income"),
        ("Income Statement", "income"),
        ("INCOME", "income"),
        ("balance-sheet", "balancesheet"),
        (" Balance ", "balancesheet"),
        ("cash_flow", "cashflow"),
        ("Cash Flow", "cashflow"),
        ("equity", "equity"),  # unknown types pass through, cleaned
        ("Comprehensive Income", "comprehensive_income"),
    ],
)
def test_canonical_statement_type(raw, expected):
    assert canonical_statement_type(raw) == expected


def test_old_path_is_the_same_function():
    from core.extractors import sec_presentation_extractor as old

    assert old.canonical_statement_type is canonical_statement_type
