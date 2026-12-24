"""One split stored under two grouping headers is joined on its figures (D-275)."""

import pytest

from gotham.domain.concepts.duplicate_breakdowns import SliceRow, same_slice_pairs

OLD = {(2013, "Q3"): 2.0, (2014, "Q2"): 2.0}


def _pairs(new_values, line="x:Line"):
    rows = [
        SliceRow("a", "p", "class=a", "custom:One", OLD, "a", "x:Line"),
        SliceRow("b", "p", "class=a", "custom:Two", new_values, "a", line),
    ]
    return same_slice_pairs(rows)


def test_a_shared_figure_joins_them():
    assert _pairs({(2013, "Q3"): 2.0, (2014, "Q3"): 3.0}) == [("a", "b")]


@pytest.mark.parametrize(
    "values, line",
    [
        ({(2014, "Q3"): 3.0}, "x:Line"),  # nothing shared
        ({(2013, "Q3"): 9.0, (2014, "Q2"): 2.0}, "x:Line"),  # one differs
        ({(2013, "Q3"): 2.0}, "x:OtherLine"),
    ],
)
def test_without_proof_they_stay_apart(values, line):
    assert _pairs(values, line) == []


def test_a_shared_zero_is_no_proof():
    rows = [
        SliceRow("a", "p", "class=a", "custom:One", {1: 0.0, 2: 5.0}, "a", "x:L"),
        SliceRow("b", "p", "class=a", "custom:Two", {1: 0.0}, "a", "x:L"),
    ]
    assert same_slice_pairs(rows) == []
