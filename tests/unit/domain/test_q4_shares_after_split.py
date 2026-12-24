"""Q4 share counts in a year with a stock split (D-323)."""

import pytest

from gotham.domain.statements.concept_kind import q4_weighted_shares


@pytest.mark.parametrize(
    "annual, quarters, fourth",
    [
        (2467, (614, 2464, 2472), 2476),  # four for one after the first quarter
        (2467, (614, 616, 618), 2476),
        (100, (1000, 1000, 101), 99),  # one for ten
        (616, (614, 616, 618), 616),
        (25, (10, 15, 35), 40),  # new shares sold in the year are no split
        (62.7, (51.6, 51.7, 51.8), 96),  # nor is a purchase paid in shares
    ],
)
def test_quarters_are_counted_like_the_year(annual, quarters, fourth):
    assert q4_weighted_shares(annual, *quarters) == fourth


def test_a_result_far_from_every_figure_is_no_number_of_shares():
    assert q4_weighted_shares(100, 28, 28, 28) is None
    assert q4_weighted_shares(100, 150, 150, 150) is None


@pytest.mark.parametrize(
    "annual, quarters, splits, fourth",
    [
        (150, (100, 150, 150), (1.5,), 150),  # three for two: no far result shows it
        (
            3249,
            (994, 1036, 1105),
            (3.0,),
            3591,
        ),  # the year is restated, not its quarters
        (1083, (994, 1036, 3315), (3.0,), 1197),  # one quarter was restated later
        (616, (614, 616, 618), (4.0,), 616),  # all on one basis
        (100, (1000, 1000, 101), (0.1,), 99),
        (15000, (100, 1000, 15000), (10.0, 15.0), 15000),  # two splits in a year
    ],
)
def test_known_splits_put_the_quarters_on_the_basis_of_the_year(
    annual, quarters, splits, fourth
):
    assert q4_weighted_shares(annual, *quarters, splits=splits) == fourth
