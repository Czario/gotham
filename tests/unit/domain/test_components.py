"""Note lines that make up a statement line (D-204)."""

from gotham.domain.statements.components import (
    reconcile_at_dates,
    reconcile_components,
)


def test_gross_less_accumulated_depreciation_makes_the_net_line():
    cands = [("gross", 9562.0), ("accumulated", 3957.0), ("other", 11.0)]
    assert reconcile_components(5605.0, cands) == [("gross", 1), ("accumulated", -1)]


def test_parts_that_add_up_are_found():
    cands = [("a", 100.0), ("b", 250.0), ("c", 50.0)]
    assert reconcile_components(400.0, cands) == [("a", 1), ("b", 1), ("c", 1)]


def test_a_line_that_only_sits_beside_the_total_is_not_taken():
    assert reconcile_components(5605.0, [("x", 9562.0), ("y", 123.0)]) is None


def test_one_candidate_alone_is_never_enough():
    assert reconcile_components(5.0, [("x", 5.0)]) is None


def test_a_part_that_fell_to_zero_is_still_a_part():
    """D-270: without the ended part the year before does not add up."""
    line = {"2016": 2892.0, "2015": 3157.0}
    parts = {
        "tax": {"2016": 2431.0, "2015": 2458.0},
        "contingent": {"2016": 0.0, "2015": 267.0},
        "other": {"2016": 461.0, "2015": 432.0},
        "unrelated": {"2016": 0.0, "2015": 11.0},
    }
    found = reconcile_at_dates(line, parts)
    assert found is not None
    assert dict(found) == {"tax": 1, "other": 1, "contingent": 1}
    # a zero part proves nothing when no other date does
    assert reconcile_at_dates(line, {**parts, "contingent": {"2016": 0.0}}) is None
