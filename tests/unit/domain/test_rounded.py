"""A later filing that repeats an exact figure in full millions (D-329)."""

import pytest

from gotham.domain.statements.rounded import exact_quarters, is_rounding_of

M = 1e6


@pytest.mark.parametrize(
    ("rounded", "exact", "same"),
    [
        (-41.0, -41.073, True),
        (-3066.0, -3065.404, True),
        (-26.0, -27.401, False),  # more than half a unit too far: 1.4 of 27
        (-490.0, -491.4, True),  # a filer moves a figure by one to close the column
        (12.5, 12.4, False),
        (41.0, 42.0, False),  # both exact: restated by one million
        (41.0, -41.073, False),
        (0.0, 0.3, False),
    ],
)
def test_a_rounded_figure_is_told_from_a_restated_one(rounded, exact, same):
    assert is_rounding_of(rounded * M, exact * M) is same


def test_quarters_are_compared_by_their_years_to_date():
    first = {1: -463.122 * M, 2: -27.401 * M, 3: -320.437 * M}
    now = {1: -464.0 * M, 2: -26.0 * M, 3: -321.0 * M}
    assert exact_quarters(now, first, [1, 2, 3]) == pytest.approx(first)
    assert exact_quarters(now, first, []) == {}


def test_a_really_restated_quarter_stays_and_the_next_is_counted_from_it():
    first = {1: 10.4 * M, 2: 20.3 * M, 3: 30.4 * M}
    # the year to date of the third quarter is 61.1; the second was restated to 25
    now = {1: 10.4 * M, 2: 25.0 * M, 3: 25.6 * M}
    assert exact_quarters(now, first, [2, 3]) == pytest.approx({3: 25.7 * M})
