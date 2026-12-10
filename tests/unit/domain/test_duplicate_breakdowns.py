"""The same member on two axes with the same numbers is one breakdown (D-193)."""

from gotham.domain.concepts.duplicate_breakdowns import BreakdownRow, duplicate_pairs


def row(i, axis, member, **vals):
    return BreakdownRow(i, "line", axis, member, {k: v for k, v in vals.items()})


def test_same_member_on_two_axes_with_equal_numbers_merges_keeping_the_fuller_row():
    a = row(1, "StatementBusinessSegmentsAxis", "x:AMember", p1=10.0)
    b = row(2, "SomeOtherAxis", "x:AMember", p1=10.0, p2=20.0)
    assert duplicate_pairs([a, b]) == [(2, 1)]


def test_a_renamed_member_counts_as_the_same():
    a = row(1, "AxisOne", "x:AMember", p1=5.0)
    b = row(2, "AxisTwo", "x:ASegmentMember", p1=5.0)
    assert duplicate_pairs([a, b]) == [(1, 2)]


def test_different_numbers_or_no_shared_period_or_same_axis_stay_apart():
    assert duplicate_pairs([row(1, "A", "x:M", p=1.0), row(2, "B", "x:M", p=9.0)]) == []
    assert duplicate_pairs([row(1, "A", "x:M", p=1.0), row(2, "B", "x:M", q=1.0)]) == []
    assert duplicate_pairs([row(1, "A", "x:M", p=1.0), row(2, "A", "x:N", p=1.0)]) == []
    assert duplicate_pairs([row(1, "A", "x:M", p=1.0), row(2, "A", "x:M", p=1.0)]) == []


def test_zero_only_overlap_and_aggregate_members_do_not_merge():
    assert duplicate_pairs([row(1, "A", "x:M", p=0.0), row(2, "B", "x:M", p=0.0)]) == []
    assert (
        duplicate_pairs(
            [
                row(1, "A", "us-gaap:OperatingSegmentsMember", p=3.0),
                row(2, "B", "us-gaap:OperatingSegmentsMember", p=3.0),
            ]
        )
        == []
    )


def test_rows_of_different_lines_never_merge():
    a = BreakdownRow(1, "line1", "A", "x:M", {"p": 1.0})
    b = BreakdownRow(2, "line2", "B", "x:M", {"p": 1.0})
    assert duplicate_pairs([a, b]) == []
