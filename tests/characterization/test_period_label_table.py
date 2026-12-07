"""Characterization: period-label classification in ``domain/periods/fiscal.py``.

Was the table of ``domain/periods/selectors.py`` (C11d, DUP-14), whose helpers
were aliases of ``PeriodClassifier``; that module had no production caller and
was deleted (F7, D-121). The table now calls ``PeriodClassifier`` and
``PeriodMatcher.validate_period_selection`` directly. The deleted copy's own
10-Q rule (it also rejected a label both quarterly and cumulative, "Q3 YTD")
is gone with it; the golden diff shows exactly those cells.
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


def test_period_label_table():
    from gotham.domain.periods.fiscal import PeriodClassifier as c
    from gotham.domain.periods.fiscal import PeriodMatcher as m

    table = {}
    for label in LABELS:
        low = label.lower()
        table[label] = {
            "quarterly": c.is_quarterly_period(low),
            "cumulative": c.is_cumulative_period(low),
            "annual": c.is_annual_period(low),
            "penalty": c.get_cumulative_penalty(low),
            "description": c.get_period_type_description(label),
            "validate": {f: list(m.validate_period_selection(label, f)) for f in FORMS},
        }
    assert_golden_json("characterization/period_label_table.json", table)
