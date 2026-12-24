"""Share figures on the share basis of today (D-344)."""

from dataclasses import replace
from datetime import date
from fractions import Fraction

import pytest

from gotham.domain.statements.stock_splits import (
    Period,
    ShareFigure,
    ShareLine,
    Split,
    adjust_for_splits,
    check_splits,
    share_line,
    stock_split,
)


def split(day: str, ratio: float) -> Split:
    found = stock_split(date.fromisoformat(day), ratio)
    assert found is not None
    return found


def periods(*rows, filed_on=None):
    """``(year, quarter, end, filed year, shares, eps, profit)`` as figures and profits."""
    figures, profits = [], {}
    for year, quarter, end, filed, shares, eps, profit in rows:
        cadence = "quarterly" if quarter else "annual"
        period = Period(cadence, year, quarter, date.fromisoformat(end))
        profits[period] = profit
        for kind, value in ((ShareLine.WHOLE_COUNT, shares), (ShareLine.EPS, eps)):
            if value is not None:
                figures.append(
                    ShareFigure(
                        (year, quarter, kind.value),
                        kind.value,
                        kind,
                        period,
                        value,
                        filing=f"0001045810-{filed}-000065",
                        filed_year=2000 + filed,
                        filed_on=filed_on,
                    )
                )
    return figures, profits


def adjusted(rows, splits, **kwargs):
    figures, profits = periods(*rows, **kwargs)
    found = adjust_for_splits(figures, splits, profits)
    return {
        (year, quarter): tuple(
            round(found[(year, quarter, kind)].value, 4)
            for kind in ("whole_count", "eps")
            if (year, quarter, kind) in found
        )
        for year, quarter, *_ in rows
    }


@pytest.mark.parametrize(
    "ratio, label",
    [
        (10.0, "10-for-1"),
        (1.5, "3-for-2"),
        (0.1, "1-for-10"),
        (1.998, "2-for-1"),
        (0.6666667, "2-for-3"),
        (1.25, "5-for-4"),
    ],
)
def test_a_split_has_a_simple_ratio(ratio, label):
    assert split("2024-06-10", ratio).label == label


@pytest.mark.parametrize("ratio", [1.196, 1.05, 1.0, 0, -2, float("nan"), 1.281])
def test_a_spin_off_is_no_split(ratio):
    assert stock_split(date(2024, 6, 10), ratio) is None


@pytest.mark.parametrize(
    "tag, statement, kind",
    [
        ("us-gaap:EarningsPerShareDiluted", "income", ShareLine.EPS),
        (
            "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
            "income",
            ShareLine.WHOLE_COUNT,
        ),
        (
            "us-gaap:WeightedAverageNumberDilutedSharesOutstandingAdjustment",
            "income",
            ShareLine.COUNT,
        ),
        (
            "AntidilutiveSecuritiesExcludedFromComputationOfEarningsPerShareAmount",
            "income",
            ShareLine.COUNT,
        ),
        ("CommonStockDividendsPerShareDeclared", "income", ShareLine.PER_SHARE),
        (
            "IncomeLossFromContinuingOperationsPerBasicShare",
            "income",
            ShareLine.PER_SHARE,
        ),
        ("x:DilutedEarningsLossPerShare", "income", ShareLine.PER_SHARE),
        ("CommonStockSharesOutstanding", "balancesheet", ShareLine.COUNT),
        ("CommonStockSharesAuthorized", "balancesheet", None),
        ("CommonStockParOrStatedValuePerShare", "balancesheet", None),
        ("PreferredStockSharesIssued", "balancesheet", None),
        ("ShareBasedCompensation", "cashflow", None),
        ("PaymentsToMinorityShareholders", "cashflow", None),
        (
            "ProceedsFromIssuanceOfSharesUnderIncentiveAndShareBasedCompensationPlans",
            "cashflow",
            None,
        ),
        ("AllocatedShareBasedCompensationExpense", "income", None),
        ("EarningsPerShareDilutedMember", "income", None),
        ("Revenues", "income", None),
    ],
)
def test_the_words_of_a_tag_say_what_a_split_does(tag, statement, kind):
    assert share_line(tag, statement) is kind


def test_a_row_on_three_bases_comes_to_one():
    rows = [
        (2019, 0, "2019-01-27", 19, 625, 6.63, 4141),  # before both splits
        (2020, 0, "2020-01-26", 22, 2472, 1.13, 2796),  # restated for the first
        (2022, 0, "2022-01-30", 22, 2535, 3.85, 9752),  # filed after the first
        (2023, 0, "2023-01-29", 25, 25070, 0.17, 4368),  # restated for the second
        (2025, 0, "2025-01-26", 25, 24804, 2.94, 72880),
    ]
    got = adjusted(rows, [split("2021-07-20", 4), split("2024-06-10", 10)])
    assert got == {
        (2019, 0): (25000, 0.1658),
        (2020, 0): (24720, 0.113),
        (2022, 0): (25350, 0.385),
        (2023, 0): (25070, 0.17),
        (2025, 0): (),  # nothing came after it
    }


def test_the_record_names_the_splits_that_were_applied():
    figures, profits = periods((2022, 0, "2022-01-30", 22, 2535, 3.85, 9752))
    splits = [split("2021-07-20", 4), split("2024-06-10", 10)]
    record = adjust_for_splits(figures, splits, profits)[(2022, 0, "eps")].as_record()
    assert record == {
        "value": 0.385,
        "factor": 10.0,
        "status": "adjusted",
        "splits": [{"date": "2024-06-10", "ratio": 10.0, "label": "10-for-1"}],
    }


def test_a_filing_in_the_year_of_the_split_is_compared_with_the_next_period():
    rows = [
        (2024, 2, "2024-05-05", 24, 480, 4.42, 2121),
        (2024, 3, "2024-06-30", 24, 4663, -0.40, -1875),
        (2024, 4, "2024-11-03", 24, 4778, 0.90, 4300),
    ]
    got = adjusted(rows, [split("2024-07-15", 10)])
    assert got == {(2024, 2): (4800, 0.442), (2024, 3): (4663, -0.4), (2024, 4): ()}


def test_the_day_of_the_filing_decides_when_it_is_known():
    row = [(2024, 1, "2024-04-30", 24, 100, 1, 100)]
    late, early = date(2024, 6, 1), date(2024, 5, 10)
    two = [split("2024-05-20", 2)]
    assert adjusted(row, two, filed_on=late) == {(2024, 1): (100, 1)}
    far = [split("2024-08-20", 2)]
    assert adjusted(row, far, filed_on=early) == {(2024, 1): (200, 0.5)}


def test_a_figure_an_older_load_adjusted_is_not_adjusted_twice():
    rows = [
        (2013, 0, "2013-09-28", 13, 26086536000, 1.41964286, 37037000000),
        (2019, 0, "2019-09-28", 19, 18595652000, 2.9725, 55256000000),
        (2021, 0, "2021-09-25", 21, 16864919000, 5.61, 94680000000),
    ]
    splits = [split("2014-06-09", 7), split("2020-08-31", 4)]
    figures, profits = periods(*rows)
    found = adjust_for_splits(figures, splits, profits)
    assert {a.status.value for a in found.values()} == {"not_needed"}


def test_reverse_and_three_for_two_splits():
    reverse = [(2020, 0, "2020-12-31", 21, 1000, 0.1, 100)]
    assert adjusted(reverse, [split("2022-01-05", 0.1)]) == {(2020, 0): (100, 1.0)}
    assert adjusted(reverse, [split("2022-01-05", 1.5)]) == {(2020, 0): (1500, 0.0667)}


def test_shares_issued_for_a_merger_stay_a_jump():
    rows = [
        (2020, 0, "2020-12-31", 21, 100, 1, 100),
        (2021, 0, "2021-12-31", 22, 200, 1, 200),
    ]
    got = adjusted(rows, [split("2023-01-05", 2)])
    assert got == {(2020, 0): (200, 0.5), (2021, 0): (400, 0.5)}


def test_a_figure_that_fits_no_split_is_left_for_review():
    rows = [
        (2022, 4, "2022-06-30", 22, None, -2.14, 3687),
        (2022, 3, "2022-06-29", 22, 1000, 0.5, 500),
        (2023, 1, "2023-03-31", 23, 3468, 0.73, 2513),
    ]
    figures, profits = periods(*rows)
    # a profit cannot give a loss per share, and the filing year leaves the choice open
    figures = [f for f in figures if f.key != (2022, 3, "whole_count")]
    found = adjust_for_splits(figures, [split("2022-08-25", 3)], profits)
    record = found[(2022, 4, "eps")].as_record()
    assert record == {"value": -2.14, "factor": 1.0, "status": "review", "splits": []}


def test_other_lines_follow_the_counts_of_their_filing():
    figures, profits = periods(
        (2024, 1, "2024-03-31", 24, 100, 1, 100),
        (2024, 3, "2024-09-30", 24, 1010, 0.1, 101),
    )
    first = figures[0]
    dividend = ShareFigure(
        "dividend",
        "dividend",
        ShareLine.PER_SHARE,
        first.period,
        0.4,
        filing=first.filing,
        filed_year=2024,
    )
    found = adjust_for_splits([*figures, dividend], [split("2024-06-10", 10)], profits)
    assert found["dividend"].value == 0.04
    assert found["dividend"].factor == Fraction(10)


def test_a_fourth_quarter_dividend_is_worked_out_on_one_basis():
    ends = ("2024-12-31", "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31")
    # the year and Q3 were filed after a four-for-one split; a later one is still to come
    values = (0.16, 0.16, 0.16, 0.04, -0.2)
    days = ("2025-02-01", "2024-04-20", "2024-07-20", "2024-10-20", "2025-02-01")
    figures = [
        ShareFigure(
            quarter,
            "dividend",
            ShareLine.PER_SHARE,
            Period(
                "quarterly" if quarter else "annual",
                2024,
                quarter,
                date.fromisoformat(end),
            ),
            value,
            filed_on=date.fromisoformat(day),
            calculated=quarter == 4,
        )
        for quarter, (end, value, day) in enumerate(
            zip(ends, values, days, strict=True)
        )
    ]
    found = adjust_for_splits(
        figures, [split("2024-09-01", 4), split("2026-01-05", 2)], {}
    )
    assert [found[q].value for q in range(5)] == [0.08, 0.02, 0.02, 0.02, 0.02]


def test_without_splits_nothing_is_adjusted():
    figures, profits = periods((2020, 0, "2020-12-31", 21, 100, 1, 100))
    assert adjust_for_splits(figures, [], profits) == {}


def test_counts_in_another_unit_do_not_change_the_basis():
    rows = [
        (2025, 4, "2025-12-31", 25, 1218000000, 0.98, 1194000000),
        (2026, 1, "2026-03-31", 26, 1229000000, 0.76, 934000000),
        (2026, 2, "2026-06-30", 26, 1230000000, 1.44, 1771000000),
        (2026, 3, "2026-09-30", 26, 2467, 0.82, 2023000000),
    ]
    got = adjusted(rows, [split("2026-09-03", 2)])
    assert [got[(2026, q)][0] for q in (1, 2)] == [2458000000, 2460000000]
    assert got[(2025, 4)] == (2436000000, 0.49)


def test_a_spin_off_given_as_two_for_one_is_no_split():
    rows = [
        (2019, 3, "2019-08-31", 19, 50.6, 2.41, 122),
        (2021, 1, "2021-02-28", 21, 51.1, 1.70, 87),
    ]
    figures, profits = periods(*rows)
    assert check_splits(figures, [split("2020-12-01", 2)], profits) == ()


def test_a_split_is_kept_when_the_counts_show_it_or_say_nothing():
    two = split("2020-12-01", 2)
    rows = [
        (2020, 1, "2020-02-28", 19, 50, 2, 100),
        (2021, 1, "2021-02-28", 21, 101, 1, 101),
    ]
    figures, profits = periods(*rows)
    figures = [
        replace(f, filed_year=None, filed_on=date(2020, 4, 1))
        if f.period.year == 2020
        else f
        for f in figures
    ]
    assert check_splits(figures, [two], profits) == (two,)
    assert check_splits([], [two], {}) == (two,)


def test_an_odd_ratio_needs_a_proof():
    odd = split("2017-04-03", 4 / 3)
    assert check_splits([], [odd], {}) == ()
    rows = [
        (2016, 4, "2016-10-31", 16, 300, 1, 300),
        (2017, 4, "2017-10-31", 17, 401, 1, 401),
    ]
    figures, profits = periods(*rows)
    assert check_splits(figures, [odd], profits) == (odd,)


def test_earnings_per_share_alone_say_the_number_of_shares():
    rows = [
        (2021, 0, "2021-12-31", 22, None, 7.15, 1187),
        (2022, 0, "2022-12-31", 23, None, 2.28, 1125),
    ]
    got = adjusted(rows, [split("2022-08-29", 3)])
    assert got == {(2021, 0): (2.3833,), (2022, 0): ()}


def test_a_calculated_fourth_quarter_has_the_filing_of_its_year():
    figures, _ = periods(
        (2019, 0, "2019-12-31", 20, None, 4.69, None),
        (2019, 4, "2019-12-31", 20, None, 1.24, None),
    )
    figures = [
        replace(f, filing="", filed_year=None) if f.period.quarter else f
        for f in figures
    ]
    found = adjust_for_splits(figures, [split("2022-08-29", 3)], {})
    assert found[(2019, 4, "eps")].value == round(1.24 / 3, 6)


def test_a_count_that_is_wrong_for_another_reason_is_left_for_review():
    rows = [
        (2015, 2, "2015-06-30", 15, 19003300000, None, None),
        (2015, 3, "2015-09-30", 15, 129000000, None, None),
        (2021, 0, "2021-12-31", 23, 1935090000, None, None),
    ]
    got = adjusted(rows, [split("2020-08-31", 5), split("2022-08-25", 3)])
    assert got[(2015, 2)] == (19003300000,)
    assert got[(2015, 3)] == (1935000000,)
