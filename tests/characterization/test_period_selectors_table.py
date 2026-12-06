"""Characterization: period-label helpers in ``domain/periods/selectors.py``
(C11d, DUP-14).

Recorded before the private helpers became calls to ``PeriodClassifier``
(D-65). ``validate_period_selection`` keeps its own rule: a 10-Q label that
is both quarterly and cumulative ("Q3 YTD") is rejected here, accepted by
``PeriodMatcher.validate_period_selection``.
"""

from __future__ import annotations

from tests.support.golden import assert_golden_json

LABELS = [
    "Three Months Ended Sep 28, 2024",
    "3 months",
    "Quarter",
    "Q4 2024",
    "Six Months Ended",
    "6 months",
    "Nine Months Ended",
    "9 months",
    "Twelve Months Ended",
    "12 months",
    "Year Ended Dec 31",
    "Fiscal Year 2024",
    "annual",
    "yearly",
    "YTD",
    "year to date",
    "cumulative",
    "2024-09-28",
    "",
    "Three months and nine months",
    "Q3 YTD",
    "Twelve months quarter",
    "cumulative quarter",
    "13 weeks ended",
    "Quarterly",
]
FORMS = ["10-Q", "10-K", "20-F/A", "8-K", ""]


def test_selector_helpers():
    from gotham.domain.periods import selectors as s

    table = {}
    for label in LABELS:
        low = label.lower()
        table[label] = {
            "quarterly": s._is_quarterly_period(low),
            "cumulative": s._is_cumulative_period(low),
            "annual": s._is_annual_period(low),
            "penalty": s._get_cumulative_penalty(low),
            "description": s.get_period_type_description(label),
            "validate": {f: list(s.validate_period_selection(label, f)) for f in FORMS},
        }
    assert_golden_json("characterization/period_selectors_table.json", table)
