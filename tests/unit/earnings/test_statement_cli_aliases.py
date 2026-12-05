"""``--statements`` aliases must reach the pipeline under their canonical names."""

from __future__ import annotations

import pytest

from gotham.domain.forms import parse_statement_list


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("balance_sheet", ["balancesheet"]),
        ("bs,cf,is", ["balancesheet", "cashflow", "income"]),
        (" Income , cash_flow ,", ["income", "cashflow"]),
        ("bs,balancesheet", ["balancesheet"]),
    ],
)
def test_aliases_are_canonicalized(raw, expected):
    assert parse_statement_list(raw) == expected


@pytest.mark.parametrize("raw", ["incme", "income,foo", " , "])
def test_unknown_or_empty_is_rejected(raw):
    with pytest.raises(ValueError):
        parse_statement_list(raw)
