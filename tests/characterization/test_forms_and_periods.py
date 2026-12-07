"""Characterization: form/statement parsing and fiscal-period math.

These functions are shared by every pipeline (CLI, workers, both agents,
normalization).  The tables below pin CURRENT outputs, including ones that look
wrong (flagged inline and in docs/refactor/known-bugs.md).  If a refactor
changes any value, the golden diff shows exactly which inputs moved.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from gotham.domain import forms
from tests.support.golden import assert_golden_json
from gotham.domain.periods.fiscal import (
    FiscalYearCalculator,
    PeriodClassifier,
    is_annual_form,
)


def _safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - recording the behavior is the point
        return f"raises {type(exc).__name__}: {exc}"


FORM_INPUTS = [
    None,
    "",
    "10-K",
    "10-k",
    "10-Q",
    "10-K/A",
    "10k-10q",
    "10K-10Q",
    "20-F",
    "20f-6k",
    "8-K",
    "8k",
    "6-K",
    "8k-10k-10q",
    "10-Q/A",
    "bogus",
    " 10-K ",
]

STATEMENT_INPUTS = [
    None,
    "",
    "income",
    "is",
    "IS",
    "Income Statement",
    "balance_sheet",
    "bs",
    "balancesheet",
    "cash_flow",
    "cf",
    "cashflow",
    "cashflows",
    "equity",
    "bogus",
]


def test_parse_form_selection_table():
    table = {repr(f): _safe(forms.parse_form_selection, f) for f in FORM_INPUTS}
    assert_golden_json("characterization/parse_form_selection.json", table)


def test_canonicalize_statement_type_table():
    table = {
        repr(s): _safe(forms.canonicalize_statement_type, s) for s in STATEMENT_INPUTS
    }
    assert_golden_json("characterization/canonicalize_statement_type.json", table)


def test_parse_statement_list_and_quarter_tables():
    table = {
        "parse_statement_list": {
            raw: _safe(forms.parse_statement_list, raw)
            for raw in ["income", "income,bs", "is, cf ,bs", "all", "", "bogus,income"]
        },
        "normalize_quarter": {
            repr(q): _safe(forms.normalize_quarter, q)
            for q in [None, "Q1", "q2", "3", 4, "Q5", "FY", 0, ""]
        },
    }
    assert_golden_json("characterization/statement_list_and_quarter.json", table)


def test_parse_sec_filing_url_table():
    urls = [
        "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/aapl-20230930.htm",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/0000320193-23-000106-index.htm",
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0000320193",
        "https://example.com/release.pdf",
        "",
    ]
    assert_golden_json(
        "characterization/parse_sec_filing_url.json",
        {u: _safe(forms.parse_sec_filing_url, u) for u in urls},
    )


# Fiscal-year-end codes: calendar (Dec), Apple-like (Sep), Microsoft (Jun),
# retailer (Jan), and 52/53-week (Sep, nearest Saturday).
FYE_CASES = [
    ("1231", None),
    ("0930", None),
    ("0630", None),
    ("0131", None),
    ("0930", "saturday"),
]
END_DATES = [
    "2023-03-31",
    "2023-06-30",
    "2023-09-30",
    "2023-12-31",
    "2024-01-31",
    "2024-02-03",
    "2023-09-30",
    "2023-10-01",
    "2023-04-29",
]


def test_fiscal_year_and_quarter_matrix():
    out = {}
    for fye, weekday in FYE_CASES:
        key = f"fye={fye} weekday={weekday}"
        out[key] = {}
        for d in END_DATES:
            end = datetime.strptime(d, "%Y-%m-%d")
            out[key][d] = {
                conv: _safe(
                    FiscalYearCalculator.calculate_fiscal_year_and_quarter,
                    end,
                    fye,
                    weekday,
                    conv,
                )
                for conv in ("end", "start")
            }
    assert_golden_json("characterization/fiscal_year_and_quarter.json", out)


@pytest.mark.parametrize(
    "form,expected",
    [
        ("10-K", 4),
        ("10-K/A", 4),
        ("20-F", None),
        ("20-F/A", None),
        ("10-Q", 3),
        # KB-11 fixed (D-112): an amended quarterly gets its quarter.
        ("10-Q/A", 3),
        ("8-K", None),
    ],
)
def test_quarter_from_form_and_date(form, expected):
    end = datetime(2023, 9, 30)
    assert (
        FiscalYearCalculator.determine_quarter_from_form_and_date(form, end, "1231")
        == expected
    )


def test_annual_form_and_period_classifier_table():
    forms_ = ["10-K", "10-K/A", "20-F", "20-F/A", "10-Q", "40-F", "8-K", None, ""]
    periods = [
        "2023-01-01_2023-03-31",
        "2023-01-01_2023-06-30",
        "2023-01-01_2023-09-30",
        "2023-01-01_2023-12-31",
        "2023-12-31",
        "garbage",
    ]
    assert_golden_json(
        "characterization/annual_form_and_period_classifier.json",
        {
            "is_annual_form": {repr(f): _safe(is_annual_form, f) for f in forms_},
            "classifier": {
                p: {
                    "quarterly": _safe(PeriodClassifier.is_quarterly_period, p),
                    "cumulative": _safe(PeriodClassifier.is_cumulative_period, p),
                    "annual": _safe(PeriodClassifier.is_annual_period, p),
                    "penalty": _safe(PeriodClassifier.get_cumulative_penalty, p),
                    "description": _safe(
                        PeriodClassifier.get_period_type_description, p
                    ),
                }
                for p in periods
            },
        },
    )


@pytest.mark.parametrize("form", ["10-Q", "10-Q/A"])
def test_kb11_fixed_amended_quarterly_period_gets_its_quarter(form):
    """KB-11 fixed (D-112): the period standardizer fills the quarter of an
    amended 10-Q from its form and end date, as it does for a 10-Q."""
    from gotham.infrastructure.xbrl.transformers import (
        EnhancedFinancialDataTransformer,
    )

    period = EnhancedFinancialDataTransformer().standardize_reporting_period(
        {
            "period_type": "quarterly",
            "end_date": "2023-09-30",
            "form_type": form,
            "fiscal_year_end_code": "1231",
        }
    )
    assert period.get("quarter") == 3
