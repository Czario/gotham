"""Rows of one line that a load left apart (D-260)."""

from gotham.domain.concepts.leftover_rows import (
    LineRow,
    PlacedSlice,
    left_empty,
    misplaced_slices,
    split_lines,
)


def _line(row_id, values, tags=("x:Tax",), label="deferred taxes", **more):
    return LineRow(
        row_id,
        "cashflow",
        more.pop("tag", "x:Tax"),
        label,
        values,
        frozenset(tags),
        **more,
    )


def test_two_rows_of_one_tag_and_label_in_other_periods_are_one_line():
    rows = [_line("small", {1: 5.0}), _line("big", {2: 6.0, 3: 7.0})]
    assert split_lines(rows) == [("big", "small")]


def test_rows_that_may_be_two_lines_stay_apart():
    big = _line("big", {1: 6.0, 2: 7.0})
    for other in (
        _line("b", {1: 500.0}),  # another figure for the same period
        _line("b", {3: 5.0}, tags=("x:Other",)),
        _line("b", {3: 5.0}, label="other taxes"),
        _line("b", {3: 5.0}, label=""),
        _line("b", {3: 5.0}, tags=()),  # stored before the tag was kept
        _line("b", {3: 5.0}, has_children=True),
    ):
        assert split_lines([big, other]) == []


def _slice(row_id, in_place, values):
    return PlacedSlice(row_id, ("income", "x:Eps"), "class=a", in_place, values)


def test_a_slice_under_another_line_joins_the_one_in_its_place():
    rows = [_slice("wrong", False, {1: 1.0}), _slice("right", True, {2: 2.0})]
    assert misplaced_slices(rows) == [("right", "wrong")]


def test_a_slice_with_another_figure_or_no_place_to_go_stays():
    right = _slice("right", True, {1: 9.0})
    assert misplaced_slices([_slice("wrong", False, {1: 1000.0}), right]) == []
    assert misplaced_slices([_slice("wrong", False, {1: 1.0})]) == []
    assert misplaced_slices([right, _slice("two", True, {2: 1.0})]) == []


def test_an_empty_row_goes_only_when_its_figures_are_in_another_row():
    full = _line("full", {1: 5.0}, tags=("x:Old", "x:New"))
    rows = [
        full,
        _line("gone", {}, tags=(), tag="x:New"),
        _line("never filled", {}, tags=(), tag="x:Rare"),
        _line("a parent", {}, tags=(), tag="x:New", has_children=True),
    ]
    assert left_empty(rows) == ["gone"]


def test_a_row_that_got_a_new_label_is_still_the_same_line():
    """ "...of marketable securities" became "...of marketable debt securities"."""
    old = _line("old", {1: 5.0, 2: 6.0, 3: 7.0}, printed=frozenset({"deferred taxes"}))
    new = _line("new", {3: 7.0, 4: 8.0}, label="deferred taxes, net")
    assert split_lines([old, new]) == []
    printed = frozenset({"deferred taxes", "deferred taxes, net"})
    new = _line("new", {3: 7.0, 4: 8.0}, label="deferred taxes, net", printed=printed)
    assert split_lines([old, new]) == [("old", "new")]
    other = _line("new", {3: 9.0}, label="deferred taxes, net", printed=printed)
    assert split_lines([old, other]) == []
