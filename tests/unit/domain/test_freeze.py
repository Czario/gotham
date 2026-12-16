from datetime import datetime, timedelta

from gotham.domain.freeze import period_is_frozen, row_is_frozen

FROZEN_AT = datetime(2026, 6, 1)
SNAPSHOT = [
    {
        "scope": {"level": "stock", "cik": "1"},
        "createdAt": FROZEN_AT,
        "periods": [
            {
                "statementType": "income",
                "periodType": "quarterly",
                "fiscalYear": 2026,
                "quarter": 1,
            }
        ],
    }
]


def quarter(states, q, statement="income_statement", year=2026):
    return period_is_frozen(
        states,
        statement_type=statement,
        period_type="quarterly",
        fiscal_year=year,
        quarter=q,
    )


def test_stock_freeze_protects_only_the_periods_it_listed():
    assert quarter(SNAPSHOT, 1)
    assert not quarter(SNAPSHOT, 2)
    assert not quarter(SNAPSHOT, 1, statement="cashflow")


def test_unidentified_period_counts_as_frozen():
    assert quarter(SNAPSHOT, None)


def test_older_stock_freeze_protects_future_periods():
    states = [{"scope": {"level": "stock", "cik": "1"}, "createdAt": FROZEN_AT}]
    assert quarter(states, 4, year=2030)


def test_selection_freeze_follows_its_fields():
    states = [
        {
            "scope": {
                "level": "selection",
                "statementTypes": ["cashflow"],
                "periodType": "quarterly",
                "fiscalYears": [2026],
                "quarters": [1],
            }
        }
    ]
    assert quarter(states, 1, statement="cash_flows")
    assert not quarter(states, 2, statement="cashflow")
    assert not quarter(states, 1, statement="income")


def test_rows_added_after_the_freeze_are_editable():
    def row(written_at):
        return row_is_frozen(
            SNAPSHOT,
            statement_type="income",
            period_type="quarterly",
            written_at=written_at,
        )

    assert row(FROZEN_AT - timedelta(days=1))
    assert not row(FROZEN_AT + timedelta(days=1))
