"""A filing that states last year's fiscal year (D-307)."""

from __future__ import annotations

from datetime import date

import pytest

from gotham.domain.periods.stated_year import (
    StatedPeriod,
    corrected_fiscal_year,
    stated_periods,
)


def _first_quarters(*pairs: tuple[int, date]) -> list[StatedPeriod]:
    return [StatedPeriod(f"a{e:%Y%m}", y, "Q1", e) for y, e in pairs]


def test_last_years_label_is_corrected_by_the_quarters_around_it() -> None:
    filings = _first_quarters(
        (2019, date(2018, 4, 29)),
        (2020, date(2019, 4, 28)),
        (2020, date(2020, 4, 26)),
        (2022, date(2021, 5, 2)),
    )
    assert corrected_fiscal_year(filings[2], filings) == 2021
    # The right one of the pair stays, although it shares its label.
    assert corrected_fiscal_year(filings[1], filings) is None


def test_a_company_that_names_its_years_by_their_start_is_left_alone() -> None:
    filings = _first_quarters(*((y, date(y, 5, 1)) for y in range(2017, 2024)))
    assert all(corrected_fiscal_year(f, filings) is None for f in filings)


def test_a_new_way_to_name_the_years_is_no_mistake() -> None:
    """From start-named to end-named: no two filings carry the same year."""
    filings = _first_quarters(
        (2018, date(2018, 5, 1)), (2019, date(2019, 5, 1)), (2021, date(2020, 5, 1))
    )
    assert corrected_fiscal_year(filings[2], filings) is None


@pytest.mark.parametrize("label", ["Q2", "FY"])
def test_other_quarters_say_nothing(label: str) -> None:
    filing = StatedPeriod("x", 2020, "Q1", date(2020, 4, 26))
    others = [
        StatedPeriod("y", 2020, label, date(2019, 4, 28)),
        StatedPeriod("z", 2019, label, date(2018, 4, 29)),
    ]
    assert corrected_fiscal_year(filing, others) is None


def test_two_neighbours_prove_nothing() -> None:
    filings = _first_quarters(
        (2019, date(2018, 4, 29)), (2020, date(2019, 4, 28)), (2020, date(2020, 4, 26))
    )
    assert corrected_fiscal_year(filings[2], filings) is None


def test_the_period_of_a_filing_is_its_latest_figure() -> None:
    def fact(start: str, end: str) -> dict[str, object]:
        return {
            "accn": "x", "fy": 2020, "fp": "Q1", "form": "10-Q",
            "start": start, "end": end,
        }  # fmt: skip

    rows = [fact("2019-01-28", "2019-04-28"), fact("2020-01-27", "2020-04-26")]
    facts = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}}
    assert stated_periods(facts) == [StatedPeriod("x", 2020, "Q1", date(2020, 4, 26))]
