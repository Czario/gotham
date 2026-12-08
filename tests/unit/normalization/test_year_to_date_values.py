"""Year-to-date cash flow totals are inputs only; they are never stored."""

from types import SimpleNamespace

import pytest

from gotham.application.normalization.service import FinancialNormalizationService
from gotham.domain.periods.fiscal import cumulative_cashflow_quarter


@pytest.mark.parametrize(
    "statement_type, form_type, period, expected",
    [
        ("cashflow", "10-Q", {"quarter": 2}, 2),
        ("cash_flow", "10-q", {"quarter": 3}, 3),
        ("cashflow", "10-Q", {"quarter": 1}, None),
        ("cashflow", "10-Q/A", {"quarter": 2}, None),
        ("cashflow", "10-K", {"quarter": 2}, None),
        ("cashflow", "10-Q", None, None),
        ("income", "10-Q", {"quarter": 2}, None),
    ],
)
def test_which_statements_are_year_to_date(statement_type, form_type, period, expected):
    assert cumulative_cashflow_quarter(statement_type, form_type, period) == expected


def test_value_writers_skip_year_to_date_totals():
    # no repositories: either writer would fail if it went past the guard
    service = FinancialNormalizationService.__new__(FinancialNormalizationService)
    statement = SimpleNamespace(
        statement_type="cashflow", reporting_period={"quarter": 2}
    )
    filing = SimpleNamespace(form_type="10-Q")

    assert service._create_value_record("id", statement, filing, {}, 1.0) is None
    segment = {
        "sec_html_sign": {"fact_id": "f", "ytd": True}
    }  # no value: nothing to do
    assert (
        service._create_dimensional_value_record("id", statement, filing, segment)
        is None
    )
