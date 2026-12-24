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


def test_a_member_moved_to_another_axis_stays_one_row():
    """D-281: the two axes are never used for the same period."""

    def on(i, axis, header, **vals):
        return BreakdownRow(i, "line", axis, "x:M", dict(vals), None, header)

    old = on(1, "OldAxis", "custom:ByFunction", p1=66.0)
    new = on(2, "NewAxis", "custom:ByFunction", p2=8.0, p3=9.0)
    assert duplicate_pairs([old, new]) == [(2, 1)]
    for header in (None, "custom:Other"):  # one axis ends before the other begins
        assert duplicate_pairs([old, on(3, "NewAxis", header, p2=8.0)]) == [(1, 3)]
    mixed = on(5, "NewAxis", "custom:Other", p0=7.0, p2=8.0)
    assert duplicate_pairs([old, mixed]) == []
    both = on(4, "NewAxis", "custom:ByFunction", p1=5.0, p2=8.0)
    assert duplicate_pairs([old, both]) == []


def test_a_member_given_a_new_name_with_its_history_stays_one_row():
    """D-287: the old name ends before the new one starts; the numbers are the same."""

    def named(i, member, filed, **vals):
        return BreakdownRow(i, "line", "A", member, dict(vals), None, None, filed)

    old = named(1, "x:PaymentsMember", ("2017-02-01", "2019-02-01"), p1=70.0, p2=80.0)
    new = ("2020-02-01", "2021-02-01")
    assert duplicate_pairs(
        [old, named(2, "x:OtherMember", new, p1=70, p2=80, p3=90)]
    ) == [(2, 1)]
    together = ("2019-02-01", "2021-02-01")  # one filing gives both: two members
    for filed, vals in (
        (together, {"p1": 70.0, "p2": 80.0}),
        (new, {"p1": 70.0, "p2": 85.0}),
        (new, {"p2": 80.0}),  # one period proves nothing
        (None, {"p1": 70.0, "p2": 80.0}),
    ):
        assert duplicate_pairs([old, named(2, "x:OtherMember", filed, **vals)]) == []
